"""Stage-2 calibration and flex-vs-bf16 verification (#108): guards, replay, grid search, gates, runner and CLI."""

import contextlib
import copy
import gc
import io
import json
import math
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import weakref
import zlib
from fractions import Fraction
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import calibrate as C, qwen, service  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_800_000_000.0
SHA = "a" * 64


# ---- builders ---------------------------------------------------------------------------------------------

def proc(i, grade, text=None):
    return {"id": f"agentsmd-{i}", "type": "procedure", "grade": grade, "key": f"/agentsmd/{i}.md",
            "text": text or f"Procedure {i} applies when: step {i}."}


def lib(i, grade, inline=None, key=None, pointer=None):
    c = {"id": f"library/{i}.md", "type": "library", "grade": grade, "key": key or f"/lib/{i}.md",
         "pointer": pointer or f"/lib/{i}.md"}
    if inline is not None:
        c["inline_text"] = inline
    return c


def rb(i, grade, key=None):
    return {"id": f"runbook/{i}.md", "type": "runbook", "grade": grade, "key": key or f"/rb/{i}.md",
            "pointer": key or f"/rb/{i}.md"}


def win(wid, family, half, cands, session=None, run=None, epoch=0, seq=0, ts=T0 + 10, **kw):
    w = {"window_id": wid, "family_id": family, "session_id": session or f"s-{family}", "epoch": epoch,
         "run_id": run or f"r-{wid}", "seq": seq, "received_at": ts, "half": half,
         "input_sha": C.canonical_sha({"window": wid}), "candidates": cands}
    w.update(kw)
    return w


def dataset(windows, **prov):
    return {"schema": C.SCHEMA_DATASET, "dataset": "pr3-log-bestia-2027-01", "source": "chromeria-pr3-log",
            **prov, "windows": windows}


def digests(role, **kw):
    d = {"variant": "q4b-cloud-step64-w8a8c" if role == C.FLEX else "q4b-cloud-step64-bf16",
         "model": "qwen3-4b", "adapter": "/adapters/q4b-cloud-step-64",
         "quant": "w8a8" if role == C.FLEX else "none", "attention": "flex" if role == C.FLEX else "sdpa",
         "backend": "flex" if role == C.FLEX else "sdpa", "compile": role == C.FLEX, "instruction_sha": SHA,
         "recompiles": 0, "sequences_max": 1}
    d.update(kw)
    return d


def scores_doc(role, ds, scores, sequences=None, **dig):
    d = digests(role, **dig)
    records = []
    for w in ds["windows"]:
        records.append({"window_id": w["window_id"], "input_sha": w["input_sha"], "backend": d["backend"],
                        "variant": d["variant"], "instruction_sha": d["instruction_sha"],
                        "sequences": (sequences or {}).get(w["window_id"], 1),
                        "entries": [{"id": c["id"], "type": c["type"], "score": scores[w["window_id"]][c["id"]],
                                     "card_hash": None if c["type"] == "procedure" else
                                     C.canonical_sha([w["window_id"], c["id"]])} for c in w["candidates"]]})
    d["sequences_max"] = max(r["sequences"] for r in records)
    d.update({k: v for k, v in dig.items() if k == "sequences_max"})
    return {"schema": C.SCHEMA_SCORES, "role": role, "dataset": ds["dataset"], "log_start_ts": T0, "digests": d,
            "records": records}


BASE = {0: -4.2, 1: -4.2, 2: 3.2, 3: 5.2}


def jitter(*key):
    return (zlib.crc32(repr(key).encode()) % 1000) / 1000 * 0.1 - 0.05  # [-0.05, 0.05)


def good(pos_per_half, ctrl_per_half):
    """Separable data: positives score near 3.2 (grade 2) or 5.2 (grade 3), negatives near -4.2."""
    windows = []
    for half in C.HALVES:
        for i in range(pos_per_half):
            f = f"{half[:3]}-pos-{i}"
            windows.append(win(f"w-{f}", f, half, [
                proc("a", 2), proc("b", 0), lib(f"x{i}", 3, inline="Inline body of x."), lib(f"y{i}", 2),
                lib(f"z{i}", 0, inline="Inline body of z."), rb(f"r{i}", 2), rb(f"s{i}", 1)]))
        for i in range(ctrl_per_half):
            f = f"{half[:3]}-ctl-{i}"
            windows.append(win(f"w-{f}", f, half, [
                proc("a", 1), proc("b", 0), lib(f"x{i}", 1, inline="Inline body."), lib(f"y{i}", 0),
                rb(f"r{i}", 0)]))
    ds = dataset(windows)
    ref = {w["window_id"]: {c["id"]: BASE[c["grade"]] + jitter(w["window_id"], c["id"]) for c in w["candidates"]}
           for w in windows}
    flex = {wid: {cid: s + 0.001 for cid, s in m.items()} for wid, m in ref.items()}
    return ds, flex, ref


def run(ds, flex, ref, profile="pilot", policy_id=None, **kw):
    pid = policy_id or ("flex-w8a8-pilot-2027-01" if profile == "pilot" else "flex-w8a8-2027-01")
    return C.calibrate_and_verify(ds, scores_doc(C.FLEX, ds, flex, **kw.pop("flex_kw", {})),
                                  scores_doc(C.REF, ds, ref, **kw.pop("ref_kw", {})), log_start_ts=T0,
                                  policy_id=pid, gate_profile=profile, **kw)


def families(ds, scores):
    return C.prepare(C.parse_dataset(ds, T0), scores)


def without_allow_missing():
    """Run ``_resolve``'s fallback, the path a Python without ``os.path.ALLOW_MISSING`` takes."""
    return mock.patch.object(C, "_ALLOW_MISSING", None)


# ---- Clopper-Pearson --------------------------------------------------------------------------------------

def exact_cdf(k, n, p):
    p = Fraction(p)
    return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))


class ClopperPearsonTest(unittest.TestCase):
    def test_closed_forms(self):
        for n in (1, 2, 5, 30, 100, 1000):
            self.assertAlmostEqual(C.cp_upper(0, n), 1 - 0.05 ** (1 / n), places=14)
            self.assertEqual(C.cp_upper(n, n), 1.0)
            self.assertAlmostEqual(C.cp_upper(n - 1, n) if n > 1 else 0.95, 0.95 ** (1 / n), places=12)

    def test_root_is_exact_for_every_k(self):
        """At the bound, P(X <= k) is exactly 0.05 (rational arithmetic); just below it is larger."""
        for n in range(1, 31):
            for k in range(n):
                u = C.cp_upper(k, n)
                self.assertLess(abs(exact_cdf(k, n, u) - Fraction(1, 20)), Fraction(1, 10 ** 12), (k, n))
                self.assertGreater(exact_cdf(k, n, u * (1 - 1e-9)), Fraction(1, 20), (k, n))

    def test_published_values(self):
        for (k, n), want in {(1, 10): 0.3942, (3, 20): 0.3437, (0, 10): 0.2589, (1, 100): 0.0466,
                             (2, 100): 0.0616, (5, 100): 0.1023}.items():
            self.assertAlmostEqual(C.cp_upper(k, n), want, places=4)

    def test_monotone_and_invalid(self):
        for n in (10, 59, 200):
            us = [C.cp_upper(k, n) for k in range(n + 1)]
            self.assertEqual(us, sorted(us))
        for bad in ((-1, 5), (6, 5), (0, 0), (True, 5), (1.0, 5)):
            with self.assertRaises(ValueError):
                C.cp_upper(*bad)

    def test_max_control_failures(self):
        self.assertEqual(C.max_control_failures(0), -1)
        self.assertEqual(C.max_control_failures(58), -1)  # 1 - 0.05 ** (1 / 58) > 5%
        self.assertEqual(C.max_control_failures(59), 0)
        self.assertEqual(C.max_control_failures(100), 1)
        for n in (59, 100, 250):
            k = C.max_control_failures(n)
            self.assertLessEqual(C.cp_upper(k, n), 0.05)
            self.assertGreater(C.cp_upper(k + 1, n), 0.05)


# ---- guards -----------------------------------------------------------------------------------------------

class GuardTest(unittest.TestCase):
    def setUp(self):
        self.ds, self.flex, self.ref = good(2, 1)

    def refused(self, ds, pattern):
        with self.assertRaisesRegex(C.InputError, pattern):
            C.parse_dataset(ds, T0)

    def test_w4_names_anywhere_in_provenance(self):
        for name in ("w4", "W4", "w4_dev", "W4-holdout", "w4_splits", "w4_splits.json", "w4dev",
                     "live/w4_observer_search", "pr3+w4"):
            with self.subTest(name=name):
                self.assertTrue(C.names_w4(name))
                for key in ("dataset", "source", "split", "origin"):
                    self.refused({**self.ds, key: name}, "names W4")
                self.refused({**self.ds, "tags": ["live", name]}, "names W4")
                ds = copy.deepcopy(self.ds)
                ds["windows"][1]["source"] = name
                self.refused(ds, "names W4")
        for name in ("w40", "aw4", "live", "pr3-log", "w5_dev", "rw4x"):
            self.assertFalse(C.names_w4(name), name)
        with self.assertRaisesRegex(C.InputError, "names W4"):
            C.guard_path("/data/W4_holdout/windows.json")

    def test_fresh_windows_only(self):
        ds = copy.deepcopy(self.ds)
        ds["windows"][0]["received_at"] = T0 - 0.001
        self.refused(ds, "precedes log_start_ts")
        for bad in (None, float("nan"), float("inf"), True, "1800000001"):
            ds = copy.deepcopy(self.ds)
            ds["windows"][0]["received_at"] = bad
            self.refused(ds, "received_at")
        ds = copy.deepcopy(self.ds)
        del ds["windows"][0]["received_at"]
        self.refused(ds, "received_at")
        ds = copy.deepcopy(self.ds)
        ds["windows"][0]["received_at"] = T0  # at the cut-off is fresh
        C.parse_dataset(ds, T0)
        for bad in (0, -1, float("nan"), float("inf"), True, None, "1"):
            with self.assertRaisesRegex(C.InputError, "log_start_ts"):
                C.parse_dataset(self.ds, bad)

    def test_provenance_is_required(self):
        for key in ("dataset", "source"):
            ds = copy.deepcopy(self.ds)
            del ds[key]
            self.refused(ds, "missing provenance")
        self.refused({**self.ds, "schema": "other"}, "schema")
        self.refused({**self.ds, "extra": 1}, "unknown keys")

    def test_structure(self):
        def edit(fn):
            ds = copy.deepcopy(self.ds)
            fn(ds["windows"])
            return ds
        self.refused(edit(lambda ws: ws[0].update(family_id="")), "family_id")
        self.refused(edit(lambda ws: ws[0].pop("family_id")), "family_id")
        self.refused(edit(lambda ws: ws[0]["candidates"][0].update(grade=None)), "missing decision")
        self.refused(edit(lambda ws: ws[0]["candidates"][0].update(grade=True)), "grade")
        self.refused(edit(lambda ws: ws[0]["candidates"][0].update(grade=4)), "grade")
        self.refused(edit(lambda ws: ws[0]["candidates"][5].update(inline_text="x")), "runbook is pointer only")
        self.refused(edit(lambda ws: ws[0]["candidates"][2].update(inline="x")), "unknown keys")
        self.refused(edit(lambda ws: ws[1].update(window_id=ws[0]["window_id"])), "duplicate window_id")
        self.refused(edit(lambda ws: ws[1].update(session_id=ws[0]["session_id"])), "spans families")
        self.refused(edit(lambda ws: ws[0].update(half="test")), "half")
        self.refused(edit(lambda ws: ws[0].pop("half")), "half")
        self.refused(edit(lambda ws: ws[0]["candidates"].append(ws[0]["candidates"][0])), "duplicate candidate")
        self.refused(edit(lambda ws: ws[0].update(reads=[{"key": "/a", "full": "yes"}])), "reads")
        self.refused(edit(lambda ws: ws[0].update(hook_bytes_used=2001)), "hook_bytes_used")

    def test_family_overlap_between_halves_is_refused(self):
        ds = copy.deepcopy(self.ds)
        cal = next(w for w in ds["windows"] if w["half"] == "calibration")
        extra = copy.deepcopy(cal)
        extra.update(window_id="w-extra", half="verification", session_id="s-other")
        ds["windows"].append(extra)
        self.refused(ds, "both halves")

    def test_contiguous_epochs_and_runs_and_run_bytes(self):
        ws = [win(f"h{i}", "f", "calibration", [proc("a", 0)], session="s", run=r, epoch=e, seq=i,
                  hook_bytes_used=1500) for i, (r, e) in enumerate([("r1", 0), ("r1", 0), ("r1", 1), ("r1", 1),
                                                                      ("r1", 1), ("r1", 1)])]
        self.refused(dataset(ws), "exceed 8000")
        ws = [win(f"h{i}", "f", "calibration", [proc("a", 0)], session="s", run=f"r{i}", epoch=e, seq=i)
              for i, e in enumerate([0, 1, 0])]
        self.refused(dataset(ws), "recurs")

    def test_request_digest_and_entries(self):
        ds = copy.deepcopy(self.ds)
        req = {"entries": [{"id": "agentsmd-a", "doc": "a", "pinned": True}]}
        ds["windows"][0]["request"] = req
        self.refused(ds, "input_sha is not the digest")
        ds["windows"][0]["input_sha"] = C.canonical_sha(req)
        self.refused(ds, "exactly the request's entries")

    def test_assign_halves(self):
        ds = copy.deepcopy(self.ds)
        for w in ds["windows"]:
            del w["half"]
        a = C.parse_dataset(ds, T0, assign=True)
        b = C.parse_dataset(copy.deepcopy(ds), T0, assign=True)
        self.assertEqual([w.half for w in a], [w.half for w in b])
        self.assertEqual({w.half for w in a}, set(C.HALVES))
        with self.assertRaisesRegex(C.InputError, "without half"):
            C.parse_dataset(self.ds, T0, assign=True)


class ParityTest(unittest.TestCase):
    def setUp(self):
        self.ds, self.flex, self.ref = good(2, 1)
        self.windows = C.parse_dataset(self.ds, T0)

    def bad(self, role, doc, pattern):
        with self.assertRaisesRegex(C.InputError, pattern):
            C.parse_scores(doc, role, self.windows, self.ds["dataset"])

    def test_backend_quant_and_compile(self):
        self.bad(C.FLEX, scores_doc(C.FLEX, self.ds, self.flex, backend="sdpa", attention="sdpa"), "needs backend")
        self.bad(C.FLEX, scores_doc(C.FLEX, self.ds, self.flex, quant="none"), "needs backend")
        self.bad(C.FLEX, scores_doc(C.FLEX, self.ds, self.flex, compile=False), "compiled")
        self.bad(C.REF, scores_doc(C.REF, self.ds, self.ref, quant="w8a8"), "needs backend")
        self.bad(C.REF, scores_doc(C.REF, self.ds, self.ref, backend="flex", attention="flex"), "needs backend")
        self.bad(C.REF, scores_doc(C.REF, self.ds, self.ref, backend="flex"), "differ")
        self.bad(C.FLEX, scores_doc(C.REF, self.ds, self.ref), "role")
        self.bad(C.FLEX, scores_doc(C.FLEX, self.ds, self.flex, instruction_sha="A" * 64), "instruction_sha")
        self.bad(C.FLEX, scores_doc(C.FLEX, self.ds, self.flex, recompiles=True), "recompiles")

    def test_records(self):
        def edit(fn, role=C.FLEX):
            doc = scores_doc(role, self.ds, self.flex if role == C.FLEX else self.ref)
            fn(doc)
            return doc
        self.bad(C.FLEX, edit(lambda d: d["records"].pop()), "missing decisions")
        self.bad(C.FLEX, edit(lambda d: d["records"].append(d["records"][0])), "duplicate record")
        self.bad(C.FLEX, edit(lambda d: d["records"][0].update(input_sha="b" * 64)), "input_sha")
        self.bad(C.FLEX, edit(lambda d: d["records"][0].update(backend="sdpa")), "backend")
        self.bad(C.FLEX, edit(lambda d: d["records"][0].update(instruction_sha="b" * 64)), "instruction_sha")
        self.bad(C.FLEX, edit(lambda d: d["records"][0]["entries"].pop()), "missing decision")
        self.bad(C.FLEX, edit(lambda d: d["records"][0]["entries"].append(
            {"id": "extra", "type": "library", "score": 0.0, "card_hash": SHA})), "missing decision")
        self.bad(C.FLEX, edit(lambda d: d["records"][0]["entries"][2].update(type="runbook")), "type mismatch")
        for bad in (float("nan"), float("inf"), None, True, "1.0"):
            self.bad(C.FLEX, edit(lambda d: d["records"][0]["entries"][0].update(score=bad)), "finite score")
        self.bad(C.FLEX, edit(lambda d: d.update(dataset="w4_dev")), "names W4")
        self.bad(C.FLEX, edit(lambda d: d.update(dataset="other")), "is not")

    def test_identical_inputs(self):
        def pair(**ref_dig):
            flex = C.parse_scores(scores_doc(C.FLEX, self.ds, self.flex), C.FLEX, self.windows, self.ds["dataset"])
            doc = scores_doc(C.REF, self.ds, self.ref, **ref_dig)
            return flex, doc
        for key, value in (("model", "qwen3-0.6b"), ("adapter", "/other"), ("instruction_sha", "c" * 64)):
            flex, doc = pair(**{key: value})
            for r in doc["records"]:
                r["instruction_sha"] = doc["digests"]["instruction_sha"]
            with self.assertRaisesRegex(C.InputError, f"differ in {key}"):
                C.check_parity(flex, C.parse_scores(doc, C.REF, self.windows, self.ds["dataset"]))
        flex, doc = pair()
        doc["records"][0]["entries"][2]["card_hash"] = "d" * 64
        with self.assertRaisesRegex(C.InputError, "different entries or cards"):
            C.check_parity(flex, C.parse_scores(doc, C.REF, self.windows, self.ds["dataset"]))


# ---- replay -----------------------------------------------------------------------------------------------

def one(cands, scores, t, **kw):
    """Replay one family made of the given hooks: ``cands`` is a list of candidate lists (one per hook)."""
    ws = []
    for i, cs in enumerate(cands):
        extra = {k: (v[i] if isinstance(v, list) else v) for k, v in kw.items()}
        ws.append(win(f"h{i}", "f", "calibration", cs, session="s", seq=i, **{"run": "r", **extra}))
    ds = dataset(ws)
    fams = families(ds, {f"h{i}": scores[i] for i in range(len(cands))})
    events = []
    c, nb, delivered, _ = C.replay(fams[0], t, events)
    got = [(wid, cand.id, g) for wid, cand, _, _, g, _ in events if g]
    violations = C.audit(C.parse_dataset(ds, T0), {f"h{i}": scores[i] for i in range(len(cands))}, t, events)
    return C.boundary_metrics(c), nb, got, violations


T = (0.0, 0.0, 1.0, 0.0)


class ReplayTest(unittest.TestCase):
    def test_threshold_equality_fires(self):
        m, _, got, _ = one([[proc("a", 2), lib("l", 2), rb("r", 2)]], [{"agentsmd-a": 0.0, "library/l.md": 0.0,
                                                                      "runbook/r.md": 0.0}], T)
        self.assertEqual(len(got), 3)
        m, _, got, _ = one([[proc("a", 2)]], [{"agentsmd-a": -1e-12}], T)
        self.assertEqual((got, m["procedure"]["fn"]), ([], 1))

    def test_procedure_first_then_score_then_id(self):
        cands = [rb("r", 2), lib("l", 2), proc("b", 2), proc("a", 2), lib("k", 2)]
        s = {"runbook/r.md": 5.0, "library/l.md": 4.0, "agentsmd-b": 1.0, "agentsmd-a": 1.0, "library/k.md": 4.0}
        _, _, got, v = one([cands], [s], T)
        self.assertEqual([g[1] for g in got], ["agentsmd-a", "agentsmd-b", "runbook/r.md", "library/k.md",
                                               "library/l.md"])
        self.assertEqual(v, {"byte": 0, "state": 0, "eligibility": 0})

    def test_hook_cap_is_first_fit(self):
        big = "x" * 1500
        cands = [proc("a", 2, big), proc("b", 2, big), proc("c", 2, "short")]
        m, nb, got, v = one([cands], [{"agentsmd-a": 3, "agentsmd-b": 2, "agentsmd-c": 1}], T)
        self.assertEqual([g[1] for g in got], ["agentsmd-a", "agentsmd-c"])
        self.assertEqual((m["procedure"]["tp"], m["procedure"]["fn"]), (2, 1))  # a budget miss is a miss
        self.assertEqual(nb, 1500 + len("short"))
        m, nb, got, v = one([cands], [{"agentsmd-a": 3, "agentsmd-b": 2, "agentsmd-c": 1}], T, hook_bytes_used=500)
        self.assertEqual([g[1] for g in got], ["agentsmd-a"])  # 500 + 1,500 leaves nothing for c
        m, nb, got, v = one([cands], [{"agentsmd-a": 3, "agentsmd-b": 2, "agentsmd-c": 1}], T, hook_bytes_used=501)
        self.assertEqual([g[1] for g in got], ["agentsmd-c"])  # exact-key bytes count against the hook
        self.assertEqual(v, {"byte": 0, "state": 0, "eligibility": 0})

    def test_run_cap_spans_hooks(self):
        text = "y" * 1900
        hooks = [[proc(f"p{i}", 2, text)] for i in range(5)]
        scores = [{f"agentsmd-p{i}": 1.0} for i in range(5)]
        m, nb, got, v = one(hooks, scores, T)
        self.assertEqual(len(got), 4)  # 4 x 1,900 = 7,600; a fifth does not fit in 8,000
        self.assertEqual(nb, 7600)
        m, nb, got, v = one(hooks, scores, T, run=[f"r{i}" for i in range(5)])
        self.assertEqual(len(got), 5)  # separate runs
        self.assertEqual(v, {"byte": 0, "state": 0, "eligibility": 0})

    def test_inline_downgrade_counts_as_pointer_only(self):
        cands = [proc("a", 2, "p" * 1000), lib("l", 3, inline="i" * 1200)]
        s = {"agentsmd-a": 1.0, "library/l.md": 2.0}
        m, nb, got, v = one([cands], [s], T)
        self.assertEqual(got, [("h0", "agentsmd-a", "text"), ("h0", "library/l.md", "downgrade")])
        self.assertEqual(nb, 1000 + len("Read /lib/l.md in full."))
        self.assertEqual((m["library_pointer"]["tp"], m["library_inline"]["tp"], m["library_inline"]["fn"]),
                         (1, 0, 1))
        m, nb, got, v = one([[lib("l", 3, inline="i" * 1200)]], [s], T)
        self.assertEqual(got, [("h0", "library/l.md", "inline")])
        self.assertEqual((m["library_pointer"]["tp"], m["library_inline"]["tp"]), (1, 1))
        m, nb, got, v = one([[proc("a", 2, "p" * 1990), lib("l", 3, inline="i" * 1200)]], [s], T)
        self.assertEqual(got, [("h0", "agentsmd-a", "text")])  # even the pointer does not fit: omitted
        self.assertEqual((m["library_pointer"]["fn"], m["library_inline"]["fn"]), (1, 1))
        self.assertEqual(v, {"byte": 0, "state": 0, "eligibility": 0})

    def test_library_tiers(self):
        cands = [lib("l", 2, inline="body")]
        for score, want in ((-0.5, []), (0.0, ["pointer"]), (0.99, ["pointer"]), (1.0, ["inline"])):
            _, _, got, _ = one([cands], [{"library/l.md": score}], T)
            self.assertEqual([g[2] for g in got], want, score)
        _, _, got, _ = one([[lib("l", 3)]], [{"library/l.md": 9.0}], T)  # not inline-eligible: pointer only
        self.assertEqual([g[2] for g in got], ["pointer"])
        m, _, _, _ = one([[lib("l", 2, inline="body")]], [{"library/l.md": 9.0}], T)
        self.assertEqual((m["library_inline"]["fp"], m["library_pointer"]["tp"]), (1, 1))  # grade 2 inline: fp

    def test_reads_blocked_and_epochs(self):
        hooks = [[lib("l", 2, key="/target.md")]] * 3
        s = [{"library/l.md": 2.0}] * 3
        _, _, got, _ = one(hooks, s, T, reads=[[], [{"key": "/target.md", "full": False}], []])
        self.assertEqual([g[0] for g in got], ["h0"])  # once per epoch; a partial read never suppresses
        _, _, got, _ = one(hooks, s, T, reads=[[{"key": "/target.md", "full": False}], [], []])
        self.assertEqual([g[0] for g in got], ["h0"])
        m, _, got, _ = one(hooks, s, T, reads=[[{"key": "/target.md", "full": True}], [], []])
        self.assertEqual((got, m["library_pointer"]["fn"]), ([], 0))  # fully read: not eligible at all
        _, _, got, _ = one(hooks, s, T, epoch=[0, 0, 1])
        self.assertEqual([g[0] for g in got], ["h0", "h2"])  # a new epoch serves again
        _, _, got, _ = one(hooks, s, T, epoch=[0, 1, 1], reads=[[{"key": "/target.md", "full": True}], [], []])
        self.assertEqual([g[0] for g in got], ["h1"])  # reads reset with the epoch
        _, _, got, _ = one(hooks, s, T, blocked_keys=[["/target.md"], [], []])
        self.assertEqual([g[0] for g in got], ["h1"])
        _, _, got, _ = one(hooks, s, T, run=["r0", "r1", "r2"])
        self.assertEqual([g[0] for g in got], ["h0"])

    def test_budget_miss_leaves_the_entry_eligible_later(self):
        hooks = [[proc("a", 2, "a" * 1990), lib("l", 2)], [lib("l", 2)]]
        m, _, got, _ = one(hooks, [{"agentsmd-a": 1, "library/l.md": 1}, {"library/l.md": 1}], T,
                           run=["r0", "r1"])
        self.assertEqual([g[:2] for g in got], [("h0", "agentsmd-a"), ("h1", "library/l.md")])
        self.assertEqual((m["library_pointer"]["fn"], m["library_pointer"]["tp"]), (1, 1))

    def test_audit_catches_tampered_deliveries(self):
        ds = dataset([win("w0", "f", "calibration", [proc("a", 2, "x" * 1500), proc("b", 2, "y" * 1500)])])
        windows = C.parse_dataset(ds, T0)
        s = {"w0": {"agentsmd-a": 1.0, "agentsmd-b": 1.0}}
        a, b = windows[0].candidates
        over = [("w0", a, 1.0, "text", "text", 1500), ("w0", b, 1.0, "text", "text", 1500)]
        self.assertEqual(C.audit(windows, s, T, over)["byte"], 1)
        below = [("w0", a, 1.0, "text", "text", 1500)]
        self.assertEqual(C.audit(windows, s, (2.0, 0, 1, 0), below)["eligibility"], 1)
        twice = dataset([win("w0", "f", "calibration", [proc("a", 2)], session="s", seq=0),
                         win("w1", "f", "calibration", [proc("a", 2)], session="s", seq=1)])
        windows = C.parse_dataset(twice, T0)
        s = {"w0": {"agentsmd-a": 1.0}, "w1": {"agentsmd-a": 1.0}}
        ev = [(w.id, w.candidates[0], 1.0, "text", "text", w.candidates[0].text_bytes) for w in windows]
        self.assertEqual(C.audit(windows, s, T, ev)["state"], 1)


# ---- the grid search --------------------------------------------------------------------------------------

def random_families(seed, n_fams=8, grid=C.GRID):
    """Families that exercise every search path: budget-free, split, joint, control formula and fallback, static
    and dynamic eligible support, and runs whose later exact-key bytes go over the run cap."""
    rng = random.Random(seed)
    windows, scores = [], {}

    def score():
        r = rng.random()
        if r < 0.25:
            return rng.choice(grid)  # exactly on a threshold
        if r < 0.35:
            return rng.choice((-9.0, 7.5))  # outside the grid
        return round(rng.uniform(grid[0] - 0.7, grid[-1] + 0.7), 3)

    for f in range(n_fams):
        control = f % 3 == 0
        hooks = rng.choice((1, 2, 3, 6))
        big = rng.random() < 0.6
        runs = rng.choice(("one", "each", "pairs"))
        heavy = rng.random() < 0.35  # later hooks' exact-key bytes can push an early delivery over 8,000
        run_bytes = {}
        for h in range(hooks):
            wid = f"f{f}h{h}"
            cands, s = [], {}
            pool = [("procedure", i) for i in range(4)] + [("library", i) for i in range(5)] + \
                   [("runbook", i) for i in range(3)]
            for kind, i in rng.sample(pool, rng.randint(2, 8)):
                g = rng.choice((0, 1)) if control else rng.choice((0, 1, 2, 3))
                size = rng.randint(300, 1900) if big else rng.randint(5, 60)
                if kind == "procedure":
                    c = proc(i, g, "p" * size)
                elif kind == "library":
                    c = lib(i, g, inline=("i" * size) if rng.random() < 0.7 else None,
                            pointer=f"/lib/{i}" + "q" * (rng.randint(0, 900) if big else 0))
                else:
                    c = rb(i, g)
                cands.append(c)
                s[c["id"]] = score()
            run = {"one": "r", "each": f"r{h}", "pairs": f"r{h // 2}"}[runs]
            reads = [{"key": f"/lib/{rng.randrange(5)}.md", "full": rng.random() < 0.5}] if rng.random() < 0.3 else []
            used = rng.choice((0, 300, 1500, 1990, 2000) if heavy and h else (0, 0, 300))
            used = min(used, C.RUN_BYTES - run_bytes.get(run, 0))
            run_bytes[run] = run_bytes.get(run, 0) + used
            windows.append(win(wid, f"fam{f}", "calibration", cands, session=f"s{f}", run=run,
                               epoch=0 if h < 4 else 1, seq=h, reads=reads,
                               blocked_keys=["/rb/0.md"] if rng.random() < 0.2 else [],
                               hook_bytes_used=used))
            scores[wid] = s
    return families(dataset(windows), scores)


SMALL_GRIDS = ((-1.0, -0.5, 0.0, 0.5, 1.0), (-6.0, -3.0, 0.0, 3.0, 6.0), (-2.0, 0.0, 2.0, 4.0))


class GridSearchTest(unittest.TestCase):
    def test_fast_equals_brute_force_on_small_grids(self):
        """Every counter, byte violations and eligible support included, at every tuple; every path is hit."""
        paths = {"free": 0, "split": 0, "joint": 0, "ctl_formula": 0, "ctl_fallback": 0, "support_static": 0,
                 "support_dynamic_free": 0, "support_dynamic_joint": 0, "violating_tuples": 0,
                 "violating_and_otherwise_best": 0}
        for seed in range(12):
            for grid in SMALL_GRIDS:
                fams = random_families(seed, grid=grid)
                for f in fams:
                    if f.control:
                        paths["ctl_formula" if C.single_fit(f) else "ctl_fallback"] += 1
                    for p in C.components(f):
                        paths["free" if C.budget_free(p) else "split" if C.run_cap_slack(p) else "joint"] += 1
                    static, dynamic = C.support_split(f)
                    paths["support_static"] += bool(static)
                    if dynamic:
                        free = all(C.budget_free(p) for p in C.components(f))
                        paths["support_dynamic_free" if free else "support_dynamic_joint"] += 1
                brute = list(C.tabulate_brute(fams, grid))
                with self.subTest(seed=seed, grid=grid):
                    self.assertEqual(list(C.tabulate(fams, grid)), brute)
                violating = [c for _, c in brute if c[C.VIOLATION_F]]
                paths["violating_tuples"] += len(violating)
                if violating:
                    best = max(C._f1_sum(c) for _, c in brute)
                    paths["violating_and_otherwise_best"] += any(C._f1_sum(c) == best for c in violating)
        self.assertTrue(all(paths.values()), paths)

    def test_fast_equals_brute_force_on_the_contract_grid(self):
        fams = random_families(99, n_fams=3)
        fast, brute = C.tabulate(fams), C.tabulate_brute(fams)
        n = 0
        for a, b in zip(fast, brute):
            self.assertEqual(a, b)
            n += 1
        self.assertEqual(n, 187500)
        self.assertIsNone(next(fast, None))

    def test_contract_grid(self):
        self.assertEqual(len(C.GRID), 25)
        self.assertEqual((C.GRID[0], C.GRID[-1]), (-6.0, 6.0))
        self.assertTrue(all(b - a == 0.5 for a, b in zip(C.GRID, C.GRID[1:])))
        idx = list(C.valid_indices(25))
        self.assertEqual(len(idx), 25 * 25 * 300)
        self.assertTrue(all(jl < ji for _, jl, ji, _ in idx))

    def test_workers_give_identical_tables(self):
        fams = random_families(5, n_fams=6)
        grid = SMALL_GRIDS[0]
        self.assertEqual(list(C.tabulate(fams, grid, workers=3)), list(C.tabulate(fams, grid)))


def counts(*per_boundary, nbytes=0, ctl=0, viol=0, support=(100, 100, 100, 100)):
    out = []
    for tp, fp, fn in per_boundary:
        out += [tp, fp, fn]
    return out + [nbytes, ctl, viol, *support]


def perfect(nbytes=0, ctl=0, **kw):
    return counts((10, 0, 0), (10, 0, 0), (10, 0, 0), (10, 0, 0), nbytes=nbytes, ctl=ctl, **kw)


class ChooseTest(unittest.TestCase):
    def test_tie_breakers_in_order(self):
        table = [((0, 0, 1, 0), counts((5, 5, 0), (10, 0, 0), (10, 0, 0), (10, 0, 0))),
                 ((0, 0, 2, 0), perfect(500, 1)),
                 ((0, 0, 3, 0), perfect(400, 0)),
                 ((1, 0, 3, 0), perfect(300, 0)),
                 ((2, 0, 3, 0), perfect(300, 0)),
                 ((1, 1, 3, 0), perfect(300, 0))]
        idx, _, feasible = C.choose(iter(table), 100, "pilot")
        self.assertEqual((idx, feasible), ((2, 0, 3, 0), 6))
        self.assertEqual(C.choose(iter(table[:3]), 100, "pilot")[0], (0, 0, 3, 0))  # fewer bytes
        self.assertEqual(C.choose(iter(table[:2]), 100, "pilot")[0], (0, 0, 2, 0))  # higher mean F1
        self.assertEqual(C.choose(iter([table[1], table[2]][::-1]), 100, "pilot")[0], (0, 0, 3, 0))

    def test_fewer_control_failures_beat_fewer_bytes(self):
        table = [((0, 0, 1, 0), perfect(10, 1)), ((0, 0, 2, 0), perfect(900, 0))]
        self.assertEqual(C.choose(iter(table), 100, "pilot")[0], (0, 0, 2, 0))

    def test_control_feasibility(self):
        table = [((0, 0, 1, 0), perfect(0, 2))]
        self.assertEqual(C.choose(iter(table), 100, "pilot")[0], None)  # CP95 of 2/100 > 5%
        table = [((0, 0, 1, 0), perfect(0, 1))]
        self.assertEqual(C.choose(iter(table), 100, "pilot")[0], (0, 0, 1, 0))
        self.assertEqual(C.choose(iter(table), 0, "pilot")[0], None)  # no controls: fail closed

    def test_release_minima_and_undefined_ratios(self):
        def best(c, profile="release"):
            return C.choose(iter([((0, 0, 1, 0), c)]), 100, profile)[0]
        self.assertIsNotNone(best(counts((9, 1, 1), (9, 1, 1), (19, 1, 8), (9, 1, 1))))
        self.assertIsNone(best(counts((8, 1, 0), (9, 1, 1), (19, 1, 8), (9, 1, 1))))  # P 0.889
        self.assertIsNone(best(counts((9, 1, 2), (9, 1, 1), (19, 1, 8), (9, 1, 1))))  # R 0.818
        self.assertIsNone(best(counts((9, 1, 1), (9, 1, 1), (18, 1, 7), (9, 1, 1))))  # inline P 0.947
        self.assertIsNone(best(counts((9, 1, 1), (9, 1, 1), (19, 1, 9), (9, 1, 1))))  # inline R 0.679
        self.assertIsNone(best(counts((9, 1, 1), (9, 1, 1), (19, 1, 8), (0, 0, 0))))  # undefined
        self.assertIsNotNone(best(counts((9, 1, 1), (9, 1, 1), (19, 1, 8), (0, 0, 0)), "pilot"))

    def test_pilot_counts_an_undefined_f1_as_zero(self):
        table = [((0, 0, 1, 0), counts((1, 0, 0), (1, 0, 0), (1, 0, 0), (0, 0, 0))),
                 ((0, 0, 2, 0), counts((1, 0, 0), (1, 0, 0), (1, 0, 0), (1, 1, 0)))]
        self.assertEqual(C.choose(iter(table), 100, "pilot")[0], (0, 0, 2, 0))


# ---- end to end -------------------------------------------------------------------------------------------

class CalibrateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pilot = good(40, 60)  # 200 windows, 100 per half, 60 controls per half
        cls.release = good(100, 100)

    def test_pilot_passes_and_emits_the_exact_policy_block(self):
        ds, flex, ref = self.pilot
        r = run(ds, flex, ref)
        self.assertTrue(r["passed"], r["failures"])
        self.assertEqual((r["gate_profile"], r["release_gate_passed"]), ("pilot", False))
        self.assertEqual(list(r["policy"]), list(C.POLICY_KEYS))
        self.assertEqual(r["policy"], {"policy_id": "flex-w8a8-pilot-2027-01", "adapter": "q4b-cloud-step64-w8a8c",
                                       "backend": "flex", "instruction_sha": SHA, "procedure_min": 3.0,
                                       "library_min": 3.0, "library_inline_min": 5.0, "runbook_min": 3.0})
        service.validate_policy(r["policy"])
        self.assertEqual(r["calibration"]["objective_mean_f1"], 1.0)
        ver = r["verification"]
        self.assertEqual({b: v["flips"] for b, v in ver["flips"].items()}, dict.fromkeys(C.BOUNDARIES, 0))
        self.assertEqual(ver["flips"]["procedure"]["pairs"], 200)
        self.assertAlmostEqual(ver["drift"]["all"]["mean_signed"], 0.001, places=9)
        self.assertAlmostEqual(ver["drift"]["all"]["max_abs"], 0.001, places=9)
        self.assertEqual(set(ver[C.FLEX]["per_procedure"]), {"agentsmd-a", "agentsmd-b"})
        self.assertEqual(ver[C.FLEX]["per_procedure"]["agentsmd-a"]["tp"], 40)
        self.assertEqual(ver[C.FLEX]["controls"], {"families": 60, "failed": 0, "cp95_upper": C.cp_upper(0, 60)})
        self.assertEqual(r["inputs"]["windows"], 200)
        self.assertEqual(r["grid"]["tuples"], 187500)
        json.dumps(r, allow_nan=False)

    def test_release_passes_with_full_support(self):
        ds, flex, ref = self.release
        r = run(ds, flex, ref, profile="release")
        self.assertTrue(r["passed"], r["failures"])
        self.assertTrue(r["release_gate_passed"])
        self.assertEqual(r["policy"]["policy_id"], "flex-w8a8-2027-01")

    def test_release_refuses_pilot_sized_support(self):
        ds, flex, ref = self.pilot
        r = run(ds, flex, ref, profile="release")
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        self.assertIn("calibration procedure: 40 positive families < 100", r["failures"])
        self.assertIn("verification: 60 control families < 100", r["failures"])

    def test_policy_id_carries_the_profile(self):
        ds, flex, ref = self.pilot
        with self.assertRaisesRegex(C.InputError, "pilot policy_id must contain"):
            run(ds, flex, ref, policy_id="flex-w8a8-2027-01")
        with self.assertRaisesRegex(C.InputError, "release policy_id must not"):
            run(ds, flex, ref, profile="release", policy_id="flex-pilot-1")
        with self.assertRaisesRegex(C.InputError, "gate profile"):
            run(ds, flex, ref, profile="shadow", policy_id="x")

    def test_window_minima(self):
        ds, flex, ref = good(30, 59)  # 89 per half, 178 windows
        r = run(ds, flex, ref)
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        self.assertIn("windows: 178 < 180", r["failures"])
        self.assertIn("calibration windows: 89 < 90", r["failures"])
        ds, flex, ref = good(31, 60)
        ds["windows"] = [w for w in ds["windows"] if not w["window_id"].startswith("w-ver-pos-30")]
        r = run(ds, flex, ref)  # 181 windows, but verification has 90 - 1
        self.assertEqual(r["inputs"]["verification_windows"], 90)
        self.assertTrue(r["passed"], r["failures"])

    def flipped(self, k, cid="agentsmd-a"):
        ds, flex, ref = self.pilot
        flex = copy.deepcopy(flex)
        ver = [w["window_id"] for w in ds["windows"] if w["window_id"].startswith("w-ver-pos")]
        for wid in ver[:k]:
            flex[wid][cid] = 2.9  # below the frozen 3.0; the reference stays near 3.2
        return run(ds, flex, ref)

    def test_flip_gate_at_one_percent(self):
        r = self.flipped(2)  # 2 / 200 procedure pairs = 1%
        self.assertTrue(r["passed"], r["failures"])
        self.assertEqual(r["verification"]["flips"]["procedure"], {"flips": 2, "pairs": 200, "rate": 0.01})
        r = self.flipped(3)
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        self.assertIn("verification procedure: 3/200 fire flips > 1%", r["failures"])
        r = self.flipped(4, "runbook/r0.md")
        self.assertEqual(r["verification"]["flips"]["runbook"]["flips"], 1)  # only one window has r0
        ds, flex, ref = self.pilot
        flex = copy.deepcopy(flex)
        for w in ds["windows"]:
            if w["window_id"].startswith("w-ver-pos"):
                for c in w["candidates"]:
                    if c["id"].startswith("library/x"):
                        flex[w["window_id"]][c["id"]] = 4.9  # inline boundary only
        r = run(ds, flex, ref)
        self.assertEqual(r["verification"]["flips"]["library_inline"]["flips"], 40)
        self.assertEqual(r["verification"]["flips"]["library_pointer"]["flips"], 0)
        self.assertEqual(r["verification"]["flips"]["library_inline"]["pairs"], 140)  # inline-eligible only
        self.assertIn("verification library_inline: 40/140 fire flips > 1%", r["failures"])

    def test_recompiles_and_sequences(self):
        ds, flex, ref = self.pilot
        for kw, pattern in (({"flex_kw": {"recompiles": 1}}, f"{C.FLEX}: recompiles 1"),
                            ({"flex_kw": {"recompiles": None}}, f"{C.FLEX}: recompiles None"),
                            ({"ref_kw": {"sequences": {ds['windows'][0]['window_id']: 2}}},
                             f"{C.REF}: 1 windows not scored in exactly one sequence")):
            r = run(ds, flex, ref, **kw)
            self.assertFalse(r["passed"])
            self.assertIsNone(r["policy"])
            self.assertTrue(any(f.startswith(pattern) for f in r["failures"]), r["failures"])

    def test_missing_controls_fail_closed(self):
        ds, flex, ref = good(100, 0)
        r = run(ds, flex, ref)
        self.assertFalse(r["passed"])
        self.assertIn("calibration: no all-negative control families", r["failures"])
        self.assertIn("calibration: no feasible threshold tuple", r["failures"])

    def test_served_controls_fail_the_cp_gate(self):
        ds, flex, ref = self.pilot
        flex, ref = copy.deepcopy(flex), copy.deepcopy(ref)
        for w in ds["windows"]:
            if w["window_id"].startswith("w-ver-ctl") and int(w["window_id"].rsplit("-", 1)[1]) < 3:
                flex[w["window_id"]]["agentsmd-a"] = ref[w["window_id"]]["agentsmd-a"] = 4.0
        r = run(ds, flex, ref)
        self.assertEqual(r["verification"][C.FLEX]["controls"]["failed"], 3)
        self.assertTrue(any(f.startswith("verification: control CP95") for f in r["failures"]), r["failures"])

    def test_deterministic(self):
        ds, flex, ref = self.pilot
        self.assertEqual(json.dumps(run(ds, flex, ref)), json.dumps(run(copy.deepcopy(ds), flex, ref)))


# ---- Round-2 audit regressions (#109) -----------------------------------------------------------------------

def exact_counts(windows, scores, t):
    """Honest counters at one tuple: a full replay of every family (the brute-force reference)."""
    acc = [0] * C.N_FIELDS
    for f in C.prepare(windows, scores):
        for i, x in enumerate(C._family_counts(f, t)):
            acc[i] += x
    return acc


class IdentityAndRecheckTest(unittest.TestCase):
    """Astra B1, Opus B1/B2, Neon Note 1: one id is one type, and the chosen tuple is re-checked exactly."""

    def test_an_id_under_two_types_is_refused(self):
        shared = {"id": "shared/entry.md", "version": "v1"}
        ds = dataset([win("a0", "fa", "calibration", [{**rb("x", 2), **shared}]),
                      win("b0", "fb", "verification", [{**lib("x", 2), **shared}])])
        with self.assertRaisesRegex(C.InputError, "is a library here and a runbook in another window"):
            C.parse_dataset(ds, T0)
        ds, flex, ref = good(40, 60)
        ds = copy.deepcopy(ds)
        w = next(w for w in ds["windows"] if w["window_id"] == "w-ver-pos-3")
        w["candidates"] = [c for c in w["candidates"] if c["type"] != "library"] + [
            {**lib("q", 2), "id": "runbook/r0.md"}]  # the id of a calibration Runbook entry
        flex, ref = copy.deepcopy(flex), copy.deepcopy(ref)
        for m in (flex, ref):
            m["w-ver-pos-3"] = {c["id"]: 0.0 for c in w["candidates"]}
        with self.assertRaisesRegex(C.InputError, "an id names one entry type"):
            run(ds, flex, ref)

    def test_a_search_counter_that_disagrees_with_the_exact_replay_fails_closed(self):
        ds, flex, ref = good(100, 100)
        lie = perfect(0, 0)  # claims a perfect, fully supported tuple where nothing is delivered at all
        with mock.patch.object(C, "tabulate", lambda *a, **k: iter([((24, 23, 24, 24), lie)])):
            r = run(ds, flex, ref, profile="release")
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        self.assertFalse(r["release_gate_passed"])
        self.assertTrue(any(f.startswith("calibration: fast search and exact replay disagree") for f in r["failures"]),
                        r["failures"])

    def test_an_undefined_calibration_metric_never_emits_a_release_policy(self):
        ds, flex, ref = good(100, 100)
        windows = [w for w in C.parse_dataset(ds, T0) if w.half == "calibration"]
        idx = (24, 6, 16, 6)  # procedure_min 6.0: no procedure fires, so procedure precision is undefined
        t = tuple(C.GRID[j] for j in idx)
        honest = exact_counts(windows, flex, t)
        self.assertEqual(honest[0] + honest[1], 0)
        with mock.patch.object(C, "choose", lambda *a: (idx, honest, 1)):
            r = run(ds, flex, ref, profile="release")
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        self.assertIn("calibration: procedure: undefined ratio (tp 0, fp 0, fn 100)", r["failures"])
        self.assertFalse(any("disagree" in f for f in r["failures"]), r["failures"])


def suppressed_inline_family(half, i):
    """Two hooks of one epoch: hook 0 serves x as a grade-2 pointer, so hook 1's grade-3 inline x is suppressed."""
    f = f"{half[:3]}-sup-{i}"
    return [win(f"w-{f}-0", f, half, [proc("a", 2), lib(f"sx{i}", 2, inline="Inline body of x."), lib(f"sy{i}", 2),
                                      rb(f"sr{i}", 2)], session=f"s-{f}", seq=0),
            win(f"w-{f}-1", f, half, [proc("b", 0), lib(f"sx{i}", 3, inline="Inline body of x.")], session=f"s-{f}",
                seq=1)]


def with_suppressed(halves, n=99):
    """good(1, 100) plus ``n`` suppressed-inline families in each of ``halves``."""
    ds, flex, ref = good(1, 100)
    ds = copy.deepcopy(ds)
    flex, ref = copy.deepcopy(flex), copy.deepcopy(ref)
    for half in halves:
        for i in range(n):
            for w in suppressed_inline_family(half, i):
                ds["windows"].append(w)
                ref[w["window_id"]] = {c["id"]: BASE[c["grade"]] + jitter(w["window_id"], c["id"])
                                       for c in w["candidates"]}
                flex[w["window_id"]] = {k: v + 0.001 for k, v in ref[w["window_id"]].items()}
    return ds, flex, ref


class EligibleSupportTest(unittest.TestCase):
    """Astra B2: release support counts families with an eligible positive pair, on both halves."""

    def test_suppressed_inline_support_fails_release_and_writes_no_policy(self):
        ds, flex, ref = with_suppressed(C.HALVES)
        r = run(ds, flex, ref, profile="release")
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        for h in C.HALVES:  # before suppression every boundary has 100 families: the old gate passed
            self.assertEqual({b: r["inputs"]["support"][h][b] for b in C.BOUNDARIES}, dict.fromkeys(C.BOUNDARIES, 100))
        self.assertIn("calibration: no feasible threshold tuple", r["failures"])
        cal = [w for w in C.parse_dataset(ds, T0) if w.half == "calibration"]
        at = exact_counts(cal, flex, (3.0, 3.0, 5.0, 3.0))  # the tuple the old search chose
        self.assertEqual(at[C.SUPPORT_F + 2], 1)  # one family keeps an eligible grade-3 inline pair
        with tempfile.TemporaryDirectory() as d:
            paths = {k: Path(d) / f"{k}.json" for k in ("dataset", "flex", "ref")}
            docs = {"dataset": ds, "flex": scores_doc(C.FLEX, ds, flex), "ref": scores_doc(C.REF, ds, ref)}
            for k, obj in docs.items():
                paths[k].write_text(json.dumps(obj))
            out = Path(d) / "policy.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = C.main(["calibrate", "--dataset", str(paths["dataset"]), "--flex", str(paths["flex"]),
                               "--ref", str(paths["ref"]), "--log-start-ts", str(T0), "--policy-id", "flex-1",
                               "--out-policy", str(out), "--workers", "1"])
            self.assertEqual(code, 1)
            self.assertFalse(out.exists())

    def test_verification_support_is_eligible_support(self):
        ds, flex, ref = with_suppressed(("verification",))
        ds = copy.deepcopy(ds)  # calibration: a fully supported half; verification: suppressed inline support
        extra, extra_flex, extra_ref = good(99, 0)
        for w in extra["windows"]:
            if w["half"] == "calibration":
                w = copy.deepcopy(w)
                w["window_id"] += "-b"
                w["family_id"] += "-b"
                w["session_id"] += "-b"
                ds["windows"].append(w)
                ref[w["window_id"]] = extra_ref[w["window_id"][:-2]]
                flex[w["window_id"]] = extra_flex[w["window_id"][:-2]]
        r = run(ds, flex, ref, profile="release")
        self.assertEqual(r["chosen"], {"procedure_min": 3.0, "library_min": 3.0, "library_inline_min": 5.0,
                                       "runbook_min": 3.0})
        self.assertEqual(r["verification"][C.FLEX]["eligible_support"]["library_inline"], 1)
        self.assertEqual(r["inputs"]["support"]["verification"]["library_inline"], 100)
        self.assertIn("verification library_inline: 1 eligible positive families < 100", r["failures"])
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])

    def test_support_split(self):
        ds = dataset(suppressed_inline_family("calibration", 0))
        s = {w["window_id"]: {c["id"]: 1.0 for c in w["candidates"]} for w in ds["windows"]}
        (fam,) = families(ds, s)
        self.assertEqual(C.support_split(fam), ({0, 1, 3}, {2}))


def dynamic_family(f, combo, s0, s1, half="calibration"):
    """Two hooks of one epoch whose positives for each boundary in ``combo`` appear only at hook 1. Without the
    pointer boundary (1), hook 0 already holds a grade-2 inline Library pair, so only the inline boundary is dynamic."""
    h0, h1 = [], []
    if 0 in combo:
        h0.append(proc(f"d{f}", 0))
        h1.append(proc(f"d{f}", 2))
    if combo & {1, 2}:
        inline = "Inline body of d." if 2 in combo else None
        h0.append(lib(f"d{f}", 0 if 1 in combo else 2, inline=inline))
        h1.append(lib(f"d{f}", 3 if 2 in combo else 2, inline=inline))
    if 3 in combo:
        h0.append(rb(f"d{f}", 0))
        h1.append(rb(f"d{f}", 2))
    ws = [win(f"w-{f}-{i}", f, half, h, session=f"s-{f}", seq=i) for i, h in enumerate((h0, h1))]
    return ws, {w["window_id"]: dict.fromkeys((c["id"] for c in w["candidates"]), s)
                for w, s in zip(ws, (s0, s1))}


def dynamic_fuzz(seed, grid, n_fams=6):
    """Families of two or three hooks in one epoch that reuse ids of every type with fresh grades, so dynamic
    support spans types; most are budget-free, some are not."""
    rng = random.Random(seed)
    windows, scores = [], {}
    for f in range(n_fams):
        big = rng.random() < 0.25
        inline = [rng.random() < 0.6 for _ in range(3)]
        pool = [("procedure", i) for i in range(2)] + [("library", i) for i in range(3)] + \
               [("runbook", i) for i in range(2)]
        for h in range(rng.choice((2, 3))):
            cands, s = [], {}
            for kind, i in rng.sample(pool, rng.randint(2, len(pool))):
                g = rng.choice((0, 0, 1, 2, 3))
                size = rng.randint(300, 1900) if big else rng.randint(5, 60)
                c = (proc(i, g, "p" * size) if kind == "procedure" else
                     lib(i, g, inline=("i" * size) if inline[i] else None) if kind == "library" else rb(i, g))
                cands.append(c)
                r = rng.random()
                s[c["id"]] = rng.choice(grid) if r < 0.3 else round(rng.uniform(grid[0] - 0.7, grid[-1] + 0.7), 3)
            wid = f"d{f}h{h}"
            windows.append(win(wid, f"dfam{f}", "calibration", cands, session=f"ds{f}", run=f"dr{f}-{h}", seq=h))
            scores[wid] = s
    return families(dataset(windows), scores)


def first_difference(fast, brute):
    """None when two tabulations agree, else the first differing pair (cheap to report on any grid)."""
    fast, brute = list(fast), list(brute)
    if len(fast) != len(brute):
        return ("lengths", len(fast), len(brute))
    return next(((a, b) for a, b in zip(fast, brute) if a != b), None)


CROSS_TYPE = ({0, 1}, {0, 2}, {0, 3}, {1, 3}, {2, 3})
TYPE_OF = {0: "procedure", 1: "library", 2: "library", 3: "runbook"}


class CrossTypeSupportTest(unittest.TestCase):
    """R2-B1 (Neon Blocking #1, Astra seed 27): a budget-free per-type support replay counts only the boundaries
    it owns. Types held at inf there deliver nothing, so their later positives looked eligible and were counted a
    second time on top of their own replay."""

    def test_every_cross_type_dynamic_combination(self):
        for combo in CROSS_TYPE:
            for grid in SMALL_GRIDS:
                for s0 in (grid[0] - 1, grid[1], grid[2] + 0.2, grid[-1] + 1):
                    for s1 in (grid[0] - 1, grid[1], grid[2] + 0.2, grid[-1] + 1):
                        ws, s = dynamic_family("x", combo, s0, s1)
                        (fam,) = families(dataset(ws), s)
                        with self.subTest(combo=combo, grid=grid, s0=s0, s1=s1):
                            self.assertEqual(C.support_split(fam)[1], combo)
                            self.assertTrue(all(C.budget_free(p) for p in C.components(fam)))
                            fast = list(C.tabulate([fam], grid))
                            self.assertIsNone(first_difference(fast, C.tabulate_brute([fam], grid)))
                            for _, c in fast:  # one family supports a boundary at most once
                                self.assertTrue(all(c[C.SUPPORT_F + b] in (0, 1) for b in range(4)), c)

    def test_astra_seed_27(self):
        grid = SMALL_GRIDS[2]
        fams = random_families(27, grid=grid)
        self.assertTrue(any(len({TYPE_OF[b] for b in C.support_split(f)[1]}) > 1 for f in fams))
        self.assertIsNone(first_difference(C.tabulate(fams, grid), C.tabulate_brute(fams, grid)))

    def test_multi_type_dynamic_fuzz(self):
        seen = {"cross_free": 0, "cross_joint": 0}
        for seed in range(20):
            for grid in SMALL_GRIDS:
                fams = dynamic_fuzz(seed, grid)
                for f in fams:
                    if len({TYPE_OF[b] for b in C.support_split(f)[1]}) > 1:
                        free = all(C.budget_free(p) for p in C.components(f))
                        seen["cross_free" if free else "cross_joint"] += 1
                with self.subTest(seed=seed, grid=grid):
                    self.assertIsNone(first_difference(C.tabulate(fams, grid), C.tabulate_brute(fams, grid)))
        self.assertTrue(all(seen.values()), seen)

    def test_a_multi_type_dynamic_family_end_to_end(self):
        ds, flex, ref = good(100, 100)
        ds, flex, ref = copy.deepcopy(ds), copy.deepcopy(flex), copy.deepcopy(ref)
        h0, h1 = [proc("dyn", 0), lib("dyn", 0), rb("dyn", 0)], [proc("dyn", 2), lib("dyn", 2), rb("dyn", 2)]
        for i, cands in enumerate((h0, h1)):
            w = win(f"w-cal-dyn-{i}", "cal-dyn", "calibration", cands, session="s-cal-dyn", seq=i)
            ds["windows"].append(w)
            ref[w["window_id"]] = {c["id"]: BASE[c["grade"]] + jitter(w["window_id"], c["id"]) for c in cands}
            flex[w["window_id"]] = {k: v + 0.001 for k, v in ref[w["window_id"]].items()}
        cal = [w for w in C.parse_dataset(ds, T0) if w.half == "calibration"]
        (fam,) = [f for f in C.prepare(cal, flex) if f.id == "cal-dyn"]
        self.assertEqual(C.support_split(fam), (set(), {0, 1, 3}))
        self.assertTrue(all(C.budget_free(p) for p in C.components(fam)))
        self.assertIsNone(first_difference(C.tabulate([fam]), C.tabulate_brute([fam])))  # the contract grid
        r = run(ds, flex, ref, profile="release")
        self.assertTrue(r["passed"], r["failures"])
        self.assertTrue(r["release_gate_passed"])
        self.assertEqual({b: r["inputs"]["support"]["calibration"][b] for b in C.BOUNDARIES},
                         {"procedure": 101, "library_pointer": 101, "library_inline": 100, "runbook": 101})
        idx = tuple(C.GRID.index(r["chosen"][k]) for k in C.POLICY_KEYS[4:])
        t = tuple(C.GRID[j] for j in idx)
        self.assertEqual(dict(C.tabulate(C.prepare(cal, flex)))[idx], exact_counts(cal, flex, t))
        self.assertEqual(exact_counts(cal, flex, t)[C.SUPPORT_F:C.SUPPORT_F + 4], [101, 101, 100, 101])


class ViolationFeasibilityTest(unittest.TestCase):
    """Astra B3: a tuple whose earlier delivery leaves later exact-key bytes over the run cap is infeasible, and
    the search goes on to the best feasible tuple."""

    def test_exact_key_bytes_after_a_delivery_make_the_tuple_infeasible(self):
        ds, flex, ref = good(100, 100)
        ds, flex, ref = copy.deepcopy(ds), copy.deepcopy(flex), copy.deepcopy(ref)
        for m in (flex, ref):  # positive procedures near 4.2, so procedure_min 4.0 keeps them
            for w in ds["windows"]:
                if "-pos-" in w["window_id"]:
                    m[w["window_id"]]["agentsmd-a"] += 1.0
        hooks = [[proc("c", 2, "c" * 100)]] + [[proc("b", 0)]] * 4
        for i, (cands, used) in enumerate(zip(hooks, (0, 2000, 2000, 2000, 1920))):
            w = win(f"w-cal-budget-{i}", "cal-budget", "calibration", cands, session="s-budget", run="r-budget",
                    seq=i, hook_bytes_used=used)
            ds["windows"].append(w)
            score = 3.7 if i == 0 else -4.2  # c fires at procedure_min 3.5 and below, never at 4.0
            ref[w["window_id"]] = {c["id"]: score for c in cands}
            flex[w["window_id"]] = {c["id"]: score + 0.001 for c in cands}
        r = run(ds, flex, ref, profile="release")
        self.assertTrue(r["passed"], r["failures"])
        self.assertTrue(r["release_gate_passed"])
        self.assertEqual(r["chosen"], {"procedure_min": 4.0, "library_min": 3.0, "library_inline_min": 5.0,
                                       "runbook_min": 3.0})
        self.assertEqual(r["calibration"]["violations"], {"byte": 0, "state": 0, "eligibility": 0})
        cal = [w for w in C.parse_dataset(ds, T0) if w.half == "calibration"]
        fams = C.prepare(cal, flex)
        table = dict(C.tabulate(fams))
        for idx, viol in (((19, 18, 22, 18), 1), ((20, 18, 22, 18), 0)):  # (3.5, 3, 5, 3) and (4, 3, 5, 3)
            t = tuple(C.GRID[j] for j in idx)
            self.assertEqual(table[idx], exact_counts(cal, flex, t), t)
            self.assertEqual(table[idx][C.VIOLATION_F], viol, t)
        self.assertGreater(C._f1_sum(table[(19, 18, 22, 18)]), C._f1_sum(table[(20, 18, 22, 18)]))


def flip_windows(n_inline, n_long, inline_flips, long_flips):
    """Library entries at T = (0, 0, 1, 0): inline-eligible ones and long (pointer-only) ones. A flipped entry
    scores 0.5 on flex and 1.5 on bf16: it fires the pointer either way and crosses only the inline threshold."""
    ws, flex, ref = [], {}, {}
    for i in range(n_inline + n_long):
        inline = i < n_inline
        c = lib(f"e{i}", 2, inline="Inline body." if inline else None)
        wid = f"fw-{i}"
        ws.append(win(wid, f"ff-{i}", "verification", [c, proc("a", 2), rb(f"r{i}", 2)]))
        flipped = i < inline_flips if inline else i - n_inline < long_flips
        ref[wid] = {c["id"]: 1.5, "agentsmd-a": 1.0, f"runbook/r{i}.md": 1.0}
        flex[wid] = {**ref[wid], c["id"]: 0.5 if flipped else 1.5}
    return C.parse_dataset(dataset(ws), T0), flex, ref


class InlineFlipTest(unittest.TestCase):
    """Neon Blocking #1, Opus N6: the inline flip rate is over inline-eligible Library entries only."""

    def test_inline_flip_denominator(self):
        for name, args, pairs, flipped, verdict in (
                ("dilution", (10, 90, 1, 0), 10, 1, "fail"),   # 1/100 = 1% would pass; 1/10 = 10% fails
                ("phantom", (10, 90, 0, 10), 10, 0, "pass"),   # 10/100 would fail; long entries have no inline tier
                ("all long", (0, 90, 0, 10), 0, 0, "fail")):   # no inline pair at all: undefined, fail closed
            with self.subTest(name):
                windows, flex, ref = flip_windows(*args)
                res = C.flips(windows, flex, ref, T)
                self.assertEqual((res["library_inline"]["pairs"], res["library_inline"]["flips"]), (pairs, flipped))
                self.assertEqual(res["library_pointer"], {"flips": 0, "pairs": 100 if pairs else 90, "rate": 0.0})
                inline = [m for m in C.flip_failures("verification", res) if "library_inline" in m]
                self.assertEqual("fail" if inline else "pass", verdict, inline)
                if not pairs:
                    self.assertEqual(inline, ["verification library_inline: no pairs, flip rate undefined"])


class CalibrationFlipTest(unittest.TestCase):
    """Astra H1: the flip gate holds on the calibration half too."""

    def test_corrupted_calibration_reference_fails(self):
        ds, flex, ref = good(40, 60)
        ref = copy.deepcopy(ref)
        for w in ds["windows"]:
            if w["half"] == "calibration":
                ref[w["window_id"]] = dict.fromkeys(ref[w["window_id"]], -7.0)
        r = run(ds, flex, ref)
        self.assertFalse(r["passed"])
        self.assertIsNone(r["policy"])
        self.assertIn("calibration procedure: 40/200 fire flips > 1%", r["failures"])
        self.assertEqual(r["calibration"]["flips"]["runbook"]["flips"], 40)
        self.assertEqual(r["verification"]["flips"]["procedure"]["flips"], 0)
        self.assertGreater(r["calibration"]["drift"]["all"]["max_abs"], 10)
        self.assertAlmostEqual(r["verification"]["drift"]["all"]["max_abs"], 0.001, places=9)


class W4GuardTest(unittest.TestCase):
    """Astra B4, Neon Blocking #2, Opus N2/N3: W4 is refused in every spelling, field and path form."""

    def setUp(self):
        self.ds, self.flex, self.ref = good(2, 1)
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def test_markers(self):
        for name in ("fromW4_dev", "B3W4_holdout", "liveW4-holdout", "w-4_holdout", "w_4", "\uff57\uff14",
                     "\uff37\uff14_holdout", "w\u200b4_dev", "pr3-w4", "W4"):
            self.assertTrue(C.names_w4(name), name)
        for name in ("w40", "w400_dev", "aw4", "rw4x", "w5_holdout", "window-4", "pr3-log", "w14"):
            self.assertFalse(C.names_w4(name), name)

    def test_identity_fields(self):
        for key in ("window_id", "family_id", "session_id", "run_id", "epoch", "source", "split", "origin"):
            for name in ("fromW4_dev", "w-4_holdout", "\uff57\uff14"):
                with self.subTest(key=key, name=name):
                    ds = copy.deepcopy(self.ds)
                    ds["windows"][0][key] = name
                    with self.assertRaisesRegex(C.InputError, "names W4"):
                        C.parse_dataset(ds, T0)
        ds = copy.deepcopy(self.ds)
        ds["windows"][0]["tags"] = ["live", "liveW4-holdout"]
        with self.assertRaisesRegex(C.InputError, "names W4"):
            C.parse_dataset(ds, T0)
        ds = copy.deepcopy(self.ds)
        ds["windows"][0]["window_id"] = "w40"  # not a marker
        C.parse_dataset(ds, T0)

    def test_score_file_metadata(self):
        windows = C.parse_dataset(self.ds, T0)
        for edit in (lambda d: d.update(source="B3W4_holdout"), lambda d: d.update(note="fromW4_dev"),
                     lambda d: d["digests"].update(adapter="/adapters/liveW4-holdout"),
                     lambda d: d["records"][0].update(origin="w-4_holdout")):
            doc = scores_doc(C.FLEX, self.ds, self.flex)
            edit(doc)
            with self.assertRaisesRegex(C.InputError, "names W4"):
                C.parse_scores(doc, C.FLEX, windows, self.ds["dataset"], T0)

    def test_score_entries(self):
        """R2-B2: every field of every score entry is W4-checked, like the record around it."""
        windows = C.parse_dataset(self.ds, T0)
        for key, value in (("origin", "fromW4_dev"), ("source", "fromW4_dev"), ("dataset", "w4_splits.json"),
                           ("split", "W4-dev"), ("tags", ["live", "liveW4-holdout"]), ("note", {"from": "w-4_holdout"}),
                           ("W4_dev", "live")):
            doc = scores_doc(C.FLEX, self.ds, self.flex)
            doc["records"][0]["entries"][2][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(C.InputError, "entry 'library/x0.md' names W4"):
                C.parse_scores(doc, C.FLEX, windows, self.ds["dataset"], T0)
        doc = scores_doc(C.FLEX, self.ds, self.flex)
        doc["records"][0]["entries"][2]["origin"] = "w40"  # not a marker
        C.parse_scores(doc, C.FLEX, windows, self.ds["dataset"], T0)

    def test_deep_metadata_never_recurses(self):
        """Opus N: the W4 scan is iterative, so nesting past the recursion limit is scanned, not a crash."""
        windows = C.parse_dataset(self.ds, T0)
        for depth in (700, 1000, 5000):
            v = "fromW4_dev"
            for i in range(depth):
                v = [v] if i % 2 else {"k": v}
            self.assertTrue(C.names_w4(v), depth)
            doc = scores_doc(C.FLEX, self.ds, self.flex)
            doc["note"] = v
            with self.subTest(depth=depth), self.assertRaisesRegex(C.InputError, "names W4"):
                C.parse_scores(doc, C.FLEX, windows, self.ds["dataset"], T0)
        clean = "w40"
        for _ in range(5000):
            clean = [clean]
        self.assertFalse(C.names_w4(clean))
        path = self.dir / "deep.json"  # near the JSON parser's own depth limit, read from a file
        deep = "[" * 9000 + '"fromW4_dev"' + "]" * 9000
        path.write_text(json.dumps({**scores_doc(C.FLEX, self.ds, self.flex), "note": "DEEP"})
                        .replace('"DEEP"', deep))
        with self.assertRaisesRegex(C.InputError, "names W4"):
            C.parse_scores(C.load_json(path), C.FLEX, windows, self.ds["dataset"], T0)

    def test_a_path_that_cannot_resolve_is_an_input_error(self):
        """Astra: before Python 3.13 ``Path.resolve`` raises RuntimeError on a symlink loop."""
        with without_allow_missing(), \
                mock.patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop from 'loop.json'")):
            with self.assertRaisesRegex(C.InputError, "loop.json: cannot resolve the path .*Symlink loop"):
                C.guard_path("loop.json")
            with self.assertRaisesRegex(C.InputError, "cannot resolve the path"):
                C._refuse_existing(self.dir / "policy.json")

    def test_symlink_loops_are_input_errors_on_every_python(self):
        """Neon: from Python 3.13 ``Path.resolve`` returns a looping path instead of raising."""
        (self.dir / "loop.json").symlink_to("loop.json")
        (self.dir / "loop_dir").symlink_to("loop_dir")
        for fallback in (False, True):
            with without_allow_missing() if fallback else contextlib.nullcontext():
                for name in ("loop.json", "loop_dir/policy.json"):
                    with self.subTest(fallback=fallback, path=name):
                        with self.assertRaisesRegex(C.InputError, "cannot resolve the path"):
                            C._resolve(self.dir / name)
                fresh = self.dir / "fresh.json"
                self.assertEqual(C._resolve(fresh), fresh.resolve())

    def test_paths_are_checked_resolved_before_reading(self):
        w4 = self.dir / "W4_dev"
        w4.mkdir()
        (w4 / "windows.json").write_text(json.dumps(self.ds))
        link = self.dir / "fresh.json"
        link.symlink_to(w4 / "windows.json")
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("read before the W4 guard")):
            with self.assertRaisesRegex(C.InputError, "names W4"):
                C.load_json(link)  # a symlink into a W4 directory
            with contextlib.chdir(w4):
                with self.assertRaisesRegex(C.InputError, "names W4"):
                    C.load_json("windows.json")  # a relative path inside a W4 directory
            with self.assertRaisesRegex(C.InputError, "names W4"):
                C.load_json(self.dir / "\uff57\uff14_holdout.json")
        fine = self.dir / "w40" / "windows.json"
        fine.parent.mkdir()
        fine.write_text(json.dumps(self.ds))
        self.assertEqual(C.load_json(fine)["dataset"], self.ds["dataset"])

    def test_millisecond_timestamps(self):
        ds = copy.deepcopy(self.ds)
        ds["windows"][0]["received_at"] = T0 * 1000
        with self.assertRaisesRegex(C.InputError, "received_at .* expected epoch seconds, not milliseconds"):
            C.parse_dataset(ds, T0)
        with self.assertRaisesRegex(C.InputError, "log_start_ts .* expected epoch seconds, not milliseconds"):
            C.parse_dataset(self.ds, T0 * 1000)
        doc = scores_doc(C.FLEX, self.ds, self.flex)
        doc["log_start_ts"] = T0 * 1000
        with self.assertRaisesRegex(C.InputError, "not milliseconds"):
            C.parse_scores(doc, C.FLEX, C.parse_dataset(self.ds, T0), self.ds["dataset"], T0)


class ScoreProvenanceTest(unittest.TestCase):
    """Astra B5, Neon Note 3: card digests by type, and the scoring run's log_start_ts."""

    def setUp(self):
        self.ds, self.flex, self.ref = good(2, 1)
        self.windows = C.parse_dataset(self.ds, T0)

    def parse(self, doc, role=C.FLEX, ts=T0):
        return C.parse_scores(doc, role, self.windows, self.ds["dataset"], ts)

    def test_card_hash_by_type(self):
        for i, value, pattern in ((2, None, "library 'library/x0.md' card_hash"),
                                  (2, "A" * 64, "library 'library/x0.md' card_hash"),
                                  (5, None, "runbook 'runbook/r0.md' card_hash"),
                                  (0, SHA, "procedure 'agentsmd-a' has a card_hash")):
            doc = scores_doc(C.FLEX, self.ds, self.flex)
            doc["records"][0]["entries"][i]["card_hash"] = value
            with self.assertRaisesRegex(C.InputError, pattern):
                self.parse(doc)
        doc = scores_doc(C.FLEX, self.ds, self.flex)
        del doc["records"][0]["entries"][3]["card_hash"]
        with self.assertRaisesRegex(C.InputError, "card_hash"):
            self.parse(doc)

    def test_log_start_ts_provenance(self):
        doc = scores_doc(C.FLEX, self.ds, self.flex)
        del doc["log_start_ts"]
        with self.assertRaisesRegex(C.InputError, "no log_start_ts provenance"):
            self.parse(doc)
        doc = scores_doc(C.FLEX, self.ds, self.flex)
        doc["log_start_ts"] = T0 - 3600
        with self.assertRaisesRegex(C.InputError, "scored with log_start_ts"):
            self.parse(doc)
        for bad in (None, "1", True, float("nan")):
            doc["log_start_ts"] = bad
            with self.assertRaisesRegex(C.InputError, "log_start_ts"):
                self.parse(doc)
        ref = scores_doc(C.REF, self.ds, self.ref)
        ref["log_start_ts"] = T0 + 1
        with self.assertRaisesRegex(C.InputError, "different log_start_ts"):
            C.check_parity(self.parse(scores_doc(C.FLEX, self.ds, self.flex), ts=None), self.parse(ref, C.REF, None))
        ds, flex, ref = good(40, 60)
        doc = scores_doc(C.REF, ds, ref)
        doc["log_start_ts"] = T0 + 1
        with self.assertRaisesRegex(C.InputError, "scored with log_start_ts"):
            C.calibrate_and_verify(ds, scores_doc(C.FLEX, ds, flex), doc, log_start_ts=T0, policy_id="pilot-1",
                                   gate_profile="pilot")

    def test_missing_recompiles(self):
        doc = scores_doc(C.FLEX, self.ds, self.flex)
        del doc["digests"]["recompiles"]
        with self.assertRaisesRegex(C.InputError, "recompiles is missing"):
            self.parse(doc)


class PolicyIdTest(unittest.TestCase):
    """Astra H5: the pilot marker is an ASCII-delimited token."""

    def test_pilot_token(self):
        for pid in ("flex-pilot-1", "pilot", "PILOT_2027", "flex.pilot", "a-pilot.b"):
            C._check_policy_id(pid, "pilot")
            with self.assertRaisesRegex(C.InputError, "release policy_id must not"):
                C._check_policy_id(pid, "release")
        for pid in ("flex-p\u0131lot-1", "copilot-1", "flex-pilots", "pilotx", "flex-1"):
            with self.assertRaisesRegex(C.InputError, "pilot policy_id must contain the token"):
                C._check_policy_id(pid, "pilot")
            C._check_policy_id(pid, "release")
        for pid in (" flex-pilot-1", "flex-pilot-1 ", "", " "):
            with self.assertRaisesRegex(C.InputError, "whitespace"):
                C._check_policy_id(pid, "pilot")


# ---- the GPU runner ---------------------------------------------------------------------------------------

def words(s):
    return [zlib.crc32(t.encode("utf-8", "surrogatepass")) % 150000 for t in re.findall(r"\w+|[^\w\s]|\s+", s)]


class FakeTorch:
    """``torch.compiler.set_stance`` as a context manager that records when it is active."""

    def __init__(self, with_stance=True):
        self.active = False
        self.stances = []
        outer = self

        class Compiler:
            pass
        self.compiler = Compiler()
        if with_stance:
            @contextlib.contextmanager
            def set_stance(name):
                outer.stances.append(name)
                outer.active = True
                try:
                    yield
                finally:
                    outer.active = False
            self.compiler.set_stance = set_stance


SCORER = qwen.Scorer


def fake_scorer(torch, offset=0.0, need_stance=False, sequences=1, fail_at=None):
    s = SCORER.text_only(words, "Judge the entry.")
    s.calls = 0

    def score(window, docs, pre=None, doc_tokens=None):
        s.calls += 1
        if need_stance and not torch.active:
            raise AssertionError("flex scored outside fail_on_recompile")
        if fail_at is not None and s.calls == fail_at:
            raise RuntimeError("Detected recompile when torch.compiler.set_stance was set to fail_on_recompile")
        assert doc_tokens is not None and pre is not None  # the plan's tokens, as /score passes them
        out = [(zlib.crc32(d.encode()) % 1000) / 100 - 5 + offset for d in docs]
        return out, {"window_tokens": len(pre[0]), "window_cut": False, "sequences": sequences}
    s.score = score
    return s


META = {C.FLEX: {"variant": "q4b-cloud-step64-w8a8c", "model": "qwen3-4b", "adapter": "/adapters/a",
                 "quant": "w8a8", "attention": "flex", "compile": True},
        C.REF: {"variant": "q4b-cloud-step64-bf16", "model": "qwen3-4b", "adapter": "/adapters/a",
                "quant": "none", "attention": "sdpa", "compile": False}}


def live_dataset(n=4):
    windows = []
    for i in range(n):
        entries = [{"id": "agentsmd-a", "doc": "Procedure A: when deploying.", "pinned": True},
                   {"id": f"library/l{i}.md", "doc": "L: when", "card": {"type": "library", "title": f"L{i}",
                    "scope": "library", "applies": "When the thing happens.", "matched": "a span"}},
                   {"id": f"runbook/r{i}.md", "doc": "R: when", "card": {"type": "runbook", "title": f"R{i}",
                    "scope": "runbook/rocky", "applies": "When ops.", "matched": "another span"}}]
        req = {"items": [["user", f"Deploy the service {i}"]], "moment": {"kind": "user_message"},
               "entries": entries, "prefilter_top_k": 0}
        w = win(f"w{i}", f"fam{i}", C.HALVES[i % 2], [proc("a", 2), lib(f"l{i}", 2), rb(f"r{i}", 0)])
        w.update(request=req, input_sha=C.canonical_sha(req))
        windows.append(w)
    return dataset(windows)


def flex_config():
    cfg = json.loads((ROOT / "deploy/cue/service.example.json").read_text())
    cfg["variants"]["q4b-cloud-step64-w8a8c"]["attention"] = "flex"
    for v in cfg["variants"].values():
        v["instruction"] = "Judge the entry."
    return cfg


class ScorePairTest(unittest.TestCase):
    def test_flex_runs_under_fail_on_recompile_and_pins_digests(self):
        torch = FakeTorch()
        flex, ref = fake_scorer(torch, 0.001, need_stance=True), fake_scorer(torch)
        ds = live_dataset()
        out = C.score_pair(flex, ref, ds, log_start_ts=T0, flex_meta=META[C.FLEX], ref_meta=META[C.REF],
                           torch_module=torch)
        self.assertEqual(torch.stances, ["fail_on_recompile"])
        self.assertEqual((flex.calls, ref.calls), (4, 4))
        d = out[C.FLEX]["digests"]
        self.assertEqual((d["recompiles"], d["stance"], d["sequences_max"], d["backend"], d["attention"]),
                         (0, "fail_on_recompile", 1, "flex", "flex"))
        self.assertEqual(d["instruction_sha"], C.instruction_sha("Judge the entry."))
        self.assertEqual(out[C.REF]["digests"]["recompiles"], 0)  # not compiled: nothing can recompile
        self.assertIsNone(out[C.REF]["digests"]["stance"])
        rec = out[C.FLEX]["records"][0]
        self.assertEqual([e["id"] for e in rec["entries"]], ["agentsmd-a", "library/l0.md", "runbook/r0.md"])
        self.assertIsNone(rec["entries"][0]["card_hash"])
        self.assertRegex(rec["entries"][1]["card_hash"], "^[0-9a-f]{64}$")
        self.assertAlmostEqual(rec["entries"][1]["score"] - out[C.REF]["records"][0]["entries"][1]["score"], 0.001)
        windows = C.parse_dataset(ds, T0)
        f = C.parse_scores(out[C.FLEX], C.FLEX, windows, ds["dataset"])
        r = C.parse_scores(out[C.REF], C.REF, windows, ds["dataset"])
        C.check_parity(f, r)
        report = C.calibrate_and_verify(ds, out[C.FLEX], out[C.REF], log_start_ts=T0,
                                        policy_id="pilot-1", gate_profile="pilot")
        self.assertFalse(report["passed"])  # four windows are far from 180
        self.assertIn("windows: 4 < 180", report["failures"])

    def test_without_set_stance_nothing_is_scored(self):
        torch = FakeTorch(with_stance=False)
        flex, ref = fake_scorer(torch), fake_scorer(torch)
        with self.assertRaisesRegex(C.CalibrationError, "set_stance is unavailable"):
            C.score_pair(flex, ref, live_dataset(), log_start_ts=T0, flex_meta=META[C.FLEX], ref_meta=META[C.REF],
                         torch_module=torch)
        self.assertEqual((flex.calls, ref.calls), (0, 0))

    def test_a_recompile_aborts(self):
        torch = FakeTorch()
        with self.assertRaisesRegex(C.CalibrationError, "Detected recompile"):
            C.score_pair(fake_scorer(torch, need_stance=True, fail_at=2), fake_scorer(torch), live_dataset(),
                         log_start_ts=T0, flex_meta=META[C.FLEX], ref_meta=META[C.REF], torch_module=torch)
        self.assertFalse(torch.active)

    def test_a_second_sequence_aborts(self):
        torch = FakeTorch()
        with self.assertRaisesRegex(C.CalibrationError, "2 sequences, not 1"):
            C.score_pair(fake_scorer(torch), fake_scorer(torch, sequences=2), live_dataset(), log_start_ts=T0,
                         flex_meta=META[C.FLEX], ref_meta=META[C.REF], torch_module=torch)

    def test_unadmitted_entries_are_missing_decisions(self):
        torch = FakeTorch()
        from contextmd.cue import routing
        plan = routing.plan

        def short(entries, text, scorer):
            p = plan(entries, text, scorer)
            p.selected = p.selected[:-1]
            return p
        with mock.patch.object(routing, "plan", short):
            with self.assertRaisesRegex(C.CalibrationError, "not admitted"):
                C.score_pair(fake_scorer(torch), fake_scorer(torch), live_dataset(), log_start_ts=T0,
                             flex_meta=META[C.FLEX], ref_meta=META[C.REF], torch_module=torch)

    def test_guards_run_before_any_scoring(self):
        torch = FakeTorch()
        flex, ref = fake_scorer(torch), fake_scorer(torch)
        for ds, pattern in ((dict(live_dataset(), split="w4_holdout"), "names W4"),
                            (live_dataset(), "precedes log_start_ts")):
            with self.assertRaisesRegex(C.InputError, pattern):
                C.score_pair(flex, ref, ds, log_start_ts=T0 + 100 if pattern.startswith("precedes") else T0,
                             flex_meta=META[C.FLEX], ref_meta=META[C.REF], torch_module=torch)
        self.assertEqual((flex.calls, ref.calls), (0, 0))

    def test_meta_and_instruction_parity(self):
        torch = FakeTorch()
        args = dict(log_start_ts=T0, torch_module=torch)
        for flex_meta, ref_meta, pattern in (
                ({**META[C.FLEX], "attention": "sdpa"}, META[C.REF], "needs backend"),
                ({**META[C.FLEX], "quant": "none"}, META[C.REF], "needs backend"),
                (META[C.FLEX], {**META[C.REF], "quant": "w8a8"}, "needs backend"),
                (META[C.FLEX], {**META[C.REF], "adapter": "/other"}, "differ in adapter"),
                ({**META[C.FLEX], "extra": 1}, META[C.REF], "exactly")):
            with self.assertRaisesRegex(C.CalibrationError, pattern):
                C.score_pair(fake_scorer(torch), fake_scorer(torch), live_dataset(), flex_meta=flex_meta,
                             ref_meta=ref_meta, **args)
        other = fake_scorer(torch)
        other.instruction = "Another instruction."
        with self.assertRaisesRegex(C.CalibrationError, "same text instruction"):
            C.score_pair(fake_scorer(torch), other, live_dataset(), flex_meta=META[C.FLEX], ref_meta=META[C.REF],
                         **args)

    def test_from_config_loads_warms_and_scores(self):
        torch = FakeTorch()
        made = []

        def scorer(model, instruction, adapter, quant, compile, attention="sdpa"):
            made.append((model, adapter, quant, compile, attention))
            return fake_scorer(torch, need_stance=attention == "flex")
        cfg = flex_config()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "service.json"
            path.write_text(json.dumps(cfg))
            with mock.patch.object(qwen, "Scorer", scorer), mock.patch.object(service, "_warmup") as warm, \
                    mock.patch.object(qwen, "torch", torch), mock.patch.dict(os.environ, {}, clear=False):
                out = C.score_pair_from_config(path, "q4b-cloud-step64-w8a8c", "q4b-cloud-step64-bf16",
                                               live_dataset(), T0)
        self.assertEqual(warm.call_count, 2)
        self.assertEqual([m[4] for m in made], ["flex", "sdpa"])
        self.assertEqual(out[C.FLEX]["digests"]["variant"], "q4b-cloud-step64-w8a8c")
        self.assertEqual(out[C.REF]["digests"]["quant"], "none")
        with self.assertRaisesRegex(C.InputError, "names W4"):
            C.score_pair_from_config(path, "a", "b", dict(live_dataset(), source="W4-dev"), T0)


def userless(ds):
    """The dataset with window 0's request holding no user message (``window.NoMessage``)."""
    ds = copy.deepcopy(ds)
    w = ds["windows"][0]
    w["request"]["items"] = [["asst", "Done."]]
    w["input_sha"] = C.canonical_sha(w["request"])
    return ds


class RunnerHardeningTest(unittest.TestCase):
    """Astra H2/H3, Neon Notes 2/4: the GPU runner fails closed before warm-up, and loads one model at a time."""

    def scorers(self, torch, **flex_kw):
        return fake_scorer(torch, **flex_kw), fake_scorer(torch)

    def pair(self, flex, ref, ds=None, torch=None):
        return C.score_pair(flex, ref, ds or live_dataset(), log_start_ts=T0, flex_meta=META[C.FLEX],
                            ref_meta=META[C.REF], torch_module=torch)

    def test_scorer_output_must_cover_every_entry(self):
        torch = FakeTorch()
        flex, ref = self.scorers(torch)
        score = flex.score
        flex.score = lambda *a, **k: (lambda out: (out[0][:-1], out[1]))(score(*a, **k))
        with self.assertRaisesRegex(C.CalibrationError, "2 scores for 3 entries"):
            self.pair(flex, ref, torch=torch)

    def test_sequences_must_be_the_integer_one(self):
        for bad in (True, 1.0, 1.0 + 1e-9, "1", None, 2):
            torch = FakeTorch()
            with self.subTest(sequences=bad), self.assertRaisesRegex(C.CalibrationError, "sequences, not 1"):
                self.pair(*self.scorers(torch, sequences=bad), torch=torch)

    def test_a_failing_stance_is_a_calibration_error(self):
        torch = FakeTorch()

        def broken(name):
            raise RuntimeError(f"stance {name} not supported")
        torch.compiler.set_stance = broken
        with self.assertRaisesRegex(C.CalibrationError, "scoring failed .*stance fail_on_recompile not supported"):
            self.pair(*self.scorers(torch), torch=torch)

    def test_a_userless_window_is_refused_before_scoring(self):
        torch = FakeTorch()
        flex, ref = self.scorers(torch)
        with self.assertRaisesRegex(C.CalibrationError, "NoMessage: no user message"):
            self.pair(flex, ref, ds=userless(live_dataset()), torch=torch)
        self.assertEqual((flex.calls, ref.calls), (0, 0))

    def test_an_overflowing_request_number_names_its_window(self):
        ds = live_dataset()
        w = ds["windows"][2]
        w["request"]["deadline_ms"] = 10 ** 400  # float() of it overflows in service.parse_request
        w["input_sha"] = C.canonical_sha(w["request"])
        torch = FakeTorch()
        flex, ref = self.scorers(torch)
        with self.assertRaisesRegex(C.InputError, "window 'w2': number out of range in the request"):
            self.pair(flex, ref, ds=ds, torch=torch)
        self.assertEqual((flex.calls, ref.calls), (0, 0))

    def config(self, d, cfg=None):
        path = Path(d) / "service.json"
        path.write_text(cfg if isinstance(cfg, str) else json.dumps(cfg or flex_config()))
        return path

    def from_config(self, path, torch, events, ds=None, torch_module=None):
        def scorer(model, instruction, adapter, quant, compile, attention="sdpa"):
            role = "flex" if attention == "flex" else "ref"
            events.append(f"load {role}")
            s = fake_scorer(torch, need_stance=role == "flex")
            score = s.score

            def scored(*a, **k):
                events.append(f"score {role}")
                return score(*a, **k)
            s.score = scored
            return s

        def warm(scorer, variant):
            events.append(f"warm {variant.attention}")
        real = gc.collect
        with mock.patch.object(qwen, "Scorer", scorer), mock.patch.object(service, "_warmup", warm), \
                mock.patch("gc.collect", lambda *a: (events.append("gc"), real(*a))[1]):
            return C.score_pair_from_config(path, "q4b-cloud-step64-w8a8c", "q4b-cloud-step64-bf16",
                                            ds or live_dataset(), T0,
                                            torch_module=torch if torch_module is None else torch_module)

    def test_missing_set_stance_is_refused_before_any_model_loads(self):
        events = []
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(C.CalibrationError, "set_stance is unavailable"):
                self.from_config(self.config(d), FakeTorch(with_stance=False), events)
        self.assertEqual(events, [])

    def test_one_model_at_a_time(self):
        torch = FakeTorch()
        cleared = []

        class Cuda:
            @staticmethod
            def is_available():
                return True

            @staticmethod
            def empty_cache():
                cleared.append(alive())
                events.append("empty_cache")
        torch.cuda = Cuda
        events, refs = [], []
        alive = lambda: [r() is not None for r in refs]  # noqa: E731
        real_score_file = C._score_file

        def tracked(scorer, *a, **k):
            refs.append(weakref.ref(scorer))
            return real_score_file(scorer, *a, **k)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(C, "_score_file", tracked):
            out = self.from_config(self.config(d), torch, events)
        n = len(live_dataset()["windows"])
        self.assertEqual(events, ["load flex", "warm flex", *["score flex"] * n, "gc", "empty_cache",
                                  "load ref", "warm sdpa", *["score ref"] * n, "gc", "empty_cache"])
        self.assertEqual(cleared, [[False], [False, False]])  # each scorer is gone before the cache is emptied
        self.assertEqual(out[C.FLEX]["digests"]["stance"], "fail_on_recompile")
        self.assertEqual(out[C.REF]["digests"]["recompiles"], 0)

    def test_inductor_cache_is_configured_before_torch_imports(self):
        """Neon Note 2: Inductor reads its cache settings at import, so they are set before ``qwen.torch`` loads."""
        keys = ("TORCHINDUCTOR_CACHE_DIR", "TORCHINDUCTOR_FX_GRAPH_CACHE")
        torch, seen = FakeTorch(), []

        def lazy(name):  # stands in for the import of torch through contextmd.cue.qwen
            if name != "torch":
                raise AttributeError(name)
            seen.append({k: os.environ.get(k) for k in keys})
            return torch
        real = qwen.__dict__.pop("torch")
        qwen.__getattr__ = lazy
        self.addCleanup(setattr, qwen, "torch", real)
        self.addCleanup(delattr, qwen, "__getattr__")
        cfg = flex_config()
        self.assertEqual({k: cfg[k] for k in keys}, {"TORCHINDUCTOR_CACHE_DIR": "~/.cache/contextmd-cue/inductor",
                                                     "TORCHINDUCTOR_FX_GRAPH_CACHE": "1"})
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ):
            for k in keys:
                os.environ.pop(k, None)
            self.from_config(self.config(d, cfg), torch, [], torch_module=C._DEFAULT)
        self.assertEqual(seen, [{"TORCHINDUCTOR_CACHE_DIR": os.path.expanduser("~/.cache/contextmd-cue/inductor"),
                                 "TORCHINDUCTOR_FX_GRAPH_CACHE": "1"}])

    def test_unusable_configs_are_input_errors(self):
        cfg = flex_config()
        bad_variant = copy.deepcopy(cfg)
        bad_variant["variants"]["q4b-cloud-step64-bf16"]["attention"] = "cuda"
        huge = copy.deepcopy(cfg)
        huge["variants"]["q4b-cloud-step64-bf16"]["threshold"] = 10 ** 400
        for name, text in (("malformed", "{not json"), ("bad variant", json.dumps(bad_variant)),
                           ("variants list", json.dumps({**cfg, "variants": []})),
                           ("huge threshold", json.dumps(huge))):
            events = []
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                with self.assertRaisesRegex(C.InputError, "unusable service config"):
                    self.from_config(self.config(d, text), FakeTorch(), events)
                self.assertEqual(events, [])
        events = []
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(C.CalibrationError, "no user message"):
                self.from_config(self.config(d), FakeTorch(), events, ds=userless(live_dataset()))
        self.assertEqual(events, [])
        other = flex_config()
        other["variants"]["q4b-cloud-step64-bf16"]["instruction"] = "Another instruction."
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(C.CalibrationError, "same text instruction"):
                self.from_config(self.config(d, other), FakeTorch(), events)
        self.assertEqual(events, [])


# ---- CLI --------------------------------------------------------------------------------------------------

class CliTest(unittest.TestCase):
    BIN = ROOT / "bin" / "contextmd-calibrate"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        ds, flex, ref = good(40, 60)
        self.paths = {}
        for name, obj in (("dataset", ds), ("flex", scores_doc(C.FLEX, ds, flex)), ("ref", scores_doc(C.REF, ds, ref))):
            self.paths[name] = self.dir / f"{name}.json"
            self.paths[name].write_text(json.dumps(obj))
        self.ds, self.flexs, self.refs = ds, flex, ref

    def cli(self, *extra, policy_id="flex-w8a8-pilot-1", profile="pilot"):
        args = [sys.executable, str(self.BIN), "calibrate", "--dataset", str(self.paths["dataset"]),
                "--flex", str(self.paths["flex"]), "--ref", str(self.paths["ref"]), "--log-start-ts", str(T0),
                "--policy-id", policy_id, "--gate-profile", profile, *extra]
        return subprocess.run(args, capture_output=True, text=True, timeout=300, cwd=tempfile.gettempdir())

    def test_launcher(self):
        mode = stat.S_IMODE(os.stat(self.BIN).st_mode)
        self.assertEqual(mode, 0o755)
        text = self.BIN.read_text()
        for line in ("sys.path.insert(0, str(Path(__file__).resolve().parents[1]))",
                     "from contextmd.cue.calibrate import main"):
            self.assertIn(line, text)
            self.assertIn(line.replace("calibrate", "asks"), (ROOT / "bin/contextmd-asks").read_text())

    def test_pass_writes_only_the_policy_block(self):
        out, report = self.dir / "policy.json", self.dir / "report.json"
        done = self.cli("--out-policy", str(out), "--report", str(report), "--workers", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        policy = json.loads(out.read_text())
        self.assertEqual(list(policy), list(C.POLICY_KEYS))
        service.validate_policy(policy)
        self.assertEqual(json.loads(report.read_text())["policy"], policy)
        self.assertEqual(json.loads(done.stdout)["gate_profile"], "pilot")
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
        done = self.cli("--out-policy", str(out))
        self.assertEqual(done.returncode, 2)
        self.assertIn("already exists", done.stderr)

    def test_gate_failure_exits_1_without_a_policy(self):
        out, report = self.dir / "policy.json", self.dir / "report.json"
        done = self.cli("--out-policy", str(out), "--report", str(report), policy_id="flex-1", profile="release")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertFalse(out.exists())
        self.assertIsNone(json.loads(report.read_text())["policy"])
        self.assertIn("gates failed", done.stderr)

    def test_unusable_input_exits_2(self):
        out = self.dir / "policy.json"
        self.paths["dataset"].write_text(json.dumps(dict(self.ds, tags=["W4_holdout"])))
        done = self.cli("--out-policy", str(out))
        self.assertEqual(done.returncode, 2)
        self.assertIn("names W4", done.stderr)
        self.assertFalse(out.exists())
        self.paths["dataset"].write_text(json.dumps(self.ds).replace('"half"', '"half", "half"', 0)
                                         .replace('{"schema"', '{"schema": 1, "schema"', 1))
        done = self.cli("--out-policy", str(out))
        self.assertEqual(done.returncode, 2)
        self.assertIn("duplicate JSON key", done.stderr)
        self.paths["dataset"].write_text(json.dumps(self.ds))
        done = self.cli("--out-policy", str(out), policy_id="no-tag")
        self.assertEqual(done.returncode, 2)
        self.assertFalse(out.exists())

    def assert_clean_exit_2(self, done, *never_written, message=None):
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        if message:
            self.assertIn(message, done.stderr)
        for p in never_written:
            self.assertFalse(Path(p).exists(), p)

    def test_unusable_numbers_and_digests_exit_2(self):
        out = self.dir / "policy.json"
        raw = json.dumps(self.ds)
        for name, text, message in (
                ("400-digit int", raw.replace(f'"received_at": {T0 + 10}', '"received_at": ' + "9" * 400, 1),
                 "received_at must be finite positive epoch seconds"),
                ("1e999", raw.replace(f'"received_at": {T0 + 10}', '"received_at": 1e999', 1), "not finite"),
                ("5000-digit int", raw.replace(f'"received_at": {T0 + 10}', '"received_at": ' + "9" * 5000, 1),
                 "dataset.json")):
            with self.subTest(name):
                self.assertNotEqual(text, raw)
                self.paths["dataset"].write_text(text)
                self.assert_clean_exit_2(self.cli("--out-policy", str(out)), out, message=message)
        self.paths["dataset"].write_text(raw)
        doc = scores_doc(C.FLEX, self.ds, self.flexs)
        del doc["digests"]["recompiles"]
        self.paths["flex"].write_text(json.dumps(doc))
        self.assert_clean_exit_2(self.cli("--out-policy", str(out)), out, message="recompiles is missing")

    def test_colliding_outputs_exit_2_before_any_work(self):
        same = self.dir / "out.json"
        done = self.cli("--out-policy", str(same), "--report", str(self.dir / "." / "out.json"))
        self.assert_clean_exit_2(done, same, message="output paths collide")
        self.assertEqual(done.stdout, "")  # refused before calibrating: no report was printed

    def test_outputs_differing_only_in_case_collide(self):
        """R2-H2: on a case-insensitive filesystem OUT.json and out.json are one file; refused before any work."""
        report, policy = self.dir / "OUT.json", self.dir / "out.json"
        done = self.cli("--report", str(report), "--out-policy", str(policy))
        self.assert_clean_exit_2(done, report, policy, message="output paths collide")
        self.assertEqual(done.stdout, "")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["dataset.json", "flex.json", "ref.json"])
        done = self.cli("--report", str(self.dir / "Sub" / "r.json"), "--out-policy", str(self.dir / "sub" / "R.json"))
        self.assert_clean_exit_2(done, message="output paths collide")

    def test_non_list_request_entries_exit_2(self):
        """R2-H1: a window request whose entries are not a list is unusable input, not a traceback."""
        out = self.dir / "policy.json"
        for bad in (None, 42, {}, "entries"):
            ds = copy.deepcopy(self.ds)
            w = ds["windows"][0]
            w["request"] = {"items": [["user", "Deploy."]], "entries": bad}
            w["input_sha"] = C.canonical_sha(w["request"])
            self.paths["dataset"].write_text(json.dumps(ds))
            with self.subTest(entries=bad):
                self.assert_clean_exit_2(self.cli("--out-policy", str(out)), out,
                                         message=f"window {w['window_id']!r}: request entries must be a list")

    def test_symlink_loops_exit_2(self):
        """Astra and Neon: ``ln -s loop.json loop.json`` as an input or an output, or a looping parent directory, is
        unusable input on every Python, not a traceback, and the link is left as it was."""
        loop = self.dir / "loop.json"
        loop.symlink_to("loop.json")
        (self.dir / "loop_dir").symlink_to("loop_dir")
        out = self.dir / "policy.json"
        self.paths["dataset"] = loop
        self.assert_clean_exit_2(self.cli("--out-policy", str(out)), out, message="loop.json")
        self.paths["dataset"] = self.dir / "dataset.json"
        self.assert_clean_exit_2(self.cli("--out-policy", str(loop)), message="loop.json")
        self.assertEqual(os.readlink(loop), "loop.json")
        self.assert_clean_exit_2(self.cli("--out-policy", str(self.dir / "loop_dir" / "policy.json")),
                                 message="loop_dir")
        self.assertEqual(os.readlink(self.dir / "loop_dir"), "loop_dir")

    def test_dangling_output_symlinks_exit_2(self):
        """Neon: ``ln -s missing.json out.json`` is an existing output, refused, never replaced or followed."""
        link, out = self.dir / "out.json", self.dir / "policy.json"
        link.symlink_to("missing.json")
        for flags in (("--out-policy", str(link)), ("--out-policy", str(out), "--report", str(link))):
            with self.subTest(flags=flags):
                self.assert_clean_exit_2(self.cli(*flags), out, self.dir / "missing.json", message="already exists")
                self.assertEqual(os.readlink(link), "missing.json")

    def test_w4_inside_a_score_entry_exits_2_without_a_policy(self):
        """R2-B2, Astra's reproduction: the pilot passes untouched, so only the entry guard keeps the policy out."""
        doc = scores_doc(C.FLEX, self.ds, self.flexs)
        doc["records"][0]["entries"][2]["origin"] = "fromW4_dev"
        doc["records"][0]["entries"][2]["source"] = "fromW4_dev"
        self.paths["flex"].write_text(json.dumps(doc))
        out, report = self.dir / "policy.json", self.dir / "report.json"
        with self.assertRaisesRegex(C.InputError, "names W4"):
            C.parse_scores(doc, C.FLEX, C.parse_dataset(self.ds, T0), self.ds["dataset"], T0)
        self.assert_clean_exit_2(self.cli("--out-policy", str(out), "--report", str(report)), out, report,
                                 message="names W4")
        self.paths["flex"].write_text(json.dumps(scores_doc(C.FLEX, self.ds, self.flexs)))
        done = self.cli("--out-policy", str(out))
        self.assertEqual(done.returncode, 0, done.stderr)  # the same files without the marker pass
        self.assertTrue(out.exists())

    def score_cli(self, config_text, dataset):
        cfg, ds = self.dir / "service.json", self.dir / "live.json"
        cfg.write_text(config_text)
        ds.write_text(json.dumps(dataset))
        flex, ref = self.dir / "flex-out.json", self.dir / "ref-out.json"
        args = [sys.executable, str(self.BIN), "score", "--config", str(cfg), "--flex-variant",
                "q4b-cloud-step64-w8a8c", "--ref-variant", "q4b-cloud-step64-bf16", "--dataset", str(ds),
                "--log-start-ts", str(T0), "--out-flex", str(flex), "--out-ref", str(ref)]
        done = subprocess.run(args, capture_output=True, text=True, timeout=300, cwd=tempfile.gettempdir())
        for p in (cfg, ds):
            p.unlink()
        return done, flex, ref

    def test_score_refuses_unusable_input_with_exit_2(self):
        cfg = flex_config()
        bad = copy.deepcopy(cfg)
        bad["variants"]["q4b-cloud-step64-w8a8c"]["compile"] = False  # flex attention requires compile
        for name, text, ds, message in (
                ("malformed config", "{not json", live_dataset(), "unusable service config"),
                ("invalid service.json", json.dumps(bad), live_dataset(), "unusable service config"),
                ("userless window", json.dumps(cfg), userless(live_dataset()), "no user message")):
            with self.subTest(name):
                done, flex, ref = self.score_cli(text, ds)
                self.assert_clean_exit_2(done, flex, ref, message=message)
        args = [sys.executable, str(self.BIN), "score", "--config", "c.json", "--flex-variant", "a", "--ref-variant",
                "b", "--dataset", "d.json", "--log-start-ts", str(T0), "--out-flex", "o.json", "--out-ref", "./o.json"]
        done = subprocess.run(args, capture_output=True, text=True, timeout=300, cwd=self.dir)
        self.assert_clean_exit_2(done, self.dir / "o.json", message="output paths collide")

if __name__ == "__main__":
    unittest.main()
