"""V2 routing cards (#106): wire validation, redaction, slicing, shrink, admission, locking and legacy invariance."""

import importlib.util
import collections
import json
import random
import re
import subprocess
import sys
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import qwen, routing, service  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = "f8087cb5f6828987697438502b63a9bf1999e3c9"


def words(s):
    """A deterministic stand-in tokenizer: one token per word, punctuation mark or whitespace run."""
    return [zlib.crc32(t.encode("utf-8", "surrogatepass")) % 150000 for t in re.findall(r"\w+|[^\w\s]|\s+", s)]


def chars(s):
    return [ord(c) for c in s]


class TokScorer(qwen.Scorer):
    """A real Scorer tokenizer path (lock, cache, count, prefix, doc) with a fake GPU forward."""

    def __init__(self, enc=words, instruction="Judge the entry.", max_doc_cache=qwen.MAX_DOC_CACHE):
        self._init_text(enc, instruction, max_doc_cache)
        self.calls = []
        self.forwards = []  # (docs, sufs) of every fake forward pass
        self.score_gate = None

    def fake_packed(self, pre, docs, sufs=None):
        self.forwards.append((list(docs), sufs))
        return _Scores([float(len(d)) / 100 for d in docs])

    def score(self, window, docs, pre=None, doc_tokens=None):
        self.calls.append((window, list(docs), pre, doc_tokens))
        if self.score_gate is not None:
            self.score_gate.wait(5)
        with mock.patch.object(qwen, "torch") as t:
            t.inference_mode.return_value.__enter__.return_value = None
            self.packed = self.fake_packed
            return qwen.Scorer.score(self, window, docs, pre=pre, doc_tokens=doc_tokens)


class _Scores(list):
    def tolist(self):
        return list(self)


def card(title="Title", scope="runbook/rocky", applies="Use when the thing happens.", matched="A matched span.",
         type="runbook"):
    return {"type": type, "title": title, "scope": scope, "applies": applies, "matched": matched}


def knowledge(i, **kw):
    return {"id": f"runbook/k{i}.md", "doc": f"K{i}: applies", "card": card(**{"title": f"Doc {i}", **kw})}


PINNED = [{"id": f"agentsmd-p{i}", "doc": f"Procedure {i}: when the agent does step {i}.", "pinned": True}
          for i in range(3)]


def request(entries, **kw):
    return {"items": [["user", "Open the PR and deploy"]], "moment": {"kind": "user_message"},
            "entries": entries, "prefilter_top_k": 0, **kw}


# ---- the redaction oracle --------------------------------------------------------------------------------

def oracle_spans(s):
    """Independent oracle: every branch tried with Pattern.match at every start (left context retained)."""
    out = []
    for b in routing.SECRET_BRANCHES:
        p = re.compile(b)
        for i in range(len(s)):
            m = p.match(s, i)
            if m:
                out.append(m.span())
    return out


def oracle_redact(s):
    while True:
        merged = []
        for a, b in sorted(oracle_spans(s)):
            if merged and a < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        t, last = "", 0
        for a, b in merged:
            t += s[last:a] + "[redacted]"
            last = b
        t += s[last:]
        if t == s:
            return s
        s = t


def oracle_source_spans(s):
    """Independent original-offset oracle for the fixpoint: (final text, source intervals, passes).

    Every code point carries its provenance: an offset of ``s``, or the marker that replaced an interval of
    ``s``. Each pass finds matches with ``oracle_spans`` on the current text, merges overlapping (not touching)
    intervals, and replaces each merged interval with a marker whose source interval is the union of the
    provenance it covers. A marker covered only in part is absorbed whole. The returned intervals are those of
    the markers left at the fixpoint, in order.
    """
    cur = [(c, ("src", i)) for i, c in enumerate(s)]
    marks, passes = [], 0

    def source(tag):
        return (tag[1], tag[1] + 1) if tag[0] == "src" else marks[tag[1]]
    while True:
        text = "".join(c for c, _ in cur)
        merged = []
        for a, b in sorted(oracle_spans(text)):
            if merged and a < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        if not merged:
            break
        passes += 1
        out, last = [], 0
        for a, b in merged:
            out += cur[last:a]
            covered = [source(t) for _, t in cur[a:b]]
            marks.append((min(lo for lo, _ in covered), max(hi for _, hi in covered)))
            out += [(c, ("mark", len(marks) - 1)) for c in "[redacted]"]
            last = b
        out += cur[last:]
        cur = out
    spans, prev = [], None
    for _, tag in cur:
        if tag[0] == "mark" and tag != prev:
            spans.append(marks[tag[1]])
        prev = tag
    return "".join(c for c, _ in cur), spans, passes


def splice(s, spans):
    """``s`` with each disjoint source interval replaced by one marker."""
    out, last = "", 0
    for a, b in spans:
        out += s[last:a] + "[redacted]"
        last = b
    return out + s[last:]


SECRETS = {
    "private_key": "-----BEGIN RSA PRIVATE KEY-----",
    "github": "ghp_" + "a1B2" * 6,
    "github_pat": "github_pat_" + "x" * 22,
    "openai": "sk-" + "Q" * 24,
    "openai_proj": "sk-proj-" + "z9" * 11,
    "slack": "xoxb-" + "1" * 20,
    "hf": "hf_" + "k" * 20,
    "google": "AIza" + "S" * 20,
    "aws": "AKIA" + "ABCDEFGH12345678",
    "jwt": "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4",
    "url": "https://admin:hunter22@example.com",
    "api_key": "api_key = 'abcdefghijklmnop'",
    "password": "PASSWORD: correcthorsebattery",
    "token": "token=0123456789abcdef",
    "bearer": "Bearer abcdefghijklmnopqrstuv",
    "secret": 'secret"=QWERTYUIOPASDFGH',
}


class RedactTest(unittest.TestCase):
    def test_branches_are_the_secret_regex(self):
        source = (
            r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|'
            r'(?:gh[pousr]_|github_pat_|\bsk-(?:proj-)?|xox[baprs]-|hf_|AIza)[\w-]{20,}|'
            r'AKIA[A-Z0-9]{16}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}|'
            r'://[^\s/:@]{2,}:[^\s/@]{5,}@|'
            r'(?i:(?:api[_-]?key|password|passwd|secret|token|bearer)\b["\x27]?'
            r'(?:\s*[:=]\s*|(?<=bearer)\s+)["\x27]?[\w+/=-]{12,})')
        self.assertEqual(routing.SECRET.pattern, source)
        self.assertEqual(len(routing.SECRET_BRANCHES), 6)

    def test_spec_fixtures(self):
        cases = {
            "password=eyJabcdefghij.abcdefghij.abcdefghij": "[redacted]",
            "AKIA" + "A" * 16 + "sk-" + "x" * 20: "[redacted][redacted]",
            "see ://ab:://cd:password=abc/defghijklmn@@ ok": "see [redacted] ok",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                got = routing.redact(raw)
                self.assertEqual(got.encode(), want.encode())
                self.assertIsNone(routing.SECRET.search(got))
                self.assertEqual(routing.redact(got), got)
                self.assertEqual(got, oracle_redact(raw))
                self.assertEqual(routing.redact(routing.redact(routing.flatten(got))), got)

    def test_one_pass_needs_the_union_not_the_first_match(self):
        # finditer on SECRET would stop at the assignment and leave the JWT tail.
        raw = "password=eyJabcdefghij.abcdefghij.abcdefghij"
        naive = routing.SECRET.sub("[redacted]", raw)
        self.assertNotEqual(naive, "[redacted]")
        self.assertEqual(routing.redact(raw), "[redacted]")

    def test_every_branch_in_every_field_and_doc(self):
        for name, secret in SECRETS.items():
            with self.subTest(branch=name):
                self.assertTrue(routing.SECRET.search(secret), name)
                raw = f"before {secret} after"
                got = routing.redact(raw)
                self.assertNotIn(secret, got)
                self.assertIn("[redacted]", got)
                self.assertIsNone(routing.SECRET.search(got))
                c = card(title=raw, scope=raw, applies=raw, matched=raw)
                f = routing.fields(c)
                for label in routing.VARIABLE:
                    self.assertIsNone(routing.SECRET.search(f[label]), (name, label))
                    self.assertIn("[redacted]", f[label])
                built = routing.build_card(0, {"id": "x", "doc": raw, "card": c}, TokScorer())
                self.assertNotIn(secret, built.text)
                self.assertIsNone(routing.SECRET.search(built.doc))
                self.assertIn("[redacted]", built.doc)

    def test_redaction_precedes_slicing(self):
        # A secret straddling the TITLE slice is masked before the cut, so no fragment survives.
        secret = "ghp_" + "Z" * 30
        title = "t" * 125 + " " + secret
        f = routing.fields(card(title=title))
        self.assertEqual(f["TITLE"], "t" * 125 + " [redacted]")
        self.assertNotIn("ZZZ", f["TITLE"])

    def test_matches_oracle_on_fuzz(self):
        rng = random.Random(106)
        atoms = ["password", "token", "Bearer", "api-key", "secret", "=", ":", " ", "  ", "'", '"', "://", "@",
                 "/", "ab", "cd", "sk-", "proj-", "AKIA", "eyJ", ".", "ghp_", "xoxs-", "hf_", "AIza", "x" * 12,
                 "A" * 16, "abcdefghij", "-----BEGIN ", "RSA ", "PRIVATE KEY-----", "\u017f", "\u212a", "_"]
        for _ in range(3000):
            s = "".join(rng.choice(atoms) for _ in range(rng.randint(0, 14)))
            got = routing.redact(s)
            self.assertEqual(sorted(routing.secret_spans(s)), sorted(oracle_spans(s)), s)
            self.assertEqual(got, oracle_redact(s), s)
            self.assertIsNone(routing.SECRET.search(got), s)
            self.assertEqual(routing.redact(got), got)

    def test_redaction_preserves_flattening(self):
        rng = random.Random(7)
        for _ in range(500):
            s = routing.flatten(" ".join(rng.choice(list(SECRETS.values()) + ["word", "x y"])
                                         for _ in range(rng.randint(1, 6))))
            got = routing.redact(s)
            self.assertEqual(got, routing.flatten(got))


class SourceSpanTest(unittest.TestCase):
    """Each final marker maps back to the exact interval of the original text it replaced."""

    def check(self, raw, want_spans, want_passes=None):
        text, spans, passes = oracle_source_spans(raw)
        self.assertEqual(spans, want_spans, raw)
        self.assertEqual(text, routing.redact(raw), raw)
        self.assertEqual(splice(raw, spans), text, raw)
        self.assertIsNone(routing.SECRET.search(text))
        if want_passes is not None:
            self.assertEqual(passes, want_passes, raw)
        return text

    def test_nested_url(self):
        raw = "see ://ab:://cd:password=abc/defghijklmn@@ ok"
        self.assertEqual(self.check(raw, [(4, 42)]), "see [redacted] ok")
        self.assertEqual(raw[4:42], "://ab:://cd:password=abc/defghijklmn@@")

    def test_overlapping_jwt_and_assignment(self):
        raw = "x password=eyJabcdefghij.abcdefghij.abcdefghij y"
        self.assertEqual(self.check(raw, [(2, len(raw) - 2)], 1), "x [redacted] y")
        raw = "Bearer eyJabcdefghij.abcdefghij.abcdefghij!"  # bearer value stops at the first dot, inside the JWT
        self.assertEqual(routing.secret_spans(raw), [(7, 42), (0, 20)])
        self.assertEqual(self.check(raw, [(0, 42)], 1), "[redacted]!")

    def test_akia_then_sk_needs_a_second_pass(self):
        raw = "AKIA" + "A" * 16 + "sk-" + "x" * 20
        self.assertEqual(self.check(raw, [(0, 20), (20, 43)], 2), "[redacted][redacted]")
        self.assertEqual(routing.secret_spans(raw), [(0, 20)])  # no \b before sk- until AKIA is masked

    def test_two_touching_secrets_stay_two_markers(self):
        raw = "AKIA" + "BCDEFGH123456789" + "AKIA" + "ZYXWVUT987654321"
        self.assertEqual(routing.secret_spans(raw), [(0, 20), (20, 40)])
        self.assertEqual(self.check(raw, [(0, 20), (20, 40)], 1), "[redacted][redacted]")
        self.assertEqual(routing.redact(raw), "[redacted][redacted]")

    def test_merge_rule_is_overlap_not_touch(self):
        # a < merged[-1][1]: touching intervals stay apart, overlapping ones merge.
        for spans, want in (([(0, 3), (3, 6)], "[redacted][redacted]"), ([(0, 4), (3, 6)], "[redacted]"),
                            ([(0, 6), (1, 2)], "[redacted]"), ([(0, 2), (4, 6)], "[redacted]cd[redacted]")):
            with self.subTest(spans=spans), mock.patch.object(routing, "secret_spans", return_value=spans):
                self.assertEqual(routing._mask_once("abcdef"), want)

    def test_front_matter_boundary(self):
        head = "---\nname: Deploy\napplies: use token=" + "F" * 16 + "\n---\n"
        body = "Bearer " + "B" * 20 + " then run"
        raw = head + body
        a = raw.index("token=")
        b = raw.index("\n---\n")
        c = len(head)
        self.assertEqual(self.check(raw, [(a, b), (c, c + 27)]),
                         head[:a] + "[redacted]\n---\n[redacted] then run")
        m = re.match(r"^---\n(.*?)\n---\n", self.check(raw, [(a, b), (c, c + 27)]), re.S)
        self.assertIsNotNone(m)  # redaction never glues across the front-matter terminator

    def test_secret_straddling_the_450_lead_cut(self):
        body = "w" * 430 + " ghp_" + "G" * 30 + " tail"
        spans = [(431, 465)]
        self.check(body, spans)
        a, b = spans[0]
        self.assertTrue(a < 450 < b)
        self.assertNotIn("GGG", routing.redact(body)[:450])
        self.assertIn("G" * 15, routing.redact(body[:450]))  # cutting first would leak a fragment
        f = routing.fields(card(applies=body[-200:], matched=body[-100:]))
        self.assertNotIn("GGG", f["APPLIES"] + f["MATCHED"])

    def test_secret_straddling_the_320_matched_window(self):
        body = "m" * 300 + " sk-" + "Q" * 30 + " end"
        spans = [(301, 334)]
        self.check(body, spans)
        self.assertTrue(spans[0][0] < 320 < spans[0][1])
        self.assertNotIn("QQQ", routing.redact(body)[:320])
        self.assertIn("Q" * 16, routing.redact(body[:320]))

    def test_secret_straddling_the_card_slices(self):
        for label, key, n in routing.TEXT_FIELDS:
            with self.subTest(field=label):
                value = "v" * (n - 10) + " password=" + "p" * 24
                start = n - 10 + 1
                self.check(value, [(start, len(value))])
                self.assertTrue(start < n < len(value))
                got = routing.fields(card(**{key: value}))[label]
                self.assertEqual(got, ("v" * (n - 10) + " [redacted]")[:n])

    def test_matches_redact_on_fuzz(self):
        rng = random.Random(1061)
        atoms = ["password", "token", "Bearer", "=", ":", " ", "'", "://", "@", "/", "ab", "sk-", "AKIA",
                 "eyJ", ".", "ghp_", "x" * 12, "A" * 16, "abcdefghij", "-----BEGIN ", "PRIVATE KEY-----", "\n---\n"]
        for _ in range(1500):
            raw = "".join(rng.choice(atoms) for _ in range(rng.randint(0, 12)))
            text, spans, _ = oracle_source_spans(raw)
            self.assertEqual(text, routing.redact(raw), raw)
            self.assertEqual(splice(raw, spans), text, raw)
            self.assertTrue(all(a < b <= c < d for (a, b), (c, d) in zip(spans, spans[1:])), raw)


# ---- slicing and the slice + 1 client contract ----------------------------------------------------------

def client(value, n):
    """PR 3 client preparation: flatten, redact the full value, clip at slice + 1 code points."""
    return routing.redact(routing.flatten(value))[: n + 1]


class SliceTest(unittest.TestCase):
    LIMITS = {"TITLE": ("title", 140), "SCOPE": ("scope", 120), "APPLIES": ("applies", 360),
              "MATCHED": ("matched", 240)}

    @staticmethod
    def spaced(n, space_at, total, astral=False):
        fill = "\U0001F600" if astral else "a"
        chars_ = [fill] * total
        for i in range(1, total, 7):
            if i not in (space_at - 1, space_at + 1):
                chars_[i] = "b"
        chars_[space_at] = " "
        return "".join(chars_)

    def test_boundary_space_fixtures_for_all_four_fields(self):
        for label, (key, n) in self.LIMITS.items():
            for astral in (False, True):
                cases = {
                    "space_at_n_minus_1": self.spaced(n, n - 1, n + 40, astral),
                    "space_at_n": self.spaced(n, n, n + 40, astral),
                    "exactly_n": ("x" if not astral else "\U00010348") * n,
                    "exactly_n_plus_1": ("y" if not astral else "\U00010348") * (n + 1),
                    "short": "short value",
                }
                for name, v in cases.items():
                    with self.subTest(field=label, case=name, astral=astral):
                        v = routing.redact(routing.flatten(v))
                        sent = client(v, n)
                        self.assertLessEqual(len(sent), n + 1)
                        got = routing.fields(card(**{key: sent}))[label]
                        self.assertEqual(got, v[:n])
                        if name == "space_at_n_minus_1":
                            self.assertTrue(got.endswith(" "))
                            self.assertEqual(len(got), n)

    def test_client_values_never_hit_the_wire_ceiling(self):
        sent = {k: client("word " * 3000, n) for k, n in self.LIMITS.values()}
        self.assertLessEqual(sum(map(len, sent.values())), 864)
        routing.validate([{"id": "a", "doc": "d", "card": {"type": "library", **sent}}], 0)

    def test_scope_over_120_is_cut_before_render(self):
        scope = "runbook/" + "/".join(["segment"] * 30)
        self.assertGreater(len(scope), 120)
        f = routing.fields(card(scope=client(scope, 120)))
        self.assertEqual(f["SCOPE"], scope[:120])
        self.assertEqual(list(f), ["TYPE", "TITLE", "SCOPE", "APPLIES", "MATCHED"])

    def test_whitespace_divergent_fields_are_flattened(self):
        f = routing.fields(card(title="  A\t\tB \n C ", applies="x\u3000\u3000y\u00a0z", matched="\r\nm  n\t"))
        self.assertEqual((f["TITLE"], f["APPLIES"], f["MATCHED"]), ("A B C", "x y z", "m n"))

    def test_render_shape(self):
        f = {"TYPE": "library", "TITLE": "T", "SCOPE": "library", "APPLIES": "A", "MATCHED": "M"}
        self.assertEqual(routing.render(f),
                         "<card>\nTYPE: library\nTITLE: T\nSCOPE: library\nAPPLIES: A\nMATCHED: M\n</card>\n")


# ---- shrink and the B.3 oracle --------------------------------------------------------------------------

def b3_card(f, n):
    """B.3 routing_card.card() shrink loop (routing_card.py:208-216), with B.3's render, as an oracle."""
    def render(fields):
        return "<card>\n" + "".join(k + ": " + val + "\n" for k, val in fields.items()) + "</card>\n"
    fields = dict(f)
    while True:
        s = render(fields)
        if n("\n<Document>: " + s) + n(qwen.ASSISTANT) <= 90:
            return s
        k = max((k for k in fields if k != "TYPE"), key=lambda k: n(fields[k]))
        if not fields[k]:
            raise ValueError("card envelope exceeds cap")
        fields[k] = fields[k][: int(0.78 * len(fields[k]))]


class ShrinkTest(unittest.TestCase):
    def test_matches_b3_shrink_on_random_cards(self):
        sc = TokScorer()
        rng = random.Random(3)
        vocab = ["deploy", "the", "service", "on", "bestia", "-", "/", "Łódź", "\U0001F680", "x" * 9, ",", "rollback"]
        capped = 0
        for _ in range(400):
            c = card(**{k: " ".join(rng.choice(vocab) for _ in range(rng.randint(0, n // 3)))
                        for k, n in (("title", 140), ("scope", 60), ("applies", 360), ("matched", 240))})
            f = routing.fields(c)
            text, was_capped = routing.shrink(f, sc.count, len(sc.suf))
            self.assertEqual(text, b3_card(f, lambda s: len(words(s))))
            self.assertLessEqual(len(sc.doc(text)), routing.WRAPPED_CAP)
            self.assertEqual(was_capped, text != routing.render(f))
            capped += was_capped
        self.assertGreater(capped, 50)

    def test_tie_takes_the_first_field(self):
        counted = []
        f = {"TYPE": "library", "TITLE": "a b", "SCOPE": "c d", "APPLIES": "e f", "MATCHED": "g h"}
        sizes = iter([100, 10])

        def count(s):
            counted.append(s)
            if s.startswith("\n<Document>: "):
                return next(sizes)
            return 3
        text, capped = routing.shrink(f, count, 0)
        self.assertTrue(capped)
        self.assertIn("TITLE: a \n", text)  # int(0.78 * 3) == 2 code points, trailing space kept as in B.3
        self.assertIn("SCOPE: c d\n", text)

    def test_card_envelope_when_labels_alone_exceed_the_cap(self):
        sc = TokScorer(enc=chars)  # one token per code point: the labels alone exceed 90
        with self.assertRaises(routing.Rejected) as ctx:
            routing.build_card(4, {"id": "library/x.md", "doc": "x", "card": card(type="library")}, sc)
        self.assertEqual(ctx.exception.body["error"], "card_envelope")
        self.assertEqual((ctx.exception.body["entry"], ctx.exception.body["index"]), ("library/x.md", 4))


# ---- wire validation ------------------------------------------------------------------------------------

class CountingEnc:
    def __init__(self, enc=words):
        self.enc, self.calls = enc, 0

    def __call__(self, s):
        self.calls += 1
        return self.enc(s)


class ServerMixin:
    def start(self, scorer, variant=None):
        variant = variant or service.Variant("v1", {"threshold": 0.5, "instruction": "Judge the entry."})
        server = service.make_server("127.0.0.1", 0, variant, scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    @staticmethod
    def raw_post(url, body, timeout=10):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(url + "/score", data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def post(self, url, body, timeout=10):
        status, raw = self.raw_post(url, body, timeout)
        return status, json.loads(raw)


class ValidationTest(ServerMixin, unittest.TestCase):
    def setUp(self):
        self.enc = CountingEnc()
        self.scorer = TokScorer(enc=self.enc)
        self.url = self.start(self.scorer)
        acquire = service._PriorityGate.acquire
        self.acquired = []

        def spy(gate, *a, **kw):
            self.acquired.append(1)
            return acquire(gate, *a, **kw)
        patcher = mock.patch.object(service._PriorityGate, "acquire", spy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def rejected(self, entries, code="card_invalid", entry=None, tokenized=False, **kw):
        before = (len(self.scorer.calls), len(self.acquired), self.enc.calls)
        status, out = self.post(self.url, request(entries, **kw))
        self.assertEqual(status, 400, out)
        self.assertEqual(out["error"], code, out)
        if entry is not None:
            self.assertEqual(out["entry"], entry, out)
        self.assertEqual(len(self.scorer.calls), before[0], "scored")
        self.assertEqual(len(self.acquired), before[1], "reached the gate")
        if not tokenized:
            self.assertEqual(self.enc.calls, before[2], "tokenized before validation")
        return out

    def test_accepts_a_valid_request(self):
        status, out = self.post(self.url, request(PINNED + [knowledge(1), knowledge(2)]))
        self.assertEqual(status, 200, out)
        self.assertTrue(out["card_v1"])
        self.assertEqual(out["scored_ids"], [e["id"] for e in PINNED] + ["runbook/k1.md", "runbook/k2.md"])

    BAD_TOP_K = (None, False, True, 1, 16, -1, 0.0, "0", [0])

    def test_prefilter_top_k_is_the_literal_integer_0(self):
        k = PINNED + [knowledge(1)]
        for top_k in self.BAD_TOP_K:
            with self.subTest(top_k=top_k):
                out = self.rejected(k, prefilter_top_k=top_k)
                self.assertIn("prefilter_top_k", out["reason"])
                self.assertEqual((out["entry"], out["index"]), (None, None))
        body = request(k)
        del body["prefilter_top_k"]
        before = (len(self.acquired), self.enc.calls)
        status, out = self.post(self.url, body)
        self.assertEqual((status, out["error"]), (400, "card_invalid"))
        self.assertIn("prefilter_top_k", out["reason"])
        self.assertEqual((len(self.acquired), self.enc.calls), before)
        status, out = self.post(self.url, request(k, prefilter_top_k=0))
        self.assertEqual(status, 200, out)

    def test_validate_refuses_null_omitted_and_bool_directly(self):
        k = PINNED + [knowledge(1)]
        for top_k in self.BAD_TOP_K:
            with self.subTest(top_k=top_k), self.assertRaises(routing.Rejected) as ctx:
                routing.validate(k, top_k)
            self.assertEqual(ctx.exception.body["error"], "card_invalid")
        with self.assertRaises(routing.Rejected):
            routing.validate(k)  # omitted
        self.assertIsNone(routing.validate(k, 0))

    def test_legacy_null_still_means_0(self):
        legacy = {"items": [["user", "x"]], "entries": [{"id": f"e{i}", "doc": f"E{i}: z"} for i in range(30)],
                  "prefilter_top_k": None}
        status, out = self.post(self.url, legacy)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["entries_scored"], 30)
        self.assertNotIn("card_v1", out)

    def test_64_cards_pass_and_65_are_refused(self):
        sixty_four = [knowledge(i) for i in range(64)]
        status, out = self.post(self.url, request(sixty_four))
        self.assertEqual(status, 200, out)
        self.assertEqual(out["cards_admitted"], 64)
        routing.validate(sixty_four, 0)
        sixty_five = [knowledge(i) for i in range(65)]
        out = self.rejected(sixty_five, entry="runbook/k64.md")
        self.assertEqual(out["index"], 64)
        with self.assertRaises(routing.Rejected) as ctx:
            routing.validate(sixty_five, 0)
        self.assertEqual((ctx.exception.body["entry"], ctx.exception.body["index"]), ("runbook/k64.md", 64))
        out = self.rejected(PINNED + sixty_five, entry="runbook/k64.md")  # pins do not count
        self.assertEqual(out["index"], 67)

    def test_entry_shape_rules(self):
        self.rejected([{**PINNED[0], "card": card()}], entry=PINNED[0]["id"])
        self.rejected([{**PINNED[0], "card": None}], entry=PINNED[0]["id"])
        self.rejected(PINNED[:1] + [knowledge(1), {"id": "plain", "doc": "Plain: x"}], entry="plain")
        self.rejected([knowledge(1), {"id": "nul", "doc": "x", "card": None}], entry="nul")
        bad_cards = {
            "missing_key": {k: v for k, v in card().items() if k != "matched"},
            "extra_key": {**card(), "body": "x"},
            "not_text": {**card(), "title": 5},
            "type": card(type="procedure"),
            "type_case": card(type="Library"),
            "list": ["type", "title"],
        }
        for name, c in bad_cards.items():
            with self.subTest(case=name):
                self.rejected([{"id": "k", "doc": "K: x", "card": c}], entry="k")

    def test_ceilings(self):
        for key in ("title", "scope", "applies", "matched"):
            with self.subTest(field=key):
                self.rejected([{"id": "k", "doc": "d", "card": card(**{key: "x" * 2001})}], entry="k")
                status, _ = self.post(self.url, request([{"id": "k", "doc": "d", "card": card(**{key: "x " * 1000})}]))
                self.assertEqual(status, 200)
        over = card(title="t" * 2000, scope="s" * 1000, applies="a" * 1000, matched="m")
        self.rejected([{"id": "k", "doc": "d", "card": over}], entry="k")
        at = card(title="t" * 2000, scope="s" * 1000, applies="a" * 999, matched="m")
        status, _ = self.post(self.url, request([{"id": "k", "doc": "d", "card": at}]))
        self.assertEqual(status, 200)
        status, out = self.post(self.url, request([{"id": "k", "doc": "d" * 4000, "card": card()}]))
        self.assertEqual(status, 200, out)

    def test_legacy_entry_rules_name_the_entry(self):
        k1, k2 = knowledge(1), knowledge(2)
        cases = {
            "oversized knowledge doc": (PINNED + [k1, dict(k2, doc="d" * 4001)], "runbook/k2.md", 4, "doc"),
            "oversized pinned doc": ([PINNED[0], dict(PINNED[1], doc="p" * 4001), PINNED[2], k1],
                                     PINNED[1]["id"], 1, "doc"),
            "malformed pinned": (PINNED + [k1, dict(k2, pinned="yes")], "runbook/k2.md", 4, "pinned"),
            "null pinned": ([dict(PINNED[0], pinned=None)] + [k1], PINNED[0]["id"], 0, "pinned"),
            "integer pinned": (PINNED + [dict(k1, pinned=1)], "runbook/k1.md", 3, "pinned"),
            "missing doc": ([k1, {"id": "runbook/nodoc.md", "card": card()}], "runbook/nodoc.md", 1, "doc"),
            "empty doc": ([k1, dict(k2, doc="")], "runbook/k2.md", 1, "doc"),
            "non-text doc": ([k1, dict(k2, doc=5)], "runbook/k2.md", 1, "doc"),
            "missing id": ([k1, {"doc": "D: x", "card": card()}], None, 1, "id"),
            "non-text id": ([k1, {"id": 7, "doc": "D: x", "card": card()}], None, 1, "id"),
            "non-text pinned id": (PINNED[:1] + [{"id": None, "doc": "P: x", "pinned": True}, k1], None, 1, "id"),
            "non-object entry": ([k1, "runbook/k2.md"], None, 1, None),
        }
        for name, (entries, entry, index, field) in cases.items():
            with self.subTest(case=name):
                out = self.rejected(entries)
                self.assertEqual((out["entry"], out["index"], out.get("field")), (entry, index, field), out)
                with self.assertRaises(routing.Rejected) as ctx:
                    routing.validate(entries, 0)
                self.assertEqual(ctx.exception.body, out)

    def test_code_points_in_every_card_field_and_every_doc(self):
        bad = ["\x00", "\x08", "\x0b", "\x0c", "\x1c", "\x1f", "\x7f", "\x85", "\x9f", "\ud800", "\udfff",
               "\u2028", "\u2029"]
        for ch in bad:
            for key in ("type", "title", "scope", "applies", "matched"):
                with self.subTest(ch=hex(ord(ch)), field=key):
                    c = card(**{key: "ok" + ch + "ok"}) if key != "type" else {**card(), "type": "runbook" + ch}
                    self.rejected(PINNED + [{"id": "k", "doc": "K: x", "card": c}], entry="k")
            with self.subTest(ch=hex(ord(ch)), field="card doc"):
                self.rejected(PINNED + [{"id": "k", "doc": "K" + ch, "card": card()}], entry="k")
            with self.subTest(ch=hex(ord(ch)), field="pinned doc"):
                pinned = [dict(PINNED[0], doc="Procedure: when" + ch)] + PINNED[1:]
                self.rejected(pinned + [knowledge(1)], entry=PINNED[0]["id"])
        status, out = self.post(self.url, request(PINNED + [knowledge(1, title="a\tb\nc\rd")]))
        self.assertEqual(status, 200, out)

    def test_lone_surrogate_from_a_json_escape(self):
        raw = json.dumps(request([knowledge(1, applies="x")])).replace('"applies": "x"', '"applies": "\\ud83d"')
        status, body = self.raw_post(self.url, raw.encode())
        out = json.loads(body)
        self.assertEqual((status, out["error"], out["field"]), (400, "card_invalid", "applies"))

    def test_disallowed_set_is_exactly_cc_cs_and_line_separators(self):
        for cp in range(0x110000):
            ch = chr(cp)
            want = (unicodedata.category(ch) in ("Cc", "Cs") and ch not in "\t\n\r") or ch in "\u2028\u2029"
            if (routing.disallowed_at(ch) is not None) != want:
                self.fail(hex(cp))

    def test_duplicate_ids_are_rejected_before_tokenization(self):
        k1, k2 = knowledge(1), knowledge(2)
        self.rejected([k1, dict(k2, id=k1["id"])], code="duplicate_id", entry=k1["id"])
        self.rejected(PINNED + [dict(k1, id=PINNED[1]["id"])], code="duplicate_id", entry=PINNED[1]["id"])
        self.rejected(PINNED + [dict(PINNED[0])] + [k1], code="duplicate_id", entry=PINNED[0]["id"])

    def test_duplicate_id_at_the_admission_boundary(self):
        # The second copy sits past the admission boundary, where it would never be scored: still a 400.
        long = [{"id": f"agentsmd-big{i}", "doc": "x " * 1999, "pinned": True} for i in range(3)]
        cards = [knowledge(i, applies="word " * 70) for i in range(64)]
        cards[-1] = dict(cards[-1], id=cards[0]["id"])
        self.rejected(long + cards, code="duplicate_id", entry=cards[0]["id"])
        cards[-1] = dict(cards[-1], id="runbook/unique.md")
        status, out = self.post(self.url, request(long + cards))
        self.assertEqual(status, 200, out)

    def test_legacy_duplicates_keep_legacy_behavior(self):
        legacy = {"items": [["user", "x"]], "entries": [{"id": "a", "doc": "A: x"}, {"id": "a", "doc": "A: y"}]}
        status, out = self.post(self.url, legacy)
        self.assertEqual(status, 200)
        self.assertNotIn("card_v1", out)

    def test_card_envelope_is_one_whole_request_400(self):
        scorer = TokScorer(enc=chars)
        url = self.start(scorer)
        status, out = self.post(url, request(PINNED + [knowledge(1), knowledge(2)]))
        self.assertEqual((status, out["error"], out["entry"]), (400, "card_envelope", "runbook/k1.md"))
        self.assertEqual(scorer.calls, [])
        self.assertEqual(self.acquired, [])

    def test_fixed_pack_oversize_before_the_gate(self):
        # 7 pinned docs of about 2,000 word tokens each overflow 12,288 even with zero knowledge cards.
        big = [{"id": f"agentsmd-big{i}", "doc": "x " * 1999, "pinned": True} for i in range(7)]
        counted = []
        real_count = self.scorer.count
        self.scorer.count = lambda t: counted.append(t) or real_count(t)
        out = self.rejected(big + [knowledge(1), knowledge(2, applies="long " * 300)], code="fixed_pack_oversize",
                            tokenized=True)
        self.assertGreater(out["prefix_tokens"] + out["pinned_tokens"], 12288)
        self.assertEqual(out["prefix_tokens"], len(self.scorer.prefix(
            service.W.window([("user", "Open the PR and deploy")]))[0]))
        # Checked before any knowledge card was built, shrunk or cached.
        self.assertEqual(counted, [])
        self.assertEqual(set(self.scorer._docs._items), {e["doc"] for e in big})

    def test_callable_scorer_refuses_cards_and_serves_legacy(self):
        calls = []

        def fn(text, docs):
            calls.append(docs)
            return [0.1] * len(docs), {"window_tokens": 1, "window_cut": False}
        url = self.start(fn)
        status, out = self.post(url, request([knowledge(1)]))
        self.assertEqual((status, out), (501, {"error": "card_unsupported"}))
        status, out = self.post(url, {"items": [["user", "x"]], "entries": [{"id": "a", "doc": "A: x"}]})
        self.assertEqual(status, 200)
        self.assertEqual(calls, [["A: x"]])


# ---- admission and the reply ----------------------------------------------------------------------------

class AdmissionTest(ServerMixin, unittest.TestCase):
    def test_reply_fields_and_prefix_reuse(self):
        scorer = TokScorer()
        prefix_calls = []
        real_prefix = scorer.prefix
        scorer.prefix = lambda w: prefix_calls.append(w) or real_prefix(w)
        url = self.start(scorer)
        entries = PINNED + [knowledge(1, applies="long " * 200), knowledge(2)]
        status, out = self.post(url, request(entries))
        self.assertEqual(status, 200, out)
        [(window, docs, pre, doc_tokens)] = scorer.calls
        self.assertEqual(prefix_calls, [window])
        self.assertIsNotNone(pre)
        # The in-gate packer reads the planned token lists, not the doc cache.
        self.assertEqual(doc_tokens, [words(routing.DOCUMENT + d) + scorer.suf for d in docs])
        self.assertEqual(scorer.forwards, [(docs, doc_tokens)])
        self.assertEqual(out["window_tokens"], len(pre[0]) - len(scorer.pre) - len(scorer.head))
        self.assertEqual(out["sequences"], 1)
        self.assertEqual((out["cards_admitted"], out["cards_capped"]), (2, 1))
        import hashlib
        self.assertEqual(out["instruction_sha"], hashlib.sha256(b"Judge the entry.").hexdigest())
        fixed = len(pre[0]) + sum(len(scorer.doc(e["doc"])) for e in PINNED)
        self.assertEqual(out["pack_tokens"], fixed + sum(m["wrapped_tokens"] for m in out["card_meta"].values()))
        for d, e in zip(docs[3:], entries[3:]):
            meta = out["card_meta"][e["id"]]
            self.assertEqual(meta["card_hash"], hashlib.sha256(d.encode()).hexdigest())
            self.assertEqual(meta["wrapped_tokens"], len(scorer.doc(d)))
            self.assertTrue(d.startswith("<card>\nTYPE: runbook\nTITLE: Doc "))
        self.assertEqual(docs[:3], [e["doc"] for e in PINNED])
        keys = list(out)
        self.assertEqual(keys[-6:], ["card_v1", "pack_tokens", "cards_admitted", "cards_capped", "instruction_sha",
                                     "card_meta"])

    def test_non_admitted_cards_are_absent_from_scored_ids(self):
        scorer = TokScorer()
        url = self.start(scorer)
        big = [{"id": f"agentsmd-big{i}", "doc": "x " * 1950, "pinned": True} for i in range(3)]
        cards = [knowledge(i, applies="word " * 70) for i in range(40)]
        status, out = self.post(url, request(big + cards))
        self.assertEqual(status, 200, out)
        admitted = out["cards_admitted"]
        self.assertLess(admitted, 40)
        self.assertGreater(admitted, 0)
        self.assertEqual(out["scored_ids"], [e["id"] for e in big] + [c["id"] for c in cards[:admitted]])
        self.assertLessEqual(out["pack_tokens"], 12288)
        self.assertGreater(out["pack_tokens"] + out["card_meta"][cards[admitted]["id"]]["wrapped_tokens"], 12288)
        self.assertEqual(out["sequences"], 1)
        self.assertEqual(len(out["card_meta"]), 40)
        for c in cards[admitted:]:
            self.assertLess(out["scores"][c["id"]], out["threshold"])

    def test_fuzzed_admission_never_exceeds_one_sequence(self):
        rng = random.Random(12288)
        for trial in range(60):
            instruction = "judge " * rng.randint(1, 3000)
            scorer = TokScorer(instruction=instruction)
            pinned = [{"id": f"agentsmd-{i}", "doc": "step " * rng.randint(1, 800), "pinned": True}
                      for i in range(rng.randint(0, 13))]
            cards = [knowledge(i, applies="w " * rng.randint(0, 1000), matched="m " * rng.randint(0, 900))
                     for i in range(rng.randint(1, 64))]
            window = "user says " * rng.randint(1, 4000)
            entries = pinned + cards
            routing.validate(entries, 0)
            try:
                plan = routing.plan(entries, window, scorer)
            except routing.Rejected as exc:
                self.assertEqual(exc.body["error"], "fixed_pack_oversize")
                self.assertGreater(exc.body["prefix_tokens"] + exc.body["pinned_tokens"], 12288)
                continue
            sizes = [len(scorer.doc(d)) for d in plan.docs]
            self.assertEqual(plan.pack_tokens, len(plan.pre[0]) + sum(sizes))
            self.assertLessEqual(plan.pack_tokens, 12288, trial)
            n = len(plan.admitted)
            self.assertEqual([c.index for c in plan.admitted], [len(pinned) + i for i in range(n)])
            if n < len(cards):
                self.assertGreater(plan.pack_tokens + plan.cards[n].wrapped_tokens, 12288)
            self.assertTrue(all(c.wrapped_tokens <= 90 for c in plan.cards))
            self.assertEqual([len(t) for t in plan.doc_tokens], sizes)
            _, info = scorer.score(window, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
            self.assertEqual(info["sequences"], 1 if plan.docs else 0)

    def test_45_entry_worst_case_is_one_sequence(self):
        scorer = TokScorer()
        window = "word " * 9000  # cut to the newest 6,144 tokens
        pinned = [{"id": f"agentsmd-{i}", "doc": "procedure " * 80, "pinned": True} for i in range(13)]
        cards = [knowledge(i, title="t " * 70, scope="runbook/" + "s" * 112, applies="a " * 180,
                           matched="m " * 120) for i in range(32)]
        plan = routing.plan(pinned + cards, window, scorer)
        self.assertTrue(plan.pre[1])
        self.assertEqual(len(plan.docs), 45)
        self.assertEqual(len(plan.admitted), 32)
        self.assertTrue(all(c.wrapped_tokens <= 90 and c.capped for c in plan.cards))
        _, info = scorer.score(window, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
        self.assertEqual(info["sequences"], 1)


class StubScorer:
    """Exact sizes for admission arithmetic: ``#n#`` in a pinned doc or a card TITLE is n tokens.

    ``count`` of a wrapped card is 91 (over the cap) while its APPLIES line is over 10 code points, else 1.
    """
    suf = []

    def __init__(self, prefix_len):
        self.prefix_len = prefix_len
        self.encoded = []

    def prefix(self, window):
        return [0] * self.prefix_len, False

    def doc(self, text):
        self.encoded.append(text)
        return [7] * int(re.search(r"#(\d+)#", text)[1])

    def count(self, text):
        if text.startswith(routing.DOCUMENT):
            return 91 if len(re.search(r"APPLIES: (.*)\n", text)[1]) > 10 else 1
        return len(text)


def sized(i, n, capped=False):
    return {"id": f"runbook/s{i}.md", "doc": "S: x",
            "card": card(title=f"#{n}#", scope="s", applies="x" * 30 if capped else "short", matched="m")}


def pin(i, n):
    return {"id": f"agentsmd-s{i}", "doc": f"#{n}#", "pinned": True}


class AdmissionArithmeticTest(unittest.TestCase):
    """Mutation guards: each would survive a plausible one-token or one-word change to plan()."""

    def plan(self, prefix_len, entries):
        routing.validate(entries, 0)
        return routing.plan(entries, "w", StubScorer(prefix_len))

    def test_no_skip_ahead(self):
        p = self.plan(12232, [sized(1, 84), sized(2, 55)])
        self.assertEqual(p.fixed, 12232)
        self.assertEqual([c.wrapped_tokens for c in p.cards], [84, 55])
        self.assertEqual(p.admitted, [])  # 12,232 + 55 fits, but card 2 never skips past card 1
        self.assertEqual((p.selected, p.docs, p.doc_tokens, p.pack_tokens), ([], [], [], 12232))
        self.assertEqual(p.reply_fields(None)["cards_admitted"], 0)

    def test_fixed_boundary_is_inclusive(self):
        for prefix_len, pins in ((12288, []), (12000, [pin(0, 288)]), (11000, [pin(0, 1000), pin(1, 288)])):
            with self.subTest(prefix=prefix_len):
                p = self.plan(prefix_len, pins + [sized(1, 1)])
                self.assertEqual((p.fixed, p.pack_tokens, len(p.admitted)), (12288, 12288, 0))
                self.assertEqual(p.selected, list(range(len(pins))))
        for prefix_len, pins in ((12289, []), (12000, [pin(0, 289)])):
            with self.subTest(prefix=prefix_len):
                scorer = StubScorer(prefix_len)
                with self.assertRaises(routing.Rejected) as ctx:
                    routing.plan(pins + [sized(1, 1)], "w", scorer)
                body = ctx.exception.body
                self.assertEqual(body["error"], "fixed_pack_oversize")
                self.assertEqual(body["prefix_tokens"] + body["pinned_tokens"], 12289)
                self.assertFalse([t for t in scorer.encoded if t.startswith("<card>")], "a card was built")

    def test_card_boundary_is_inclusive(self):
        p = self.plan(12200, [sized(1, 88)])
        self.assertEqual((len(p.admitted), p.pack_tokens), (1, 12288))
        p = self.plan(12200, [sized(1, 89)])
        self.assertEqual((len(p.admitted), p.pack_tokens), (0, 12200))
        p = self.plan(12100, [pin(0, 100), sized(1, 40), sized(2, 48), sized(3, 1)])
        self.assertEqual(([c.wrapped_tokens for c in p.admitted], p.pack_tokens), ([40, 48], 12288))

    def test_cards_capped_counts_admitted_cards_only(self):
        p = self.plan(12288 - 90, [sized(1, 50, capped=True), sized(2, 40), sized(3, 30, capped=True)])
        self.assertEqual([c.capped for c in p.cards], [True, False, True])
        self.assertEqual([c.wrapped_tokens for c in p.admitted], [50, 40])
        reply = p.reply_fields(None)
        self.assertEqual((reply["cards_admitted"], reply["cards_capped"]), (2, 1))
        self.assertEqual(set(reply["card_meta"]), {"runbook/s1.md", "runbook/s2.md", "runbook/s3.md"})

    def test_doc_tokens_are_the_planned_lists(self):
        scorer = StubScorer(100)
        entries = [pin(0, 5), sized(1, 3), pin(1, 4)]
        p = routing.plan(entries, "w", scorer)
        self.assertEqual(p.selected, [0, 1, 2])
        self.assertEqual([len(t) for t in p.doc_tokens], [5, 3, 4])
        self.assertIs(p.doc_tokens[1], p.admitted[0].tokens)
        self.assertEqual(p.docs[0], "#5#")


class CachePressureTest(unittest.TestCase):
    def test_eviction_between_plan_and_score_never_reencodes(self):
        scorer = TokScorer()
        self.assertEqual((qwen.MAX_DOC_CACHE, scorer._docs.max_size), (2048, 2048))
        inserts = collections.Counter()
        real = scorer._docs.get_or_encode

        def get_or_encode(text, encode):
            def tracked(t):
                inserts[t] += 1
                return encode(t)
            return real(text, tracked)
        scorer._docs.get_or_encode = get_or_encode
        window = "Open the PR and deploy"
        first = routing.plan([knowledge(1)], window, scorer)
        card1 = first.cards[0].text
        self.assertEqual(inserts[card1], 1)
        for r in range(32):
            routing.plan([knowledge(1000 + 64 * r + j) for j in range(64)], window, scorer)
        self.assertNotIn(card1, scorer._docs, "2,048 later cards should have evicted card 1")
        self.assertEqual(len(scorer._docs), 2048)
        real_doc = scorer.doc
        scorer.doc = mock.Mock(side_effect=AssertionError("scorer.doc called in the gate"))
        _, info = scorer.score(window, first.docs, pre=first.pre, doc_tokens=first.doc_tokens)
        self.assertEqual(info["sequences"], 1)
        self.assertEqual(inserts[card1], 1)
        self.assertNotIn(card1, scorer._docs)
        self.assertEqual(scorer.forwards[-1], ([card1], first.doc_tokens))
        self.assertIs(scorer.forwards[-1][1][0], first.cards[0].tokens)
        # Control: the legacy path (no doc_tokens) would encode and insert card 1 again.
        scorer.doc = real_doc
        scorer.score(window, first.docs, pre=first.pre)
        self.assertEqual(inserts[card1], 2)


class ZeroAdmittedTest(ServerMixin, unittest.TestCase):
    def test_card_only_request_with_nothing_admitted(self):
        window = service.W.window([("user", "Open the PR and deploy")])
        for k in range(6000, 6200):
            scorer = TokScorer(instruction="judge " * k)
            room = 12288 - len(scorer.prefix(window)[0])
            if 0 <= room < 20:
                break
        else:
            self.fail("no instruction length leaves under 20 tokens")
        url = self.start(scorer, service.Variant("v1", {"threshold": 0.5}))
        entries = [knowledge(1), knowledge(2)]
        status, out = self.post(url, request(entries))
        self.assertEqual(status, 200, out)
        self.assertEqual((out["sequences"], out["entries_scored"], out["scored_ids"]), (0, 0, []))
        self.assertEqual((out["cards_admitted"], out["cards_capped"]), (0, 0))
        self.assertEqual(set(out["card_meta"]), {e["id"] for e in entries})
        self.assertEqual(out["pack_tokens"], 12288 - room)
        self.assertTrue(all(v < out["threshold"] for v in out["scores"].values()))
        self.assertEqual(scorer.forwards, [])  # no forward pass


# ---- tokenizer locking ----------------------------------------------------------------------------------

class ProbeLock:
    """A non-reentrant lock that records per-thread depth: a nested acquisition fails instead of deadlocking."""

    def __init__(self):
        self._lock = threading.Lock()
        self._local = threading.local()
        self.max_depth = 0
        self.errors = []

    def __enter__(self):
        depth = getattr(self._local, "depth", 0) + 1
        self.max_depth = max(self.max_depth, depth)
        if depth > 1:
            self.errors.append("nested acquisition")
            raise RuntimeError("nested _tok_lock acquisition")
        if not self._lock.acquire(timeout=10):
            self.errors.append("timeout")
            raise RuntimeError("lock timeout")
        self._local.depth = depth
        return self

    def __exit__(self, *exc):
        self._local.depth -= 1
        self._lock.release()

    def held(self):
        return getattr(self._local, "depth", 0) == 1


def guarded(test, fn, timeout=10.0):
    """Run fn in a daemon thread: a deadlock (a nested _tok_lock acquisition) fails fast instead of hanging."""
    box = {}

    def target():
        try:
            fn()
        except BaseException as exc:  # handed to the test thread below
            box["exc"] = exc
    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        test.fail(f"no return within {timeout} s: a nested _tok_lock acquisition deadlocks")
    if "exc" in box:
        raise box["exc"]


class LockTest(unittest.TestCase):
    def instrumented(self):
        scorer = TokScorer(max_doc_cache=100000)
        lock = scorer._tok_lock = ProbeLock()
        state = {"active": 0, "errors": [], "inserts": [], "in_count": threading.local()}

        def enc(s):
            if not lock.held():
                state["errors"].append("encode without the lock")
            state["active"] += 1
            if state["active"] != 1:
                state["errors"].append("concurrent encode")
            time.sleep(0)  # invite a thread switch inside the critical section
            out = words(s)
            state["active"] -= 1
            return out
        scorer.enc = enc
        cache = scorer._docs
        real = cache.get_or_encode

        def get_or_encode(text, encode):
            if getattr(state["in_count"], "on", False):
                state["errors"].append("count touched the cache")

            def tracked(t):
                state["inserts"].append(t)
                return encode(t)
            return real(text, tracked)
        cache.get_or_encode = get_or_encode
        real_count = scorer.count

        def count(text):
            state["in_count"].on = True
            try:
                return real_count(text)
            finally:
                state["in_count"].on = False
        scorer.count = count
        return scorer, lock, state

    def test_count_never_touches_the_doc_cache(self):
        def body():
            scorer = TokScorer()
            scorer.doc("cached")
            with mock.patch.object(scorer._docs, "get_or_encode", side_effect=AssertionError("cache")):
                self.assertEqual(scorer.count("a b"), 3)
            self.assertEqual(len(scorer._docs), 1)
            built = routing.build_card(0, knowledge(1, applies="x " * 300), scorer)
            self.assertTrue(built.capped)
            self.assertEqual(len(scorer._docs), 2)  # only the final card joined the cache
            self.assertIn(built.text, scorer._docs)
            self.assertEqual(built.tokens, scorer._docs._items[built.text])
        guarded(self, body)

    def test_the_guard_fails_fast_on_a_nested_acquisition(self):
        scorer = TokScorer()

        def nested_count(text):  # the regression: count takes the lock, then calls doc, which takes it again
            with scorer._tok_lock:
                return len(scorer.doc(text))
        scorer.count = nested_count
        started = time.monotonic()
        with self.assertRaises(self.failureException):
            guarded(self, lambda: routing.build_card(0, knowledge(1), scorer), timeout=0.5)
        self.assertLess(time.monotonic() - started, 5)

    def test_lock_methods_never_nest(self):
        for name in ("count", "prefix", "doc"):
            src = qwen.inspect.getsource(getattr(qwen.Scorer, name))
            self.assertEqual(src.count("self._tok_lock"), 1, name)
            for other in ("self.count(", "self.prefix(", "self.doc(", "self.enc("):
                self.assertNotIn(other, src, name)
        self.assertIn("self._enc_raw(", qwen.inspect.getsource(qwen.Scorer.doc))
        src = qwen.inspect.getsource(qwen)
        self.assertEqual(len(re.findall(r"self\.enc\(", src)), 1)  # only in _enc_raw

    def test_concurrent_shrink_prefix_and_packing(self):
        scorer, lock, state = self.instrumented()
        rng = random.Random(5)
        requests = []
        for r in range(24):
            pinned = PINNED
            cards = [knowledge(i, applies=" ".join(["cond"] * rng.randint(10, 200)),
                               matched="span " * rng.randint(0, 100)) for i in range(r % 8, r % 8 + 10)]
            requests.append(pinned + cards)
        finals, errors = set(), []

        packed = []

        def fake_packed(pre, docs, sufs=None):
            packed.append((list(docs), sufs))
            return _Scores([0.0] * len(docs))
        scorer.packed = fake_packed

        def preflight(entries, w):
            try:
                plan = routing.plan(entries, w, scorer)
                for c in plan.cards:
                    finals.add(c.text)
                # In-gate packing against concurrent pre-gate work: the planned token lists, no encode.
                _, info = qwen.Scorer.score(scorer, w, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
                if info["sequences"] != 1:
                    errors.append("sequences")
                scorer.prefix(w)
            except Exception as exc:
                errors.append(repr(exc))

        threads = [threading.Thread(target=preflight, args=(e, f"window {i} " * (50 + i)))
                   for i, e in enumerate(requests * 3)]
        with mock.patch.object(qwen, "torch"):  # patched once, outside the threads
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
                self.assertFalse(t.is_alive(), "deadlock")
        self.assertEqual(len(packed), len(threads))
        self.assertTrue(all(sufs is not None for _, sufs in packed))
        self.assertEqual(errors, [])
        self.assertEqual(state["errors"], [])
        self.assertEqual(lock.errors, [])
        self.assertEqual(lock.max_depth, 1)
        inserted = state["inserts"]
        self.assertEqual(len(inserted), len(set(inserted)), "a doc was encoded into the cache twice")
        cards_inserted = {t for t in inserted if t.startswith("<card>")}
        self.assertEqual(cards_inserted, finals)
        self.assertEqual(set(inserted) - cards_inserted, {e["doc"] for e in PINNED})

    def test_concurrent_http_card_requests(self):
        scorer, lock, state = self.instrumented()
        server = service.make_server("127.0.0.1", 0, service.Variant("v1", {"threshold": 0.5}), scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/score"
        results = []

        def send(i):
            body = request(PINNED + [knowledge(j, applies="rule " * (20 * j + i)) for j in range(6)],
                           deadline_ms=30000)
            req = urllib.request.Request(url, data=json.dumps(body).encode())
            with urllib.request.urlopen(req, timeout=30) as r:
                results.append((r.status, json.loads(r.read())["sequences"]))
        threads = [threading.Thread(target=send, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(40)
        self.assertEqual(sorted(results), [(200, 1)] * 16)
        self.assertEqual((state["errors"], lock.errors, lock.max_depth), ([], [], 1))
        self.assertEqual(len(state["inserts"]), len(set(state["inserts"])))


# ---- legacy invariance ----------------------------------------------------------------------------------

def base_service():
    """service.py as deployed at f8087cb, loaded beside today's modules."""
    try:
        src = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASE}:contextmd/cue/service.py"],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    spec = importlib.util.spec_from_loader("contextmd.cue._service_base", loader=None)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "contextmd.cue"
    exec(compile(src, f"{BASE}:contextmd/cue/service.py", "exec"), module.__dict__)
    return module


class LegacyFake:
    def __init__(self):
        self.calls = []

    def __call__(self, text, docs):
        self.calls.append((text, list(docs)))
        return [round(len(d) / 10 - 1.3, 3) for d in docs], {"window_tokens": len(text) // 4, "window_cut": False,
                                                             "sequences": 1}


class LegacyInvarianceTest(ServerMixin, unittest.TestCase):
    FIXTURES = [
        {"items": [["user", "Open the PR"]], "moment": {"kind": "user_message"},
         "entries": [{"id": "a", "doc": "A: when"}, {"id": "b", "doc": "B: when it applies"}]},
        {"items": [["user", "deploy bestia"], ["asst", "ok"], ["tool", "ran"]],
         "moment": {"kind": "pre_tool", "call": "ssh bestia"},
         "entries": [{"id": f"e{i}", "doc": f"Entry {i}: deploy topic {i}", "pinned": i < 2} for i in range(40)]},
        {"items": [["user", "x"]], "entries": [{"id": f"e{i}", "doc": f"E{i}: z"} for i in range(30)],
         "prefilter_top_k": 0},
        {"items": [["user", "Zażółć gęślą jaźń \U0001F600"]], "moment": {"kind": "tool_failure", "output": "err"},
         "entries": [{"id": "a", "doc": "A: x", "extra": 1}, {"id": "a", "doc": "dup: y"}], "prefilter_top_k": 5},
        {"items": [["user", "x"]], "entries": [{"id": "a", "doc": "A: \u2028 ok \x00", "pinned": True}]},
        {"items": [], "entries": [{"id": "a", "doc": "A"}]},
        {"items": [["user", "x"]], "entries": [{"id": "a"}]},
        {"items": [["user", "x"]], "entries": [{"id": "a", "doc": "A"}], "prefilter_top_k": -1},
    ]

    def test_non_card_replies_are_byte_identical_to_f8087cb(self):
        base = base_service()
        if base is None:
            self.skipTest(f"git history with {BASE} is unavailable")
        variant = {"threshold": 0.5, "instruction": "Judge."}
        old_fake, new_fake, tok_fake, tok = LegacyFake(), LegacyFake(), LegacyFake(), TokScorer()
        tok.score = lambda text, docs, pre=None: tok_fake(text, docs)
        old = base.make_server("127.0.0.1", 0, base.Variant("v1", variant), old_fake)
        servers = [old, service.make_server("127.0.0.1", 0, service.Variant("v1", variant), new_fake),
                   service.make_server("127.0.0.1", 0, service.Variant("v1", variant), tok)]
        for s in servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        urls = [f"http://127.0.0.1:{s.server_address[1]}" for s in servers]
        with mock.patch("time.monotonic", return_value=1000.0):
            for fixture in self.FIXTURES:
                with self.subTest(fixture=json.dumps(fixture)[:60]):
                    got = [self.raw_post(u, fixture) for u in urls]
                    self.assertEqual(got[1], got[0])
                    self.assertEqual(got[2], got[0])
            for u in urls[1:]:
                with urllib.request.urlopen(u + "/health", timeout=5) as r:
                    new_health = r.read()
                with urllib.request.urlopen(urls[0] + "/health", timeout=5) as r:
                    self.assertEqual(new_health, r.read())
        self.assertEqual(old_fake.calls, new_fake.calls)
        self.assertEqual(old_fake.calls, tok_fake.calls)
        self.assertEqual(len(tok._docs), 0, "a legacy request used the tokenizer before the gate")


if __name__ == "__main__":
    unittest.main()
