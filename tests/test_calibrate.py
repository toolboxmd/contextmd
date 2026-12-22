"""Stage-2 calibration and flex-vs-bf16 verification (#108): guards, replay, grid search, gates, runner and CLI."""

import contextlib
import copy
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
    return {"schema": C.SCHEMA_SCORES, "role": role, "dataset": ds["dataset"], "digests": d, "records": records}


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
        ws = [win(f"w{i}", "f", "calibration", [proc("a", 0)], session="s", run=r, epoch=e, seq=i,
                  hook_bytes_used=1500) for i, (r, e) in enumerate([("r1", 0), ("r1", 0), ("r1", 1), ("r1", 1),
                                                                      ("r1", 1), ("r1", 1)])]
        self.refused(dataset(ws), "exceed 8000")
        ws = [win(f"w{i}", "f", "calibration", [proc("a", 0)], session="s", run=f"r{i}", epoch=e, seq=i)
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
            {"id": "extra", "type": "library", "score": 0.0})), "missing decision")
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
        ws.append(win(f"w{i}", "f", "calibration", cs, session="s", seq=i, **{"run": "r", **extra}))
    ds = dataset(ws)
    fams = families(ds, {f"w{i}": scores[i] for i in range(len(cands))})
    events = []
    c, nb, delivered = C.replay(fams[0], t, events)
    got = [(wid, cand.id, g) for wid, cand, _, _, g, _ in events if g]
    violations = C.audit(C.parse_dataset(ds, T0), {f"w{i}": scores[i] for i in range(len(cands))}, t, events)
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
        self.assertEqual(got, [("w0", "agentsmd-a", "text"), ("w0", "library/l.md", "downgrade")])
        self.assertEqual(nb, 1000 + len("Read /lib/l.md in full."))
        self.assertEqual((m["library_pointer"]["tp"], m["library_inline"]["tp"], m["library_inline"]["fn"]),
                         (1, 0, 1))
        m, nb, got, v = one([[lib("l", 3, inline="i" * 1200)]], [s], T)
        self.assertEqual(got, [("w0", "library/l.md", "inline")])
        self.assertEqual((m["library_pointer"]["tp"], m["library_inline"]["tp"]), (1, 1))
        m, nb, got, v = one([[proc("a", 2, "p" * 1990), lib("l", 3, inline="i" * 1200)]], [s], T)
        self.assertEqual(got, [("w0", "agentsmd-a", "text")])  # even the pointer does not fit: omitted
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
        self.assertEqual([g[0] for g in got], ["w0"])  # once per epoch; a partial read never suppresses
        _, _, got, _ = one(hooks, s, T, reads=[[{"key": "/target.md", "full": False}], [], []])
        self.assertEqual([g[0] for g in got], ["w0"])
        m, _, got, _ = one(hooks, s, T, reads=[[{"key": "/target.md", "full": True}], [], []])
        self.assertEqual((got, m["library_pointer"]["fn"]), ([], 0))  # fully read: not eligible at all
        _, _, got, _ = one(hooks, s, T, epoch=[0, 0, 1])
        self.assertEqual([g[0] for g in got], ["w0", "w2"])  # a new epoch serves again
        _, _, got, _ = one(hooks, s, T, epoch=[0, 1, 1], reads=[[{"key": "/target.md", "full": True}], [], []])
        self.assertEqual([g[0] for g in got], ["w1"])  # reads reset with the epoch
        _, _, got, _ = one(hooks, s, T, blocked_keys=[["/target.md"], [], []])
        self.assertEqual([g[0] for g in got], ["w1"])
        _, _, got, _ = one(hooks, s, T, run=["r0", "r1", "r2"])
        self.assertEqual([g[0] for g in got], ["w0"])

    def test_budget_miss_leaves_the_entry_eligible_later(self):
        hooks = [[proc("a", 2, "a" * 1990), lib("l", 2)], [lib("l", 2)]]
        m, _, got, _ = one(hooks, [{"agentsmd-a": 1, "library/l.md": 1}, {"library/l.md": 1}], T,
                           run=["r0", "r1"])
        self.assertEqual([g[:2] for g in got], [("w0", "agentsmd-a"), ("w1", "library/l.md")])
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
    """Families that exercise every search path: budget-free, split, joint, control formula and fallback."""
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
            windows.append(win(wid, f"fam{f}", "calibration", cands, session=f"s{f}", run=run,
                               epoch=0 if h < 4 else 1, seq=h, reads=reads,
                               blocked_keys=["/rb/0.md"] if rng.random() < 0.2 else [],
                               hook_bytes_used=rng.choice((0, 0, 300))))
            scores[wid] = s
    return families(dataset(windows), scores)


SMALL_GRIDS = ((-1.0, -0.5, 0.0, 0.5, 1.0), (-6.0, -3.0, 0.0, 3.0, 6.0), (-2.0, 0.0, 2.0, 4.0))


class GridSearchTest(unittest.TestCase):
    def test_fast_equals_brute_force_on_small_grids(self):
        paths = {"free": 0, "split": 0, "joint": 0, "ctl_formula": 0, "ctl_fallback": 0}
        for seed in range(12):
            for grid in SMALL_GRIDS:
                fams = random_families(seed, grid=grid)
                for f in fams:
                    if f.control:
                        paths["ctl_formula" if C.single_fit(f) else "ctl_fallback"] += 1
                    for p in C.components(f):
                        paths["free" if C.budget_free(p) else "split" if C.run_cap_slack(p) else "joint"] += 1
                with self.subTest(seed=seed, grid=grid):
                    self.assertEqual(list(C.tabulate(fams, grid)), list(C.tabulate_brute(fams, grid)))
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


def counts(*per_boundary, nbytes=0, ctl=0):
    out = []
    for tp, fp, fn in per_boundary:
        out += [tp, fp, fn]
    return out + [nbytes, ctl]


PERFECT = counts((10, 0, 0), (10, 0, 0), (10, 0, 0), (10, 0, 0))


class ChooseTest(unittest.TestCase):
    def test_tie_breakers_in_order(self):
        table = [((0, 0, 1, 0), counts((5, 5, 0), (10, 0, 0), (10, 0, 0), (10, 0, 0))),
                 ((0, 0, 2, 0), PERFECT[:12] + [500, 1]),
                 ((0, 0, 3, 0), PERFECT[:12] + [400, 0]),
                 ((1, 0, 3, 0), PERFECT[:12] + [300, 0]),
                 ((2, 0, 3, 0), PERFECT[:12] + [300, 0]),
                 ((1, 1, 3, 0), PERFECT[:12] + [300, 0])]
        idx, _, feasible = C.choose(iter(table), 100, "pilot")
        self.assertEqual((idx, feasible), ((2, 0, 3, 0), 6))
        self.assertEqual(C.choose(iter(table[:3]), 100, "pilot")[0], (0, 0, 3, 0))  # fewer bytes
        self.assertEqual(C.choose(iter(table[:2]), 100, "pilot")[0], (0, 0, 2, 0))  # higher mean F1
        self.assertEqual(C.choose(iter([table[1], table[2]][::-1]), 100, "pilot")[0], (0, 0, 3, 0))

    def test_fewer_control_failures_beat_fewer_bytes(self):
        table = [((0, 0, 1, 0), PERFECT[:12] + [10, 1]), ((0, 0, 2, 0), PERFECT[:12] + [900, 0])]
        self.assertEqual(C.choose(iter(table), 100, "pilot")[0], (0, 0, 2, 0))

    def test_control_feasibility(self):
        table = [((0, 0, 1, 0), PERFECT[:12] + [0, 2])]
        self.assertEqual(C.choose(iter(table), 100, "pilot")[0], None)  # CP95 of 2/100 > 5%
        table = [((0, 0, 1, 0), PERFECT[:12] + [0, 1])]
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
        self.assertIn("verification library_inline: 40/240 fire flips > 1%", r["failures"])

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

    def test_without_set_stance_recompiles_are_unproven(self):
        torch = FakeTorch(with_stance=False)
        ds = live_dataset()
        out = C.score_pair(fake_scorer(torch), fake_scorer(torch), ds, log_start_ts=T0, flex_meta=META[C.FLEX],
                           ref_meta=META[C.REF], torch_module=torch)
        self.assertIsNone(out[C.FLEX]["digests"]["recompiles"])
        report = C.calibrate_and_verify(ds, out[C.FLEX], out[C.REF], log_start_ts=T0, policy_id="pilot-1",
                                        gate_profile="pilot")
        self.assertIn(f"{C.FLEX}: recompiles None, must be proven 0", report["failures"])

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
        cfg = json.loads((ROOT / "deploy/cue/service.example.json").read_text())
        cfg["variants"]["q4b-cloud-step64-w8a8c"]["attention"] = "flex"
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


if __name__ == "__main__":
    unittest.main()
