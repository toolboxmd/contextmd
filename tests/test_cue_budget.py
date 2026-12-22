"""Golden token budget for V2 cards (#106) with the real reranker tokenizer. Offline; skipped unless supplied.

    CONTEXTMD_CUE_TOKENIZER=<qwen3-reranker tokenizer.json>   real-tokenizer card bounds (needs ``tokenizers``)
    CONTEXTMD_B3_HARNESS=<scratch/e2e_eval_harness>           B.3 parity and token_budget.json reproduction

The harness run reads only the frozen dev inputs that B.3 reads (w4 dev and clean-negative files, the dev
rankings, the reviewed procedure deck and read-only Git objects of the pinned heads). Run it under the harness's
``audit_run.py`` to prove that. Nothing from the corpus is written anywhere.
"""

import hashlib
import importlib
import json
import os
import re
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import qwen, routing  # noqa: E402

TOKENIZER_SHA = "be75606093db2094d7cd20f3c2f385c212750648bd6ea4fb2bf507a6a4c55506"
HARNESS = os.environ.get("CONTEXTMD_B3_HARNESS")
GOLDEN = {"procedure_wrapped_total": 2262, "procedure_total": 2108, "prefix_proxy": 351, "worst_proxy": 11637,
          "adversarial_proxy": 11574, "adversarial_pre_cap": 10164, "adversarial_suffix": 2817,
          "largest_suffix": 2880, "historical_paths": 200}


def _tokenizer_path():
    if os.environ.get("CONTEXTMD_CUE_TOKENIZER"):
        return Path(os.environ["CONTEXTMD_CUE_TOKENIZER"])
    if HARNESS:
        return Path.home() / "scratch/kw-resolver-test/intent-pilot/bakeoff/runs/qwen3-reranker/model/tokenizer.json"
    return None


def load_encoder():
    path = _tokenizer_path()
    if path is None or not path.is_file():
        return None
    try:
        from tokenizers import Tokenizer
    except ImportError:
        return None
    if hashlib.sha256(path.read_bytes()).hexdigest() != TOKENIZER_SHA:
        raise AssertionError("unexpected reranker tokenizer")
    tok = Tokenizer.from_file(str(path))
    if hasattr(tok, "no_truncation"):
        tok.no_truncation()
    if hasattr(tok, "no_padding"):
        tok.no_padding()
    return lambda s: tok.encode(s, add_special_tokens=False).ids


ENC = load_encoder()


def client(value, n):
    return routing.redact(routing.flatten(value))[: n + 1]


@contextmanager
def fake_forward(scorer):
    """A fake GPU forward; ``scorer.forwards`` records the suffix token lists each pass packed."""
    scorer.forwards = []

    def packed(pre, docs, sufs=None):
        scorer.forwards.append(sufs)
        return _List([0.0] * len(docs))
    with mock.patch.object(qwen, "torch"):
        scorer.packed = packed
        yield


class _List(list):
    def tolist(self):
        return list(self)


@unittest.skipIf(ENC is None, "set CONTEXTMD_CUE_TOKENIZER to the Qwen3 reranker tokenizer.json")
class RealTokenizerTest(unittest.TestCase):
    def test_hostile_cards_stay_within_90_wrapped_tokens(self):
        scorer = qwen.Scorer.text_only(ENC, "Judge.")
        pieces = ["\U0001F680", "数据库", "Zażółć", "x" * 40, "ghp_" + "Q" * 30, "a b", "-/_.", "\u00a0", "\t"]
        for i in range(60):
            text = "".join(pieces[(i * 7 + j) % len(pieces)] for j in range(400))[:2000]
            c = {"type": "runbook", "title": text, "scope": text[:2000][::-1][:1999], "applies": text[3:],
                 "matched": text[7:]}
            c = {k: v if k == "type" else v[: (4000 // 4)] for k, v in c.items()}
            built = routing.build_card(i, {"id": f"r{i}", "doc": text[:100], "card": c}, scorer)
            self.assertLessEqual(built.wrapped_tokens, routing.WRAPPED_CAP)
            self.assertEqual(built.wrapped_tokens, scorer.count(routing.DOCUMENT + built.text) + len(scorer.suf))
            self.assertIsNone(routing.SECRET.search(built.text))

    def test_45_entry_worst_case_with_a_full_window(self):
        scorer = qwen.Scorer.text_only(ENC, "Judge " * 300)
        window = "discard oldest\n" + " x" * 6144
        pinned = [{"id": f"agentsmd-{i}", "doc": "When the agent plans a step " * 6, "pinned": True}
                  for i in range(13)]
        cards = [{"id": f"runbook/d{i}.md", "doc": "d", "card": {
            "type": "runbook", "title": "Title words " * 20, "scope": "runbook/" + "deep/" * 30,
            "applies": "applies when " * 40, "matched": "matched passage " * 30}} for i in range(32)]
        routing.validate(pinned + cards, 0)
        plan = routing.plan(pinned + cards, window, scorer)
        self.assertTrue(plan.pre[1])
        self.assertEqual(len(plan.admitted), 32)
        self.assertLessEqual(plan.pack_tokens, 12288)
        with fake_forward(scorer):
            _, info = scorer.score(window, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
        self.assertEqual(info["sequences"], 1)
        self.assertEqual(scorer.forwards, [plan.doc_tokens])
        self.assertEqual(len(plan.pre[0]) + sum(map(len, plan.doc_tokens)), plan.pack_tokens)


@unittest.skipUnless(HARNESS and ENC is not None, "set CONTEXTMD_B3_HARNESS to the B.3 harness directory")
class GoldenBudgetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.dont_write_bytecode = True
        sys.path.insert(0, HARNESS)
        cls.rc = importlib.import_module("routing_card")
        cls.vtb = importlib.import_module("verify_token_budget")
        cls.golden = json.loads((Path(HARNESS) / "token_budget.json").read_text())
        cls.rows = cls._historical()

    @classmethod
    def _historical(cls):
        """Per dev query, its top-32 knowledge records and window: B.3's own selection, unchanged."""
        rc, vtb = cls.rc, cls.vtb
        qs = rc.data()
        by_id, rows = vtb.verified(qs)
        out = []
        for q in qs:
            key = q["query_id"]
            top = [d for d in rows[key]["rankings"]["bge_p2_v1"] if rc.allowed(d)][:32]
            out.append((q, [rc.record(d, *by_id[key][d]) for d in top]))
        return out

    def scorer(self, name="proxy"):
        return qwen.Scorer.text_only(ENC, self.vtb.INSTRUCTIONS[name], max_doc_cache=100000)

    def wire_card(self, r, query):
        """What the PR 3 client sends for a B.3 record."""
        matched = self.rc.match(r["body"], query)
        return {"type": r["collection"], "title": client(r["title"], 140),
                "scope": client(str(Path(r["canonical_path"]).parent), 120),
                "applies": client(r["applies"], 360), "matched": client(matched, 240)}

    def b3_card(self, r, query):
        """routing_card.card() on flattened, fixpoint-redacted inputs (3.7 "Flattened B.3 parity")."""
        rc = self.rc
        v = routing.redact(routing.flatten(rc.match(r["body"], query)))
        flat = dict(r, title=routing.redact(routing.flatten(r["title"])),
                    applies=routing.redact(routing.flatten(r["applies"])))
        with mock.patch.object(rc, "match", lambda body, query: v):
            return rc.card(flat, rc.V2, query)

    def test_templates_and_constants_match_b3(self):
        rc = self.rc
        self.assertEqual((qwen.PRE, qwen.ASSISTANT), (rc.PRE, rc.ASSISTANT))
        self.assertEqual(qwen.MAX_TOKENS, rc.MAX_TOKENS)
        self.assertEqual(routing.MAX_PACK_TOKENS, qwen.MAX_TOKENS)
        self.assertEqual(qwen.MAX_WINDOW_TOKENS, rc.MAX_WINDOW_TOKENS)
        self.assertEqual(routing.WRAPPED_CAP, rc.CAP[rc.V2])
        self.assertEqual(routing.DOCUMENT, qwen.DOCUMENT)
        self.assertEqual(rc.document("x"), qwen.DOCUMENT + "x")

    def test_pins_and_prefixes(self):
        procs = [self.rc.card(r) for r in self.rc.procedures()]
        scorer = self.scorer()
        wrapped = [len(scorer.doc(p)) for p in procs]
        self.assertEqual(wrapped, self.golden["procedure_wrapped"])
        self.assertEqual(sum(wrapped), GOLDEN["procedure_wrapped_total"])
        self.assertEqual(sum(scorer.count(p) for p in procs), GOLDEN["procedure_total"])
        widths = {k: len(qwen.Scorer.text_only(ENC, i).prefix("")[0]) for k, i in self.vtb.INSTRUCTIONS.items()}
        self.assertEqual(widths, self.golden["prefix_fixed"])
        self.assertEqual(widths["proxy"], GOLDEN["prefix_proxy"])
        for k, i in self.vtb.INSTRUCTIONS.items():
            self.assertEqual(hashlib.sha256(i.encode()).hexdigest(), self.golden["instructions_sha256"][k])

    def test_b3_parity_every_dev_card(self):
        scorer = self.scorer()
        paths, scopes, checked = set(), [], 0
        for q, docs in self.rows:
            query = q["q_goal_plus_latest_3k"]
            for r in docs:
                c = self.wire_card(r, query)
                scopes.append(len(str(Path(r["canonical_path"]).parent)))
                routing.validate([{"id": r["id"], "doc": "x", "card": c}], 0)
                built = routing.build_card(0, {"id": r["id"], "doc": r["title"], "card": c}, scorer)
                self.assertEqual(built.text, self.b3_card(r, query), r["id"])
                self.assertLessEqual(built.wrapped_tokens, 90)
                paths.add(r["id"])
                checked += 1
        self.assertLessEqual(max(scopes), 120)
        self.assertEqual(len(paths), GOLDEN["historical_paths"])
        self.assertEqual(checked, 103 * 32)

    def test_scope_over_120_extension(self):
        """Synthetic deep scopes: B.3 fields with SCOPE = v[:120] before shrink and render."""
        scorer = self.scorer()
        rc = self.rc
        _, docs = self.rows[0]
        for depth, space_at in ((30, None), (30, 119), (30, 120)):
            for r in docs[:8]:
                scope = "runbook/" + "/".join(f"segment{i}" for i in range(depth))
                if space_at is not None:
                    scope = scope[:space_at] + " " + scope[space_at + 1:]
                v = routing.redact(routing.flatten(scope))
                self.assertGreater(len(v), 120)
                c = dict(self.wire_card(r, ""), scope=client(scope, 120))
                built = routing.build_card(0, {"id": r["id"], "doc": "x", "card": c}, scorer)
                flat = dict(r, title=routing.redact(routing.flatten(r["title"])),
                            applies=routing.redact(routing.flatten(r["applies"])))
                m = routing.redact(routing.flatten(rc.match(r["body"], "")))
                with mock.patch.object(rc, "match", lambda body, query: m):
                    f = rc.fields_for(flat, rc.V2, "", None)
                f["SCOPE"] = v[:120]
                with mock.patch.object(rc, "fields_for", lambda *a, **k: dict(f)):
                    want = rc.card(flat, rc.V2, "")
                self.assertEqual(built.text, want)
                if space_at == 119 and built.text == rc.render(f):
                    self.assertIn("SCOPE: " + v[:120] + "\n", built.text)
                    self.assertTrue(v[:120].endswith(" "))

    def test_token_budget_reproduces(self):
        rc, vtb = self.rc, self.vtb
        scorer = self.scorer()
        procs = [rc.card(r) for r in rc.procedures()]
        pinned = [{"id": f"procedure-{i}", "doc": p, "pinned": True} for i, p in enumerate(procs)]
        largest, before_cap, per_query = {}, {}, []
        for q, docs in self.rows:
            query = q["q_goal_plus_latest_3k"]
            entries = []
            for r in docs:
                c = self.wire_card(r, query)
                built = routing.build_card(0, {"id": r["id"], "doc": "x", "card": c}, scorer)
                raw = scorer.count(routing.DOCUMENT + routing.render(routing.fields(c))) + len(scorer.suf)
                if built.wrapped_tokens > largest.get(r["id"], (0,))[0]:
                    largest[r["id"]] = built.wrapped_tokens, c
                if raw > before_cap.get(r["id"], (0,))[0]:
                    before_cap[r["id"]] = raw, built.wrapped_tokens, c
                entries.append({"id": r["id"], "doc": "x", "card": c})
            plan = routing.plan(pinned + entries, vtb.window(q), scorer)
            self.assertEqual(len(plan.admitted), 32)
            per_query.append(plan.pack_tokens)
        self.assertEqual(vtb.stats(per_query), self.golden["historical_bge_packed"]["proxy"][rc.V2])
        self.assertEqual(len(largest), GOLDEN["historical_paths"])

        top = sorted(largest.values(), key=lambda x: -x[0])[:32]
        adversarial = sorted(before_cap.values(), key=lambda x: -x[0])[:32]
        self.assertEqual(sum(x[0] for x in top), GOLDEN["largest_suffix"])
        self.assertEqual(sum(x[0] for x in adversarial), GOLDEN["adversarial_pre_cap"])
        self.assertEqual(sum(x[1] for x in adversarial), GOLDEN["adversarial_suffix"])

        stress_window = "discard oldest\n" + " x" * 6144
        for name, picked, want in (("worst", [x[1] for x in top], GOLDEN["worst_proxy"]),
                                   ("adversarial", [x[2] for x in adversarial], GOLDEN["adversarial_proxy"])):
            with self.subTest(pack=name):
                cards = [{"id": f"stress/{i}", "doc": "x", "card": c} for i, c in enumerate(picked)]
                routing.validate(pinned + cards, 0)
                plan = routing.plan(pinned + cards, stress_window, scorer)
                self.assertEqual(len(plan.docs), 45)
                self.assertEqual(len(plan.admitted), 32)
                self.assertEqual(plan.pack_tokens, want)
                self.assertEqual(len(plan.pre[0]), GOLDEN["prefix_proxy"] + 6144)
                self.assertTrue(plan.pre[1])
                with fake_forward(scorer):
                    _, info = scorer.score(stress_window, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
                self.assertEqual(info["sequences"], 1)
                self.assertEqual(scorer.forwards, [plan.doc_tokens])
                self.assertEqual(len(plan.pre[0]) + sum(map(len, plan.doc_tokens)), want)
        bound = GOLDEN["prefix_proxy"] + 6144 + GOLDEN["procedure_wrapped_total"] + 32 * 90
        self.assertEqual(bound, self.golden["budget"]["6144"]["proxy"]["v2_upper"])
        self.assertEqual(GOLDEN["adversarial_proxy"],
                         self.golden["budget"]["6144"]["proxy"]["stress_packed"]["V2_largest_before_cap"])


if __name__ == "__main__":
    unittest.main()
