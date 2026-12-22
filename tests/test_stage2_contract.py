"""Optional ``stage2_contract`` and ``policies`` on Cue variants (#108): validation, echo and invariance."""

import copy
import importlib.util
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

from contextmd.cue import qwen, service  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = "e2ae002b70037b1db1aea02f3d9411a70e913b7c"  # v1.7.0

POLICY = {"policy_id": "flex-w8a8-2027-01-15", "adapter": "q4b-cloud-step64-w8a8c", "backend": "flex",
          "instruction_sha": "0123456789abcdef" * 4, "procedure_min": 0.5, "library_min": 2.0,
          "library_inline_min": 2.5, "runbook_min": 2}


def spec(**kw):
    return {"threshold": 0.5, "instruction": "Judge the entry.", **kw}


_POLICY = object()


def staged(policies=_POLICY, contract="cue-score/2"):
    return spec(stage2_contract=contract, policies=copy.deepcopy(POLICY) if policies is _POLICY else policies)


class VariantTest(unittest.TestCase):
    def test_absent_means_none(self):
        v = service.Variant("v", spec())
        self.assertEqual((v.stage2_contract, v.policies, v.stage2_fields()), (None, None, {}))

    def test_single_and_named_policies(self):
        v = service.Variant("v", staged())
        self.assertEqual(v.stage2_fields(), {"stage2_contract": "cue-score/2", "policies": POLICY})
        named = {"knowledge": POLICY, "knowledge-0.6b": {**POLICY, "backend": "sdpa", "library_min": -6,
                                                         "library_inline_min": -5.5}}
        v = service.Variant("v", staged(named))
        self.assertEqual(v.stage2_fields()["policies"], named)

    def test_copies_are_defensive(self):
        s = staged()
        v = service.Variant("v", s)
        s["policies"]["procedure_min"] = 99.0
        out = v.stage2_fields()
        self.assertEqual(out["policies"]["procedure_min"], 0.5)
        out["policies"]["procedure_min"] = -1.0
        out["policies"]["extra"] = 1
        self.assertEqual(v.stage2_fields()["policies"], POLICY)
        self.assertIsNot(v.stage2_fields()["policies"], v.stage2_fields()["policies"])

    def bad(self, s, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            service.Variant("v", s)

    def test_contract_and_policies_come_together(self):
        self.bad(spec(stage2_contract="cue-score/2"), "together")
        self.bad(spec(policies=POLICY), "together")

    def test_contract_text(self):
        for bad in ("", "   ", " cue-score/2", "cue-score/2\n", "cue\x00score", "cue\u2028score", 2, None,
                    ["cue-score/2"], True):
            with self.subTest(contract=bad):
                self.bad(staged(contract=bad), "stage2_contract")

    def test_policies_shape(self):
        for bad in ({}, [], [POLICY], "flex", None, 1):
            with self.subTest(policies=bad):
                self.bad(staged(bad), "policies")
        self.bad(staged({"": POLICY}), "names")
        self.bad(staged({"k\x07": POLICY}), "names")
        self.bad(staged({"k": {**POLICY, "backend": "eager"}}), r"policies\['k'\].backend")
        self.bad(staged({"policy_id": POLICY}), "exactly")  # a policy_id key means one tuple

    def test_policy_fields(self):
        cases = [({k: v for k, v in POLICY.items() if k != "runbook_min"}, "exactly"),
                 ({**POLICY, "threshold": 1.0}, "exactly"),
                 ({**POLICY, "policy_id": ""}, "policy_id"), ({**POLICY, "policy_id": 7}, "policy_id"),
                 ({**POLICY, "adapter": " "}, "adapter"), ({**POLICY, "adapter": "a\tb"}, "adapter"),
                 ({**POLICY, "backend": "SDPA"}, "backend"), ({**POLICY, "backend": ["flex"]}, "backend"),
                 ({**POLICY, "instruction_sha": "A" * 64}, "instruction_sha"),
                 ({**POLICY, "instruction_sha": "a" * 63}, "instruction_sha"),
                 ({**POLICY, "instruction_sha": "a" * 64 + "\n"}, "instruction_sha"),
                 ({**POLICY, "instruction_sha": None}, "instruction_sha"),
                 ({**POLICY, "library_min": 2.5}, "below"), ({**POLICY, "library_min": 3}, "below")]
        for key in ("procedure_min", "library_min", "library_inline_min", "runbook_min"):
            for bad in (True, False, "0.5", None, float("nan"), float("inf"), float("-inf"), [1.0], 10 ** 400,
                        -(10 ** 400)):
                cases.append(({**POLICY, key: bad}, key))
        for key in ("policy_id", "adapter"):
            for bad in (f" {POLICY[key]}", f"{POLICY[key]} ", f"{POLICY[key]}\u3000"):
                cases.append(({**POLICY, key: bad}, f"{key} .*surrounding whitespace"))
        for policy, pattern in cases:
            with self.subTest(policy=policy):
                self.bad(staged(policy), pattern)
                service.validate_policy(POLICY)
                with self.assertRaisesRegex(ValueError, pattern):
                    service.validate_policy(policy)

    def test_named_policy_keys_have_no_surrounding_whitespace(self):
        for name in (" release", "release ", "\u00a0release"):
            with self.subTest(name=name):
                self.bad(staged({"release": POLICY, name: POLICY}), "policy names .*surrounding whitespace")
        service.Variant("v", staged({"release": POLICY, "pilot": {**POLICY, "policy_id": "flex-pilot-1"}}))

    def test_load_config_refuses_any_bad_variant(self):
        cfg = json.loads((ROOT / "deploy/cue/service.example.json").read_text())
        cfg["variants"]["q4b-cloud-step64-bf16"].update(stage2_contract="cue-score/2",
                                                         policies={**POLICY, "backend": "cuda"})
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "service.json"
            p.write_text(json.dumps(cfg))
            with self.assertRaisesRegex(ValueError, "backend"):
                service.load_config(p)


# ---- served replies ---------------------------------------------------------------------------------------

def words(s):
    return [zlib.crc32(t.encode("utf-8", "surrogatepass")) % 150000 for t in re.findall(r"\w+|[^\w\s]|\s+", s)]


class _Scores(list):
    def tolist(self):
        return list(self)


class TokScorer(qwen.Scorer):
    """The real tokenizer path with a fake forward."""

    def __init__(self):
        self._init_text(words, "Judge the entry.", qwen.MAX_DOC_CACHE)

    def score(self, window, docs, pre=None, doc_tokens=None):
        with mock.patch.object(qwen, "torch") as t:
            t.inference_mode.return_value.__enter__.return_value = None
            self.packed = lambda pre, docs, sufs=None: _Scores([round(len(d) / 100 - 0.5, 4) for d in docs])
            return qwen.Scorer.score(self, window, docs, pre=pre, doc_tokens=doc_tokens)


class Legacy:
    def __call__(self, text, docs):
        return [round(len(d) / 10 - 1.3, 3) for d in docs], {"window_tokens": len(text) // 4, "window_cut": False,
                                                             "sequences": 1}


def base_service():
    """service.py as released at v1.7.0, loaded beside today's modules."""
    try:
        src = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASE}:contextmd/cue/service.py"],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    loader_spec = importlib.util.spec_from_loader("contextmd.cue._service_v170", loader=None)
    module = importlib.util.module_from_spec(loader_spec)
    module.__package__ = "contextmd.cue"
    exec(compile(src, f"{BASE}:contextmd/cue/service.py", "exec"), module.__dict__)
    return module


CARD = {"type": "library", "title": "Deploy", "scope": "library", "applies": "When deploying.", "matched": "deploy"}
CARD_REQ = {"items": [["user", "Deploy bestia"]], "moment": {"kind": "user_message"}, "prefilter_top_k": 0,
            "entries": [{"id": "agentsmd-a", "doc": "Procedure A: when deploying.", "pinned": True},
                        {"id": "library/deploy.md", "doc": "Deploy: when", "card": CARD}]}
LEGACY_REQS = [
    {"items": [["user", "Open the PR"]], "moment": {"kind": "user_message"},
     "entries": [{"id": "a", "doc": "A: when"}, {"id": "b", "doc": "B: when it applies"}]},
    {"items": [["user", "x"]], "entries": [{"id": f"e{i}", "doc": f"E{i}: z", "pinned": i < 2} for i in range(30)],
     "prefilter_top_k": 0},
    {"items": [["user", "x"]], "entries": [{"id": "a"}]},
]


class ReplyTest(unittest.TestCase):
    def setUp(self):
        self.base = base_service()
        if self.base is None:
            self.skipTest(f"git history with {BASE} is unavailable")

    def serve(self, module, variant_spec, scorer):
        server = module.make_server("127.0.0.1", 0, module.Variant("v1", variant_spec), scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def post(url, body):
        req = urllib.request.Request(url + "/score", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    @staticmethod
    def health(url):
        with urllib.request.urlopen(url + "/health", timeout=10) as r:
            return r.read()

    def test_non_card_and_health_are_byte_identical_even_when_configured(self):
        old = self.serve(self.base, spec(), Legacy())
        new = self.serve(service, staged(), Legacy())
        old_tok = self.serve(self.base, spec(), TokScorer())
        new_tok = self.serve(service, staged(), TokScorer())
        with mock.patch("time.monotonic", return_value=1000.0):
            for req in LEGACY_REQS:
                with self.subTest(req=json.dumps(req)[:50]):
                    self.assertEqual(self.post(new, req), self.post(old, req))
                    self.assertEqual(self.post(new_tok, req), self.post(old_tok, req))
        self.assertEqual(self.health(new), self.health(old))
        self.assertEqual(self.health(new_tok), self.health(old_tok))
        self.assertNotIn(b"stage2", self.health(new_tok))

    def test_card_reply_is_v170_without_configuration(self):
        old = self.serve(self.base, spec(), TokScorer())
        new = self.serve(service, spec(), TokScorer())
        with mock.patch("time.monotonic", return_value=1000.0):
            got_old, got_new = self.post(old, CARD_REQ), self.post(new, CARD_REQ)
        self.assertEqual(got_old[0], 200)
        self.assertEqual(got_new, got_old)

    def test_card_reply_adds_the_echo(self):
        old = self.serve(self.base, staged(), TokScorer())
        named = {"knowledge": POLICY}
        new = self.serve(service, staged(), TokScorer())
        new_named = self.serve(service, staged(named), TokScorer())
        with mock.patch("time.monotonic", return_value=1000.0):
            base = json.loads(self.post(old, CARD_REQ)[1])
            code, raw = self.post(new, CARD_REQ)
            again = self.post(new, CARD_REQ)[1]
            named_out = json.loads(self.post(new_named, CARD_REQ)[1])
        out = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual(raw, again)
        self.assertEqual((out.pop("stage2_contract"), out.pop("policies")), ("cue-score/2", POLICY))
        self.assertEqual(out, base)
        self.assertEqual(list(json.loads(raw))[-2:], ["stage2_contract", "policies"])  # appended, keys unmoved
        self.assertEqual(named_out["policies"], named)
        self.assertEqual(json.loads(raw)["policies"]["runbook_min"], 2)  # no coercion: an int stays an int


if __name__ == "__main__":
    unittest.main()
