"""Cue's opt-in qwen3-0.6b, two-stage knowledge cascade and per-query knowledge card cap (#111)."""

import contextlib
import copy
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import calibrate as C, qwen, routing, service  # noqa: E402
from tests import test_calibrate as TC  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = "95d8ddf218139cefcb5df9ab3eb01f716d16e390"  # v1.8.0
CASCADE_KEYS = ["cascade_gate_open", "cascade_gate_max", "cascade_gate_ms", "cascade_promoted",
                "cascade_capped_out"]


def words(s):
    """A deterministic stand-in tokenizer: one token per word, punctuation mark or whitespace run."""
    return [zlib.crc32(t.encode("utf-8", "surrogatepass")) % 150000 for t in re.findall(r"\w+|[^\w\s]|\s+", s)]


class CountingEnc:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on = 0, fail_on

    def __call__(self, s):
        self.calls += 1
        if self.fail_on is not None and self.fail_on in s:
            raise RuntimeError("tokenizer failed")
        return words(s)


class _Scores(list):
    def tolist(self):
        return list(self)


def key(doc):
    """``K3`` for a rendered card titled K3, ``P0`` for the pinned doc ``P0: ...``."""
    m = re.search(r"TITLE: ([^\n]*)", doc)
    return m.group(1) if m else doc.split(":")[0]


class Scripted(qwen.Scorer):
    """The real tokenizer path (lock, cache, prefix, doc, count) with a fake forward that reads a score table."""

    def __init__(self, table, instruction="Judge the entry.", fail_on=None):
        self.enc_count = CountingEnc(fail_on)
        self._init_text(self.enc_count, instruction, qwen.MAX_DOC_CACHE)
        self.table = dict(table)
        self.calls = []  # (docs, pre, doc_tokens) of every score call
        self.forwards = []  # docs of every fake forward pass
        self.fail = None

    def fake_packed(self, pre, docs, sufs=None):
        self.forwards.append(list(docs))
        return _Scores([self.table[key(d)] for d in docs])

    def score(self, window, docs, pre=None, doc_tokens=None):
        self.calls.append((list(docs), pre, doc_tokens))
        if self.fail is not None:
            raise self.fail
        with mock.patch.object(qwen, "torch") as t:
            t.inference_mode.return_value.__enter__.return_value = None
            self.packed = self.fake_packed
            return qwen.Scorer.score(self, window, docs, pre=pre, doc_tokens=doc_tokens)


def card(title):
    return {"type": "library", "title": title, "scope": "library", "applies": f"Use when {title} applies.",
            "matched": f"a span about {title}"}


def kn(i):
    return {"id": f"library/k{i}.md", "doc": f"K{i}: when", "card": card(f"K{i}")}


def pin(i):
    return {"id": f"agentsmd-p{i}", "doc": f"P{i}: Procedure {i} when the agent does step {i}.", "pinned": True}


def request(entries, **kw):
    return {"items": [["user", "Open the PR and deploy"]], "moment": {"kind": "user_message"},
            "entries": entries, "prefilter_top_k": 0, **kw}


LEGACY = {"items": [["user", "Open the PR"]], "moment": {"kind": "user_message"},
          "entries": [{"id": "a", "doc": "A: when"}, {"id": "b", "doc": "B: when it applies", "pinned": True}]}


def spec(cascade=None, threshold=0.5, instruction="Judge the entry.", **kw):
    s = {"model": "qwen3-4b", "threshold": threshold, "instruction": instruction, **kw}
    if cascade is not None:
        s["cascade"] = cascade
    return s


TWO = {"gate_variant": "q06b", "gate_min": 1.0, "top_m": 3}
WINDOW = service.W.window([("user", "Open the PR and deploy")])
# NaN, both infinities, a bool and non-numbers: none is a score a reply may carry.
NON_FINITE = (float("nan"), float("inf"), float("-inf"), True, "0.5", None)


def no_docs_info(scorer):
    """What the real ``qwen.Scorer.score`` reports for no docs on ``request``'s window (its own fresh call)."""
    fresh = Scripted({}, instruction=scorer.instruction)
    scores, info = fresh.score(WINDOW, [])
    assert (scores, fresh.forwards) == ([], [])
    return info


class Server:
    def start(self, variant, scorer, gate_scorer=None):
        server = service.make_server("127.0.0.1", 0, variant, scorer, gate_scorer=gate_scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def raw_post(url, body):
        req = urllib.request.Request(url + "/score", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def post(self, url, body):
        code, raw = self.raw_post(url, body)
        return code, json.loads(raw)

    @staticmethod
    def health(url):
        with urllib.request.urlopen(url + "/health", timeout=10) as r:
            return r.read()

    def spy_gate(self, *scorers):
        """Record every scorer's encode count when the GPU gate is acquired and released."""
        marks = []
        total = lambda: sum(s.enc_count.calls for s in scorers)  # noqa: E731
        acquire, release = service._PriorityGate.acquire, service._PriorityGate.release

        def acq(gate, *a, **k):
            state = acquire(gate, *a, **k)
            marks.append(("acquire", total()))
            return state

        def rel(gate):
            marks.append(("release", total()))
            return release(gate)
        for name, fn in (("acquire", acq), ("release", rel)):
            patcher = mock.patch.object(service._PriorityGate, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        return marks


# ---- the pinned model -------------------------------------------------------------------------------------

class ModelsTest(unittest.TestCase):
    def test_qwen3_0_6b_is_pinned_and_4b_unchanged(self):
        self.assertEqual(qwen.MODELS["qwen3-0.6b"],
                         ("Qwen/Qwen3-Reranker-0.6B", "e61197ed45024b0ed8a2d74b80b4d909f1255473"))
        self.assertEqual(qwen.MODELS["qwen3-4b"],
                         ("Qwen/Qwen3-Reranker-4B", "22e683669bc0f0bd69640a1354a6d0aebcfeede5"))
        self.assertEqual(set(qwen.MODELS), {"qwen3-4b", "qwen3-0.6b"})


# ---- configuration ----------------------------------------------------------------------------------------

class CascadeConfigTest(unittest.TestCase):
    def bad(self, cascade, pattern, vid="v"):
        with self.assertRaisesRegex(ValueError, pattern):
            service.Variant(vid, spec(cascade))

    def test_absent_means_none(self):
        self.assertIsNone(service.Variant("v", spec()).cascade)

    def test_valid_single_stage(self):
        C_ = service.Cascade
        for cascade, want in (({"gate_min": 1.5}, C_(None, 1.5, None, None)),
                              ({"max_knowledge_cards": 5}, C_(None, None, None, 5)),
                              ({"gate_variant": None, "gate_min": 2, "max_knowledge_cards": 6}, C_(None, 2.0, None, 6)),
                              ({"gate_min": -3, "top_m": None}, C_(None, -3.0, None, None))):
            with self.subTest(cascade=cascade):
                got = service.Variant("v", spec(cascade)).cascade
                self.assertEqual(got, want)
                self.assertIs(type(got.gate_min), type(want.gate_min))

    def test_valid_two_stage(self):
        got = service.Variant("v", spec({"gate_variant": "q06b", "gate_min": -1, "top_m": 8,
                                         "max_knowledge_cards": 6})).cascade
        self.assertEqual(got, service.Cascade("q06b", -1.0, 8, 6))
        self.assertEqual(service.Variant("v", spec(TWO)).cascade, service.Cascade("q06b", 1.0, 3, None))

    def test_shape(self):
        for bad in ({}, None, [], [TWO], "q06b", 1, True):
            with self.subTest(cascade=bad):
                with self.assertRaisesRegex(ValueError, "cascade must be a non-empty object"):
                    service.Variant("v", {**spec(), "cascade": bad})

    def test_unknown_keys(self):
        self.bad({"gate_min": 1.0, "topM": 3}, r"unknown keys \['topM'\]")
        self.bad({**TWO, "gate_max": 2.0}, "unknown keys")
        self.bad({"max_knowledge_cards": 2, 7: 1}, "unknown keys")

    def test_gate_variant_name(self):
        for bad in ("", "   ", " q06b", "q06b ", "q0\x006b", "q\u2028", 3, True, ["q06b"]):
            with self.subTest(gate_variant=bad):
                self.bad({**TWO, "gate_variant": bad}, "gate_variant must be non-empty text")

    def test_gate_variant_is_not_itself(self):
        self.bad({**TWO, "gate_variant": "v"}, "must name another variant", vid="v")

    def test_gate_variant_needs_gate_min_and_top_m(self):
        self.bad({"gate_variant": "q06b", "top_m": 3}, "needs both gate_min and top_m")
        self.bad({"gate_variant": "q06b", "gate_min": 1.0}, "needs both gate_min and top_m")
        self.bad({"gate_variant": "q06b", "gate_min": None, "top_m": None, "max_knowledge_cards": 5},
                 "needs both gate_min and top_m")

    def test_top_m_needs_gate_variant(self):
        self.bad({"gate_min": 1.0, "top_m": 3}, "top_m needs a gate_variant")
        self.bad({"gate_variant": None, "max_knowledge_cards": 5, "top_m": 3}, "top_m needs a gate_variant")

    def test_single_model_needs_gate_min_or_cap(self):
        self.bad({"gate_variant": None}, "needs gate_min or max_knowledge_cards")
        self.bad({"gate_min": None, "max_knowledge_cards": None}, "needs gate_min or max_knowledge_cards")

    def test_gate_min_is_finite(self):
        for bad in (float("nan"), float("inf"), float("-inf"), 10 ** 400, True, False, "1.0", [1.0]):
            with self.subTest(gate_min=bad):
                self.bad({**TWO, "gate_min": bad}, "gate_min must be a finite number")
                self.bad({"gate_min": bad}, "gate_min must be a finite number")

    def test_top_m_and_cap_are_positive_integers(self):
        for bad in (True, False, 0, -1, 1.0, 2.5, "3", [3]):
            with self.subTest(value=bad):
                self.bad({**TWO, "top_m": bad}, "top_m must be a positive integer")
                self.bad({"max_knowledge_cards": bad}, "max_knowledge_cards must be a positive integer")
                self.bad({**TWO, "max_knowledge_cards": bad}, "max_knowledge_cards must be a positive integer")

    def config(self, d, variants, active="q4b"):
        cfg = {"host": "127.0.0.1", "port": 0, "active": active, "deployments": str(Path(d) / "deploy.jsonl"),
               "variants": variants}
        p = Path(d) / "service.json"
        p.write_text(json.dumps(cfg))
        return p

    def test_load_config_cross_checks_the_gate_variant(self):
        with tempfile.TemporaryDirectory() as d:
            ok = self.config(d, {"q4b": spec(TWO), "q06b": spec(model="qwen3-0.6b")})
            self.assertEqual(service.load_config(ok)["active"], "q4b")
            for variants, active, pattern in (
                    ({"q4b": spec(TWO)}, "q4b", r"gate_variant 'q06b' is not in variants"),
                    ({"q4b": spec(), "x": spec(TWO)}, "q4b", r"x: cascade.gate_variant 'q06b' is not in"),
                    ({"q4b": spec(TWO), "q06b": spec({"gate_min": 0.0})}, "q4b", "has a cascade itself"),
                    ({"q4b": spec(TWO), "q06b": spec({**TWO, "gate_variant": "q4b"})}, "q4b",
                     "has a cascade itself"),
                    ({"q4b": spec(), "q06b": spec({"top_m": 2})}, "q4b", "top_m needs a gate_variant")):
                with self.subTest(pattern=pattern):
                    with self.assertRaisesRegex(ValueError, pattern):
                        service.load_config(self.config(d, variants, active))


class CalibrateTest(unittest.TestCase):
    def test_score_pair_from_config_refuses_a_cascade_variant(self):
        cfg = TC.flex_config()
        flex, ref = "q4b-cloud-step64-w8a8c", "q4b-cloud-step64-bf16"
        cfg["variants"]["q06b"] = {**cfg["variants"][ref], "model": "qwen3-0.6b"}
        for role, vid, cascade in ((C.FLEX, flex, {"max_knowledge_cards": 6}),
                                   (C.REF, ref, {"gate_variant": "q06b", "gate_min": 0.0, "top_m": 8})):
            c = copy.deepcopy(cfg)
            c["variants"][vid]["cascade"] = cascade
            with self.subTest(role=role), tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(qwen, "Scorer") as factory:
                path = Path(d) / "service.json"
                path.write_text(json.dumps(c))
                with self.assertRaisesRegex(C.CalibrationError, f"{role}: variant {vid!r} has a cascade"):
                    C.score_pair_from_config(path, flex, ref, TC.live_dataset(), TC.T0, torch_module=TC.FakeTorch())
                factory.assert_not_called()


# ---- make_server construction -----------------------------------------------------------------------------

class MakeServerTest(unittest.TestCase):
    def make(self, variant, scorer, gate_scorer=None):
        server = service.make_server("127.0.0.1", 0, variant, scorer, gate_scorer=gate_scorer)
        server.server_close()

    def test_two_stage_needs_a_gate_scorer(self):
        with self.assertRaisesRegex(ValueError, "cascade.gate_variant 'q06b' needs a gate_scorer"):
            self.make(service.Variant("q4b", spec(TWO)), Scripted({}))
        self.make(service.Variant("q4b", spec(TWO)), Scripted({}), Scripted({}))

    def test_an_unexpected_gate_scorer_is_refused(self):
        for cascade in (None, {"gate_min": 1.0}, {"max_knowledge_cards": 3}):
            with self.subTest(cascade=cascade):
                with self.assertRaisesRegex(ValueError, "no cascade.gate_variant"):
                    self.make(service.Variant("q4b", spec(cascade)), Scripted({}), Scripted({}))

    def test_cascade_needs_card_scorers(self):
        bare = lambda text, docs: ([0.0] * len(docs), {})  # noqa: E731
        with self.assertRaisesRegex(ValueError, "a cascade needs a card scorer"):
            self.make(service.Variant("q4b", spec({"gate_min": 1.0})), bare)
        headless = mock.Mock(spec=["score", "prefix", "doc", "count", "suf"])  # no pre and head to size a window
        with self.assertRaisesRegex(ValueError, "a cascade needs a card scorer .*pre and head"):
            self.make(service.Variant("q4b", spec({"gate_min": 1.0})), headless)
        with self.assertRaisesRegex(ValueError, "gate_scorer needs score, prefix"):
            self.make(service.Variant("q4b", spec(TWO)), Scripted({}), bare)
        self.make(service.Variant("q4b", spec()), bare)  # no cascade: a bare callable still serves legacy


# ---- two-stage --------------------------------------------------------------------------------------------

class TwoStageTest(Server, unittest.TestCase):
    PINS = [pin(0), pin(1)]
    KNOW = [kn(i) for i in range(6)]

    def setUp(self):
        self.primary = Scripted({"P0": 0.7, "P1": -0.2, "K0": 9.0, "K1": 1.0, "K2": 2.0, "K3": 1.0, "K4": 9.0,
                                 "K5": 9.0})
        self.gate = Scripted({"K0": 0.1, "K1": 3.0, "K2": 2.0, "K3": 3.0, "K4": -1.0, "K5": 2.0},
                             instruction="Gate the entry.")
        self.marks = self.spy_gate(self.primary, self.gate)

    def serve(self, cascade, threshold=-2.0):
        return self.start(service.Variant("q4b", spec(cascade, threshold=threshold)), self.primary, self.gate)

    def assert_no_encode_in_gate(self):
        self.assertEqual([m[0] for m in self.marks], ["acquire", "release"])
        self.assertEqual(self.marks[0][1], self.marks[1][1], "the GPU gate encoded text")

    def test_gate_open_top_m_ties_cap_and_pinned(self):
        url = self.serve({**TWO, "max_knowledge_cards": 2})
        entries = [self.KNOW[0], self.PINS[0], *self.KNOW[1:4], self.PINS[1], *self.KNOW[4:]]
        code, out = self.post(url, request(entries))
        self.assertEqual(code, 200, out)
        # The gate reads the knowledge cards only, rendered on its own prefix.
        (gate_docs, gate_pre, gate_toks), = self.gate.calls
        self.assertEqual([key(d) for d in gate_docs], ["K0", "K1", "K2", "K3", "K4", "K5"])
        self.assertTrue(all(d.startswith("<card>") for d in gate_docs))
        self.assertEqual(gate_toks, [self.gate.doc(d) for d in gate_docs])
        # Gate ranks K1 = K3 = 3.0 > K2 = K5 = 2.0: top_m 3 keeps K1, K3 and K2 (K5 ties K2, received later).
        (docs, pre, toks), = self.primary.calls
        self.assertEqual([key(d) for d in docs], ["P0", "K1", "K2", "K3", "P1"])  # received order
        self.assertEqual(toks, [self.primary.doc(d) for d in docs])
        self.assertNotEqual(pre[0], gate_pre[0])  # each model's own instruction
        self.assertEqual(len(self.primary.forwards), 1)
        self.assert_no_encode_in_gate()
        # Primary K2 = 2.0 > K1 = K3 = 1.0: the cap of 2 keeps K2 and K1 (K3 ties K1, received later).
        ids = [e["id"] for e in entries]
        self.assertEqual(out["scored_ids"], ["agentsmd-p0", "library/k1.md", "library/k2.md", "agentsmd-p1"])
        self.assertEqual(out["entries_scored"], len(out["scored_ids"]))
        self.assertEqual(out["entries_total"], 8)
        self.assertEqual(out["scores"], dict(zip(ids, [-3.0, 0.7, 1.0, 2.0, -3.0, -0.2, -3.0, -3.0])))
        self.assertEqual(out["sequences"], 1)
        self.assertEqual((out["cards_admitted"], len(out["card_meta"])), (6, 6))
        self.assertEqual(list(out)[-5:], CASCADE_KEYS)
        self.assertEqual({k: out[k] for k in CASCADE_KEYS if k != "cascade_gate_ms"},
                         {"cascade_gate_open": True, "cascade_gate_max": 3.0, "cascade_promoted": 3,
                          "cascade_capped_out": 1})
        self.assertIsInstance(out["cascade_gate_ms"], float)
        self.assertLessEqual(0.0, out["cascade_gate_ms"])
        self.assertLessEqual(out["cascade_gate_ms"], out["ms"])

    def test_gate_min_is_inclusive_and_top_m_may_exceed_the_cards(self):
        url = self.serve({"gate_variant": "q06b", "gate_min": 3.0, "top_m": 64})
        code, out = self.post(url, request([self.PINS[0], *self.KNOW]))
        self.assertEqual(code, 200, out)
        self.assertTrue(out["cascade_gate_open"])
        self.assertEqual((out["cascade_promoted"], out["cascade_capped_out"]), (6, 0))
        self.assertEqual(len(out["scored_ids"]), 7)

    def test_gate_closed_scores_only_pinned(self):
        url = self.serve({"gate_variant": "q06b", "gate_min": 3.5, "top_m": 3, "max_knowledge_cards": 1})
        entries = [self.PINS[0], *self.KNOW, self.PINS[1]]
        code, out = self.post(url, request(entries))
        self.assertEqual(code, 200, out)
        self.assertEqual(len(self.gate.calls), 1)
        self.assertEqual([[key(d) for d in c[0]] for c in self.primary.calls], [["P0", "P1"]])
        self.assertEqual(out["scored_ids"], ["agentsmd-p0", "agentsmd-p1"])
        self.assertEqual(out["entries_scored"], 2)
        self.assertEqual(out["scores"]["agentsmd-p0"], 0.7)
        self.assertTrue(all(out["scores"][e["id"]] == -3.0 for e in self.KNOW))
        self.assertEqual({k: out[k] for k in CASCADE_KEYS if k != "cascade_gate_ms"},
                         {"cascade_gate_open": False, "cascade_gate_max": 3.0, "cascade_promoted": 0,
                          "cascade_capped_out": 0})
        self.assertEqual(out["sequences"], 1)
        self.assert_no_encode_in_gate()

    def test_gate_closed_without_pinned_runs_no_primary_forward(self):
        url = self.serve({"gate_variant": "q06b", "gate_min": 10.0, "top_m": 3})
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual(code, 200, out)
        self.assertEqual(len(self.gate.forwards), 1)
        self.assertEqual((self.primary.calls, self.primary.forwards), ([], []))  # score() is never called
        self.assertEqual((out["sequences"], out["entries_scored"], out["scored_ids"]), (0, 0, []))
        info = no_docs_info(self.primary)
        self.assertEqual(info["sequences"], 0)
        self.assertGreater(info["window_tokens"], 0)
        self.assertEqual({k: out[k] for k in info}, info)  # exactly qwen.Scorer.score's empty-docs info
        self.assertIs(out["window_cut"], False)
        self.assertTrue(all(v == -3.0 for v in out["scores"].values()))
        self.assertFalse(out["cascade_gate_open"])
        self.assertEqual(out["cascade_promoted"], 0)

    def test_gate_closed_without_pinned_survives_a_raising_primary(self):
        url = self.serve({"gate_variant": "q06b", "gate_min": 10.0, "top_m": 3})
        self.primary.fail = RuntimeError("CUDA out of memory")
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual(code, 200, out)
        self.assertEqual((self.primary.calls, self.primary.forwards), ([], []))
        self.assertEqual((out["sequences"], out["scored_ids"], out["cascade_gate_open"]), (0, [], False))
        self.primary.fail = None
        self.assertEqual({k: out[k] for k in ("window_tokens", "window_cut", "sequences")},
                         no_docs_info(self.primary))

    def test_non_finite_pinned_score_is_500_with_the_gate_open(self):
        url = self.serve({**TWO, "max_knowledge_cards": 2})
        for bad in NON_FINITE:
            with self.subTest(bad=bad):
                self.primary.table["P1"] = bad
                code, out = self.post(url, request([self.PINS[0], *self.KNOW, self.PINS[1]]))
                self.assertEqual((code, out), (500, {"error": "non_finite_score", "stage": "primary"}))

    def test_non_finite_pinned_score_is_500_with_the_gate_closed(self):
        url = self.serve({"gate_variant": "q06b", "gate_min": 10.0, "top_m": 3})
        for bad in NON_FINITE:
            with self.subTest(bad=bad):
                self.primary.table["P0"] = bad
                self.primary.calls.clear()
                code, out = self.post(url, request([self.PINS[0], *self.KNOW, self.PINS[1]]))
                self.assertEqual((code, out), (500, {"error": "non_finite_score", "stage": "primary"}))
                self.assertEqual([[key(d) for d in c[0]] for c in self.primary.calls], [["P0", "P1"]])

    def test_gate_open_without_pinned(self):
        url = self.serve({"gate_variant": "q06b", "gate_min": 0.0, "top_m": 2})
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual(code, 200, out)
        self.assertEqual(out["scored_ids"], ["library/k1.md", "library/k3.md"])
        self.assertEqual(out["cascade_promoted"], 2)

    def test_no_admitted_knowledge_skips_the_gate(self):
        window = service.W.window([("user", "Open the PR and deploy")])
        for k in range(6000, 6200):
            primary = Scripted({}, instruction="judge " * k)
            room = 12288 - len(primary.prefix(window)[0])
            if 0 <= room < 20:
                break
        else:
            self.fail("no instruction length leaves under 20 tokens")
        url = self.start(service.Variant("q4b", spec(TWO)), primary, self.gate)
        code, out = self.post(url, request(self.KNOW[:2]))
        self.assertEqual(code, 200, out)
        self.assertEqual((self.gate.calls, len(self.gate._docs)), ([], 0))  # not even planned
        self.assertEqual((primary.calls, primary.forwards), ([], []))
        self.assertEqual((out["cards_admitted"], out["scored_ids"], out["sequences"]), (0, [], 0))
        self.assertEqual({k: out[k] for k in CASCADE_KEYS},
                         {"cascade_gate_open": False, "cascade_gate_max": None, "cascade_gate_ms": 0.0,
                          "cascade_promoted": 0, "cascade_capped_out": 0})

    def test_cards_the_gate_cannot_admit_are_never_promoted(self):
        window = service.W.window([("user", "Open the PR and deploy")])
        sizes = [c.wrapped_tokens for c in routing.plan(self.KNOW[:4], window, Scripted({})).cards]
        for k in range(5000, 6200):
            gate = Scripted(self.gate.table, instruction="gate " * k)
            room = 12288 - len(gate.prefix(window)[0])
            if sum(sizes[:2]) <= room < sum(sizes[:3]):
                break
        else:
            self.fail("no instruction length admits exactly two cards")
        gate.table.update(K2=50.0, K3=50.0)  # would win, but the gate model never scores them
        url = self.start(service.Variant("q4b", spec({**TWO, "gate_min": 0.0})), self.primary, gate)
        code, out = self.post(url, request(self.KNOW[:4]))
        self.assertEqual(code, 200, out)
        self.assertEqual([key(d) for d in gate.calls[0][0]], ["K0", "K1"])
        self.assertEqual(out["cards_admitted"], 4)
        self.assertEqual(out["scored_ids"], ["library/k0.md", "library/k1.md"])
        self.assertEqual(out["cascade_gate_max"], 3.0)

    def test_gate_scorer_failure_is_500(self):
        url = self.serve(TWO)
        self.gate.fail = RuntimeError("CUDA out of memory")
        code, out = self.post(url, request([self.PINS[0], *self.KNOW]))
        self.assertEqual((code, out), (500, {"error": "RuntimeError", "stage": "gate"}))
        self.assertEqual(self.primary.calls, [])
        self.gate.fail = ValueError("does not fit")  # a gate ValueError is not the caller's error either
        code, out = self.post(url, request([self.PINS[0], *self.KNOW]))
        self.assertEqual((code, out), (500, {"error": "ValueError", "stage": "gate"}))

    def test_non_finite_scores_are_500(self):
        url = self.serve({**TWO, "max_knowledge_cards": 1})
        self.gate.table["K3"] = float("nan")
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual((code, out), (500, {"error": "non_finite_score", "stage": "gate"}))
        self.assertEqual(self.primary.calls, [])
        self.gate.table["K3"] = 3.0
        self.primary.table["K2"] = float("inf")
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual((code, out), (500, {"error": "non_finite_score", "stage": "primary"}))

    def test_a_short_score_list_is_500(self):
        url = self.serve(TWO)
        real = self.gate.score
        self.gate.score = lambda *a, **k: (real(*a, **k)[0][:-1], {})
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual((code, out), (500, {"error": "score_count", "stage": "gate"}))
        self.gate.score = real
        real_primary = self.primary.score
        self.primary.score = lambda *a, **k: (real_primary(*a, **k)[0][:-1], {"sequences": 1})
        url = self.serve(TWO)  # the server binds score at construction
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual((code, out), (500, {"error": "score_count", "stage": "primary"}))

    def test_primary_scorer_failure_is_unchanged(self):
        url = self.serve(TWO)
        self.primary.fail = RuntimeError("boom")
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual((code, out), (500, {"error": "RuntimeError"}))

    def test_gate_planning_rejection_is_400_before_the_gpu_gate(self):
        oversize = Scripted({}, instruction="gate " * 7000)
        url = self.start(service.Variant("q4b", spec(TWO)), self.primary, oversize)
        code, out = self.post(url, request([self.PINS[0], *self.KNOW]))
        self.assertEqual(code, 400, out)
        self.assertEqual(out["error"], "fixed_pack_oversize")
        self.assertIsNone(out["index"])
        self.assertEqual((self.marks, self.primary.calls, oversize.calls), ([], [], []))

    def test_gate_card_rejection_names_the_original_index(self):
        self.gate.suf = [0] * routing.WRAPPED_CAP  # only the gate model's labels can never fit
        url = self.serve(TWO)
        entries = [self.PINS[0], self.PINS[1], *self.KNOW]
        code, out = self.post(url, request(entries))
        self.assertEqual(code, 400, out)
        self.assertEqual((out["error"], out["entry"], out["index"]), ("card_envelope", "library/k0.md", 2))
        self.assertEqual(entries[out["index"]]["id"], out["entry"])
        self.assertEqual((self.marks, self.primary.calls, self.gate.calls), ([], [], []))

    def test_gate_rejection_index_maps_through_interleaved_pins(self):
        url = self.serve(TWO)
        entries = [self.KNOW[0], self.PINS[0], self.KNOW[1], self.PINS[1], self.KNOW[2]]
        real = routing.plan

        def plan(es, window, scorer):
            if scorer is self.gate:
                raise routing.Rejected("card_envelope", es[1]["id"], 1, reason="test")
            return real(es, window, scorer)
        with mock.patch.object(routing, "plan", plan):
            code, out = self.post(url, request(entries))
        self.assertEqual(code, 400, out)
        self.assertEqual((out["entry"], out["index"], out["reason"]), ("library/k1.md", 2, "test"))
        for bad in (7, -1, True, "1"):  # anything but an index into the knowledge slice is passed through
            with self.subTest(bad=bad):
                def plan(es, window, scorer, bad=bad):
                    if scorer is self.gate:
                        raise routing.Rejected("card_envelope", None, bad)
                    return real(es, window, scorer)
                with mock.patch.object(routing, "plan", plan):
                    code, out = self.post(url, request(entries))
                self.assertEqual((code, out["index"]), (400, bad))

    def test_gate_tokenizer_failure_is_500_before_the_gpu_gate(self):
        broken = Scripted(self.gate.table, instruction="Gate the entry.", fail_on="K4")
        url = self.start(service.Variant("q4b", spec(TWO)), self.primary, broken)
        code, out = self.post(url, request(self.KNOW))
        self.assertEqual((code, out), (500, {"error": "RuntimeError"}))
        self.assertEqual((self.marks, self.primary.calls, broken.calls), ([], [], []))

    def test_primary_planning_errors_come_first(self):
        url = self.serve(TWO)
        code, out = self.post(url, request(self.KNOW, prefilter_top_k=None))
        self.assertEqual((code, out["error"]), (400, "card_invalid"))
        self.assertEqual(len(self.gate._docs), 0)

    def test_non_card_requests_skip_the_cascade(self):
        url = self.serve(TWO)
        self.primary.table.update(A=0.25, B=-0.5)
        code, out = self.post(url, LEGACY)
        self.assertEqual(code, 200, out)
        self.assertEqual((out["scored_ids"], out["scores"]), (["a", "b"], {"a": 0.25, "b": -0.5}))
        self.assertFalse(set(out) & set(CASCADE_KEYS))
        self.assertEqual(self.gate.calls, [])
        self.assertEqual(len(self.gate._docs), 0)


# ---- single-stage -----------------------------------------------------------------------------------------

class SingleStageTest(Server, unittest.TestCase):
    def setUp(self):
        self.primary = Scripted({"P0": 0.7, "P1": -0.2, "K0": 0.5, "K1": 2.0, "K2": 1.0, "K3": 2.0, "K4": 1.0})
        self.marks = self.spy_gate(self.primary)

    def serve(self, cascade):
        return self.start(service.Variant("q4b", spec(cascade)), self.primary)

    ENTRIES = [pin(0), kn(0), kn(1), kn(2), pin(1), kn(3), kn(4)]

    def test_gate_min_and_cap_in_one_forward_pass(self):
        url = self.serve({"gate_min": 1.5, "max_knowledge_cards": 3})
        code, out = self.post(url, request(self.ENTRIES))
        self.assertEqual(code, 200, out)
        self.assertEqual([[key(d) for d in f] for f in self.primary.forwards],
                         [["P0", "K0", "K1", "K2", "P1", "K3", "K4"]])
        # K1 = K3 = 2.0, then K2 = K4 = 1.0: the cap of 3 keeps K1, K3 and K2 (K4 ties K2, received later).
        self.assertEqual(out["scored_ids"], ["agentsmd-p0", "library/k1.md", "library/k2.md", "agentsmd-p1",
                                             "library/k3.md"])
        self.assertEqual(out["entries_scored"], 5)
        self.assertEqual((out["scores"]["library/k0.md"], out["scores"]["library/k4.md"]), (0.0, 0.0))
        self.assertEqual(out["scores"]["library/k2.md"], 1.0)
        self.assertEqual({k: out[k] for k in CASCADE_KEYS},
                         {"cascade_gate_open": True, "cascade_gate_max": 2.0, "cascade_gate_ms": 0.0,
                          "cascade_promoted": 5, "cascade_capped_out": 2})
        self.assertEqual(self.marks[0][1], self.marks[1][1])

    def test_gate_closed_keeps_pinned(self):
        url = self.serve({"gate_min": 2.5, "max_knowledge_cards": 3})
        code, out = self.post(url, request(self.ENTRIES))
        self.assertEqual(code, 200, out)
        self.assertEqual(len(self.primary.forwards), 1)
        self.assertEqual(out["scored_ids"], ["agentsmd-p0", "agentsmd-p1"])
        self.assertEqual(out["scores"]["agentsmd-p1"], -0.2)
        self.assertTrue(all(out["scores"][f"library/k{i}.md"] == 0.0 for i in range(5)))
        self.assertEqual((out["cascade_gate_open"], out["cascade_gate_max"], out["cascade_promoted"],
                          out["cascade_capped_out"]), (False, 2.0, 0, 0))

    def test_cap_alone(self):
        url = self.serve({"max_knowledge_cards": 1})
        code, out = self.post(url, request(self.ENTRIES))
        self.assertEqual(code, 200, out)
        self.assertEqual(out["scored_ids"], ["agentsmd-p0", "library/k1.md", "agentsmd-p1"])  # K1 ties K3
        self.assertEqual((out["cascade_gate_open"], out["cascade_promoted"], out["cascade_capped_out"]),
                         (True, 5, 4))

    def test_cap_not_reached(self):
        url = self.serve({"max_knowledge_cards": 5})
        code, out = self.post(url, request(self.ENTRIES))
        self.assertEqual(len(out["scored_ids"]), 7)
        self.assertEqual(out["cascade_capped_out"], 0)

    def test_no_admitted_knowledge(self):
        window = service.W.window([("user", "Open the PR and deploy")])
        for k in range(6000, 6200):
            primary = Scripted({}, instruction="judge " * k)
            if 0 <= 12288 - len(primary.prefix(window)[0]) < 20:
                break
        url = self.start(service.Variant("q4b", spec({"max_knowledge_cards": 2})), primary)
        primary.fail = RuntimeError("CUDA out of memory")  # never reached: nothing is admitted
        code, out = self.post(url, request([kn(0)]))
        self.assertEqual(code, 200, out)
        self.assertEqual((primary.calls, primary.forwards), ([], []))
        self.assertEqual((out["cascade_gate_open"], out["cascade_gate_max"], out["cascade_promoted"]),
                         (False, None, 0))
        primary.fail = None
        info = no_docs_info(primary)
        self.assertEqual(info["sequences"], 0)
        self.assertEqual({k: out[k] for k in info}, info)

    def test_non_finite_pinned_score_is_500(self):
        for cascade in ({"gate_min": 0.0}, {"gate_min": 2.5}, {"max_knowledge_cards": 1}):  # open, closed, cap
            url = self.serve(cascade)
            for bad in NON_FINITE:
                with self.subTest(cascade=cascade, bad=bad):
                    self.primary.table["P1"] = bad
                    code, out = self.post(url, request(self.ENTRIES))
                    self.assertEqual((code, out), (500, {"error": "non_finite_score", "stage": "primary"}))

    def test_non_cascade_variant_keeps_legacy_non_finite_scores(self):
        self.primary.table["P1"] = float("nan")
        url = self.start(service.Variant("q4b", spec()), self.primary)
        code, raw = self.raw_post(url, request(self.ENTRIES))
        self.assertEqual(code, 200, raw)
        self.assertIn(b'"agentsmd-p1": NaN', raw)

    def test_non_finite_knowledge_score_is_500(self):
        self.primary.table["K2"] = float("nan")
        url = self.serve({"gate_min": 0.0})
        code, out = self.post(url, request(self.ENTRIES))
        self.assertEqual((code, out), (500, {"error": "non_finite_score", "stage": "primary"}))


# ---- invariance -------------------------------------------------------------------------------------------

def base_service():
    """service.py as released at v1.8.0, loaded beside today's modules."""
    try:
        src = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASE}:contextmd/cue/service.py"],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    loader_spec = importlib.util.spec_from_loader("contextmd.cue._service_v180", loader=None)
    module = importlib.util.module_from_spec(loader_spec)
    module.__package__ = "contextmd.cue"
    exec(compile(src, f"{BASE}:contextmd/cue/service.py", "exec"), module.__dict__)
    return module


TABLE = {"P0": 0.7, "P1": -0.2, **{f"K{i}": round(0.3 * i - 0.4, 2) for i in range(6)}}
CARD_REQ = request([pin(0), *[kn(i) for i in range(3)], pin(1), *[kn(i) for i in range(3, 6)]])
LEGACY_REQS = [LEGACY,
               {"items": [["user", "x"]], "entries": [{"id": f"e{i}", "doc": f"E{i}: z", "pinned": i < 2}
                                                      for i in range(30)], "prefilter_top_k": 0},
               {"items": [["user", "x"]], "entries": [{"id": "a"}]}]


class InvarianceTest(Server, unittest.TestCase):
    def setUp(self):
        self.base = base_service()
        if self.base is None:
            self.skipTest(f"git history with {BASE} is unavailable")

    def serve_base(self):
        server = self.base.make_server("127.0.0.1", 0, self.base.Variant("q4b", spec()), Scripted(TABLE))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_non_cascade_variant_is_byte_identical_to_v180(self):
        old, new = self.serve_base(), self.start(service.Variant("q4b", spec()), Scripted(TABLE))
        with mock.patch("time.monotonic", return_value=1000.0):
            for req in [CARD_REQ, *LEGACY_REQS]:
                with self.subTest(req=json.dumps(req)[:50]):
                    got = self.raw_post(new, req)
                    self.assertEqual(got, self.raw_post(old, req))
                    self.assertNotIn(b"cascade", got[1])
        self.assertEqual(self.health(new), self.health(old))

    def test_cascade_variant_non_card_requests_and_health_are_byte_identical(self):
        old = self.serve_base()
        gate = Scripted(TABLE)
        news = [self.start(service.Variant("q4b", spec(TWO)), Scripted(TABLE), gate),
                self.start(service.Variant("q4b", spec({"gate_min": 0.0, "max_knowledge_cards": 1})),
                           Scripted(TABLE))]
        with mock.patch("time.monotonic", return_value=1000.0):
            for req in LEGACY_REQS:
                for new in news:
                    with self.subTest(req=json.dumps(req)[:50], url=new):
                        self.assertEqual(self.raw_post(new, req), self.raw_post(old, req))
        for new in news:
            self.assertEqual(self.health(new), self.health(old))
        self.assertEqual((gate.calls, len(gate._docs)), ([], 0))

    def test_a_cascade_that_drops_nothing_only_adds_keys(self):
        old = self.serve_base()
        news = [self.start(service.Variant("q4b", spec({"gate_variant": "q06b", "gate_min": -100.0, "top_m": 64,
                                                        "max_knowledge_cards": 64})),
                           Scripted(TABLE), Scripted(TABLE, instruction="Gate.")),
                self.start(service.Variant("q4b", spec({"gate_min": -100.0, "max_knowledge_cards": 6})),
                           Scripted(TABLE))]
        with mock.patch("time.monotonic", return_value=1000.0):
            base = json.loads(self.raw_post(old, CARD_REQ)[1])
            for new in news:
                code, out = self.post(new, CARD_REQ)
                self.assertEqual(code, 200, out)
                self.assertEqual(list(out)[-5:], CASCADE_KEYS)
                added = {k: out.pop(k) for k in CASCADE_KEYS}
                self.assertEqual(out, base)
                self.assertEqual((added["cascade_gate_open"], added["cascade_promoted"],
                                  added["cascade_capped_out"]), (True, 6, 0))

    def test_stage2_echo_and_cascade_together(self):
        policy = {"policy_id": "p", "adapter": "a", "backend": "sdpa", "instruction_sha": "0" * 64,
                  "procedure_min": 0.5, "library_min": 1.0, "library_inline_min": 2.0, "runbook_min": 1.0}
        v = service.Variant("q4b", spec({"max_knowledge_cards": 1}, stage2_contract="cue-score/2", policies=policy))
        code, out = self.post(self.start(v, Scripted(TABLE)), CARD_REQ)
        self.assertEqual(code, 200, out)
        self.assertEqual(list(out)[-7:], ["stage2_contract", "policies", *CASCADE_KEYS])


# ---- serve ------------------------------------------------------------------------------------------------

class ServeTest(unittest.TestCase):
    def run_serve(self, variants, active="q4b"):
        cfg = {"host": "127.0.0.1", "port": 8710, "active": active, "deployments": "unused", "variants": variants}
        loaded = [mock.Mock(name="primary"), mock.Mock(name="gate")]
        events, out = [], io.StringIO()

        def scorer(model, instruction, adapter, quant, compile, attention="sdpa"):
            events.append(("load", model, instruction, attention))
            return loaded[len([e for e in events if e[0] == "load"]) - 1]

        def warm(s, v):
            events.append(("warm", v.id))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "service.json"
            path.write_text(json.dumps(cfg))
            with mock.patch.object(qwen, "Scorer", side_effect=scorer), \
                    mock.patch.object(service, "_warmup", side_effect=warm), \
                    mock.patch.object(service, "make_server") as bind, contextlib.redirect_stdout(out):
                self.assertEqual(service.serve(path), 0)
        return events, bind, json.loads(out.getvalue()), loaded

    def test_two_stage_loads_and_warms_the_gate_before_binding(self):
        variants = {"q4b": spec(TWO), "q06b": spec(model="qwen3-0.6b", instruction="Gate.", attention="flex",
                                                   compile=True)}
        events, bind, started, (primary, gate) = self.run_serve(variants)
        self.assertEqual(events, [("load", "qwen3-4b", "Judge the entry.", "sdpa"),
                                  ("load", "qwen3-0.6b", "Gate.", "flex"), ("warm", "q4b"), ("warm", "q06b")])
        bind.assert_called_once()
        self.assertIs(bind.call_args.args[3], primary)
        self.assertIs(bind.call_args.kwargs["gate_scorer"], gate)
        self.assertEqual(started["gate_variant"], "q06b")
        self.assertEqual(started["serving"], "q4b")

    def test_single_model_variants_load_one_scorer(self):
        for cascade in (None, {"max_knowledge_cards": 6}):
            with self.subTest(cascade=cascade):
                events, bind, started, (primary, _) = self.run_serve({"q4b": spec(cascade)})
                self.assertEqual([e[0] for e in events], ["load", "warm"])
                self.assertIsNone(bind.call_args.kwargs["gate_scorer"])
                self.assertEqual(list(started), ["serving", "attention", "threshold", "host", "port", "load_s",
                                                 "warmup_s"])

    def test_solo_0_6b_variant(self):
        events, _, _, _ = self.run_serve({"q06b": spec(model="qwen3-0.6b")}, active="q06b")
        self.assertEqual(events[0][1], "qwen3-0.6b")


if __name__ == "__main__":
    unittest.main()
