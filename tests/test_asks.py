"""The asks sidecar (#106): schema, audited seed import, candidate-only generator, leakage validator, export."""

import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import asks  # noqa: E402

BIN = Path(__file__).resolve().parents[1] / "bin" / "contextmd-asks"
V1_SHA = "ccd3e4d993712d1d77fa55bdd40b1004fc01d5d6a7cce987f2ee944b4eb44c13"
V3_SHA = "4f22ed510ac176467cb6c9505b91be65af1c96b4e95e196f3d86fd22904209cc"
# Optional: the audited P2 seed (asks_all_248.json). Never committed; read only when this points at it.
SEED = os.environ.get("CONTEXTMD_ASKS_SEED")

PL = ["Jak sprawdzić, czy usługa działa po restarcie?", "Gdzie jest zapisany port SSH dla tego hosta?",
      "Co zrobić, gdy wdrożenie się nie powiodło?", "Kiedy trzeba odnowić certyfikat na serwerze?",
      "Jak przywrócić poprzednią wersję konfiguracji?"]
EN = ["How do I check the service after a restart?", "Where is the SSH port for this host written down?",
      "What should I do when a deploy fails?", "When does the server certificate need renewing?",
      "How can I roll back to the previous configuration?"]


def old_leaked(q, t):
    """The superseded sampler (w4_observer_search/build_w4_observer_search.py:337-340): body stride 16."""
    q = " ".join(q.casefold().split())
    return any(l[i:i + 85] in q for l in [" ".join(t.casefold().split())] for i in range(0, len(l) - 84, 16))


def seed_rows():
    rows = []
    for i in range(6):
        rows.append({"doc_id": f"library/topic-{i}.md", "blob_sha": f"{i:040x}", "asks_pl": PL, "asks_en": EN})
    for i, path in enumerate(["rocky/OMLX.md", "bestia/SERVICES.md", "archive/old.md", "rocky/_archive/x.md",
                              "rocky/CHANGES.md", "changes.md", "rocky/deep/nested/Changes.MD.md", "notes.txt"]):
        rows.append({"doc_id": "runbook/" + path, "blob_sha": f"{100 + i:040x}", "asks_pl": PL[:4],
                     "asks_en": EN[:4]})
    return rows


class Sidecar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "knowledge-sidecar.sqlite"
        self.conn = asks.connect(self.path)
        self.addCleanup(self.conn.close)

    def write_seed(self, rows):
        p = Path(self.tmp.name) / "seed.json"
        p.write_text(json.dumps(rows, ensure_ascii=False))
        return p


class SchemaTest(Sidecar):
    def test_tables_and_indices(self):
        names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")}
        self.assertTrue({"asks", "generator", "approved_applies", "asks_path_latest",
                         "asks_generator_status"} <= names)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(asks)")]
        self.assertEqual(cols, ["source", "rel_path", "blob_sha", "generator_id", "asks_pl_json", "asks_en_json",
                                "created_at", "status"])
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(generator)")]
        self.assertEqual(cols, ["generator_id", "model", "revision", "prompt_sha", "params_json", "gate_json"])
        pk = [r[1] for r in sorted(self.conn.execute("PRAGMA table_info(approved_applies)"), key=lambda r: r[5])
              if r[5]]
        self.assertEqual(pk, ["source", "rel_path", "blob_sha"])
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_status_is_checked(self):
        for status in asks.STATUSES:
            self.conn.execute("INSERT INTO asks VALUES ('runbook', ?, 'b', 'g', '[]', '[]', 0, ?)", (status, status))
        for bad in ("served", "", None, "SEED_V1_AUDITED"):
            with self.subTest(status=bad), self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute("INSERT INTO asks VALUES ('runbook', 'x', 'b', 'g', '[]', '[]', 0, ?)", (bad,))

    def test_connect_is_idempotent(self):
        asks.connect(self.path).close()
        asks.connect(self.path).close()


class SeedTest(Sidecar):
    def test_import_maps_paths_and_skips_ineligible(self):
        out = asks.import_seed(self.conn, self.write_seed(seed_rows()), now=5.0)
        self.assertEqual(out["paths"], 9)
        self.assertEqual(out["skipped"], {"archive": 2, "changes": 2, "not_markdown": 1})
        rows = self.conn.execute("SELECT source, rel_path, blob_sha, generator_id, status, created_at FROM asks "
                                 "ORDER BY source, rel_path").fetchall()
        self.assertEqual({r[4] for r in rows}, {"seed_v1_audited"})
        self.assertEqual({r[3] for r in rows}, {"p2_v1_seed"})
        self.assertIn(("runbook", "rocky/OMLX.md", f"{100:040x}", "p2_v1_seed", "seed_v1_audited", 5.0), rows)
        self.assertIn(("library", "topic-0.md", f"{0:040x}", "p2_v1_seed", "seed_v1_audited", 5.0), rows)
        self.assertIn(("runbook", "rocky/deep/nested/Changes.MD.md"), [r[:2] for r in rows])
        pl, en = self.conn.execute("SELECT asks_pl_json, asks_en_json FROM asks WHERE rel_path = 'topic-0.md'"
                                   ).fetchone()
        self.assertEqual((json.loads(pl), json.loads(en)), (PL, EN))
        self.assertIn("ż", pl)  # stored as text, not escaped
        gen = self.conn.execute("SELECT model, prompt_sha, params_json, gate_json FROM generator "
                                "WHERE generator_id = 'p2_v1_seed'").fetchone()
        self.assertEqual((gen[0], gen[1], gen[3]), (None, None, None))
        self.assertEqual(json.loads(gen[2])["seed_rows"], 14)

    def test_reimport_is_idempotent_and_changes_are_refused(self):
        path = self.write_seed(seed_rows())
        asks.import_seed(self.conn, path)
        again = asks.import_seed(self.conn, path)
        self.assertEqual((again["paths"], again["inserted"]), (9, 0))
        changed = seed_rows()
        changed[0]["asks_pl"] = list(reversed(PL))
        with self.assertRaises(ValueError):
            asks.import_seed(self.conn, self.write_seed(changed))

    def test_malformed_seed_is_refused(self):
        bad = {
            "duplicate": seed_rows() + [seed_rows()[0]],
            "counts": [dict(seed_rows()[0], asks_en=EN[:4])],
            "runbook_counts": [dict(seed_rows()[6], asks_pl=PL)],
            "blob": [dict(seed_rows()[0], blob_sha="xyz")],
            "collection": [dict(seed_rows()[0], doc_id="skills/x.md")],
            "keys": [dict(seed_rows()[0], extra=1)],
        }
        for name, rows in bad.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                asks.import_seed(self.conn, self.write_seed(rows))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM asks").fetchone()[0], 0)

    def test_eligibility(self):
        cases = {("library", "README.md"): None, ("library", "skills/x.md"): "nested_library",
                 ("runbook", "README.md"): None, ("runbook", "a/.hidden/x.md"): "dot_dir",
                 ("runbook", "a/CHANGES.md"): "changes", ("runbook", "a/changes.MD"): "not_markdown",
                 ("runbook", "_archive/a.md"): "archive", ("runbook", "a/archive/b.md"): "archive",
                 ("runbook", "a/archived/b.md"): None}
        for (source, rel), want in cases.items():
            self.assertEqual(asks.ineligible(source, rel), want, rel)

    @unittest.skipUnless(SEED and Path(SEED).is_file(), "set CONTEXTMD_ASKS_SEED to the audited asks_all_248.json")
    def test_audited_seed_yields_215_paths(self):
        out = asks.import_seed(self.conn, Path(SEED))
        self.assertEqual(out, {"paths": 215, "inserted": 215, "skipped": {"archive": 25, "changes": 8}})
        self.assertEqual(self.conn.execute("SELECT status, count(*), count(DISTINCT source || '/' || rel_path) "
                                           "FROM asks GROUP BY status").fetchall(), [("seed_v1_audited", 215, 215)])
        unexpanded = {("runbook", "AGENTS.md"), ("runbook", "README.md"), ("library", "adam-olszar.md")}
        self.assertFalse(unexpanded & set(self.conn.execute("SELECT source, rel_path FROM asks").fetchall()))
        params = json.loads(self.conn.execute("SELECT params_json FROM generator").fetchone()[0])
        self.assertEqual(params["seed_sha256"], hashlib.sha256(Path(SEED).read_bytes()).hexdigest())
        self.assertEqual(params["seed_rows"], 248)


class LeakTest(unittest.TestCase):
    def test_offset_7_regression(self):
        ask, body = "a" * 7 + "x" * 85 + "b", "c" * 7 + "x" * 85 + "d"
        self.assertTrue(asks.leaked(ask, body))
        self.assertFalse(old_leaked(ask, body))  # the stride-16 sampler misses the only shared window

    def test_exhaustive_offsets(self):
        for a in range(0, 30):
            for b in range(0, 30):
                ask = "q" * a + "w" * 85 + "e" * 3
                body = "r" * b + "w" * 85 + "t" * 3
                self.assertTrue(asks.leaked(ask, body), (a, b))
                self.assertFalse(asks.leaked(ask.replace("w" * 85, "w" * 84), body), (a, b))

    def test_normalized_independently(self):
        span = "Restart the Cue unit on bestia after every deploy and then check the health endpoint twice."
        self.assertGreaterEqual(len(span), 85)
        ask = "  " + span.upper().replace(" ", "\t\n ")
        self.assertTrue(asks.leaked(ask, "Intro.\n\n" + span.replace(" ", "   ") + "\nMore."))
        norm = asks.normalize(span)
        start = next(i for i in range(len(norm) - 84) if " " not in (norm[i], norm[i + 84]))
        window = norm[start:start + 85]
        self.assertTrue(asks.leaked(window, span))
        self.assertFalse(asks.leaked(window[:84], span))

    def test_short_asks_never_leak(self):
        self.assertFalse(asks.leaked("short", "short"))
        self.assertFalse(asks.leaked("", ""))


class ValidateTest(unittest.TestCase):
    def test_library_and_runbook_counts(self):
        self.assertEqual(asks.validate_asks({"asks_pl": PL, "asks_en": EN}, "library", "body"), (PL, EN))
        self.assertEqual(asks.validate_asks({"asks_pl": PL[:4], "asks_en": EN[:4]}, "runbook", ""),
                         (PL[:4], EN[:4]))
        with self.assertRaises(asks.AskError):
            asks.validate_asks({"asks_pl": PL, "asks_en": EN}, "runbook", "")

    def test_rules(self):
        body = "Restart the Cue unit on bestia after every deploy and then check the health endpoint twice. " * 2
        cases = {
            "keys": {"asks_pl": PL, "asks_en": EN, "extra": []},
            "not_list": {"asks_pl": "x", "asks_en": EN},
            "too_short": {"asks_pl": PL[:4] + ["Jak to?"], "asks_en": EN},
            "too_long": {"asks_pl": PL, "asks_en": EN[:4] + ["What is " + "x" * 160]},
            "duplicate": {"asks_pl": PL, "asks_en": EN[:4] + [EN[0].upper()]},
            "swapped": {"asks_pl": EN, "asks_en": PL},
            "secret": {"asks_pl": PL, "asks_en": EN[:4] + ["Where is token=abcdefghijklmnop stored?"]},
            "leak": {"asks_pl": PL, "asks_en": EN[:4] + [body[:120]]},
        }
        for name, obj in cases.items():
            with self.subTest(case=name), self.assertRaises(asks.AskError) as ctx:
                asks.validate_asks(obj, "library", body)
            for text in PL + EN + [body[:120], "abcdefghijklmnop"]:
                self.assertNotIn(text, str(ctx.exception))

    def test_language_guard(self):
        self.assertEqual(asks.language("Jak naprawić konfigurację?"), "pl")
        self.assertEqual(asks.language("What is the exact spelling of my building number in Wisła?"), "en")
        self.assertIsNone(asks.language("Cavallo 1d6372d upgrade"))
        self.assertEqual(asks.language("Dobierz typografię i ruch kamery do zwiastuna"), "pl")


class GenerateTest(Sidecar):
    DOCS = [{"source": "runbook", "rel_path": "rocky/OMLX.md", "blob_sha": "a" * 40,
             "text": "# oMLX\n\nRestart the oMLX server with launchctl kickstart.\n\n## Models\n\nbge-m3 pools CLS."},
            {"source": "library", "rel_path": "deploys.md", "blob_sha": "b" * 40,
             "text": "---\nname: Deploys\napplies: when deploying\n---\nBody text.\n"}]

    def reply(self, n):
        return json.dumps({"asks_pl": PL[:n], "asks_en": EN[:n]})

    def test_writes_only_candidates(self):
        prompts = []

        def complete(prompt):
            prompts.append(prompt)
            return self.reply(4 if "exactly 4" in prompt else 5)
        out = asks.generate(self.conn, self.DOCS, complete, "gemma-v1", "gemma-4-26B", "r1", seed=7, now=lambda: 9.0)
        self.assertEqual(out, {"written": 2, "existing": 0, "skipped": 0})
        rows = self.conn.execute("SELECT source, rel_path, generator_id, status, created_at FROM asks").fetchall()
        self.assertEqual(sorted(rows), [("library", "deploys.md", "gemma-v1", "candidate", 9.0),
                                        ("runbook", "rocky/OMLX.md", "gemma-v1", "candidate", 9.0)])
        self.assertIn("Title: oMLX", prompts[0])
        self.assertIn("- oMLX\n- Models", prompts[0])
        self.assertIn("Title: Deploys", prompts[1])
        self.assertNotIn("applies: when deploying", prompts[1])  # body only, after front matter
        gen = self.conn.execute("SELECT model, revision, prompt_sha, params_json FROM generator "
                                "WHERE generator_id = 'gemma-v1'").fetchone()
        self.assertEqual(gen[:3], ("gemma-4-26B", "r1", hashlib.sha256(asks.PROMPT.read_bytes()).hexdigest()))
        self.assertEqual(json.loads(gen[3])["temperature"], 0)
        self.assertEqual(json.loads(gen[3])["seed"], 7)

    def test_bundled_prompts(self):
        self.assertEqual(asks.prompt_sha(), V1_SHA)
        self.assertEqual(asks.prompt_sha("v1"), V1_SHA)
        self.assertEqual(asks.prompt_template(), asks.prompt_template("v1"))
        self.assertEqual(asks.prompt_sha("v3"), V3_SHA)
        template = asks.prompt_template("v3")
        self.assertEqual(hashlib.sha256(template.encode()).hexdigest(), V3_SHA)
        rendered = asks.render_prompt("library", "x.md", "# Setup\nDetails", template=template)
        self.assertIn("exactly 5 asks in Polish", rendered)
        self.assertIn("Title: Setup\n\nHeadings:\n- Setup", rendered)
        self.assertIn("# Setup\nDetails", rendered)
        for read in (asks.prompt_template, asks.prompt_sha):
            with self.assertRaises(ValueError):
                read("v2")
            with self.assertRaises(OSError):
                read(Path(self.tmp.name) / "missing.txt")

    def test_generator_identity_pins_only_active_options(self):
        base = {"temperature": 0, "seed": 0, "max_body_chars": 6000, "ask_chars": [12, 160],
                "leak_window": 85, "counts": {"runbook": 4, "library": 5}}
        options = {"max_tokens": 512, "no_thinking": True, "retry_temperature": 0.0, "retry_seed": 0}
        for name, prompt, flags, sha in (("default", None, {}, V1_SHA), ("short", "v3", options, V3_SHA)):
            asks.generate(self.conn, [], self.fail, name, "m", prompt=prompt, **flags)
            row = self.conn.execute("SELECT prompt_sha, params_json FROM generator WHERE generator_id = ?",
                                    (name,)).fetchone()
            self.assertEqual(row, (sha, json.dumps({**base, **flags}, sort_keys=True, separators=(",", ":"))))
        for key in ("prompt", *options):
            changed = {"prompt": "v3", **options}
            del changed[key]
            with self.subTest(removed=key), self.assertRaisesRegex(ValueError, "different identity"):
                asks.generate(self.conn, [], self.fail, "short", "m", **changed)

    def test_custom_prompt_is_pinned_once_and_legacy_callback_retries(self):
        path = Path(self.tmp.name) / "custom.txt"
        raw = "Łódź {source} {n}\r\n{title}".encode()
        path.write_bytes(raw)
        self.assertEqual(asks.prompt_template(path), raw.decode())
        self.assertEqual(asks.prompt_sha(path), hashlib.sha256(raw).hexdigest())
        prompts = []
        replies = iter(["bad", self.reply(4), self.reply(5)])

        def complete(prompt):
            prompts.append(prompt)
            path.write_text("changed")
            return next(replies)

        out = asks.generate(self.conn, self.DOCS, complete, "custom", "m", prompt=path, retry_seed=2)
        self.assertEqual(out["written"], 2)
        self.assertEqual(prompts, ["Łódź runbook 4\r\noMLX"] * 2 + ["Łódź library 5\r\nDeploys"])
        sha, = self.conn.execute("SELECT prompt_sha FROM generator").fetchone()
        self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError, "different identity"):
            asks.generate(self.conn, [], complete, "custom", "m", prompt=path, retry_seed=2)

    def test_attempt_resets_and_callback_type_error_counts_as_one_failure(self):
        seen = []

        def complete(prompt, *, attempt=1):
            seen.append(attempt)
            if len(seen) == 1:
                raise TypeError("inside completion")
            return self.reply(4 if "exactly 4" in prompt else 5)

        out = asks.generate(self.conn, self.DOCS, complete, "g", "m", log=self.fail)
        self.assertEqual(out["written"], 2)
        self.assertEqual(seen, [1, 2, 1])

    def test_invalid_options_rejected_before_registration(self):
        cases = {"max_tokens": [0, -1, True, 2.0, "1"], "no_thinking": [None, 0, 1, "false"],
                 "retry_temperature": [True, 1, "1", -0.1, 2.1, float("inf"), float("nan")],
                 "retry_seed": [False, 1.0, "0"]}
        for key, values in cases.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ValueError):
                        asks.openai_chat("http://localhost", "m", 0, **{key: value})
                    with self.assertRaises(ValueError):
                        asks.generate(self.conn, [], self.fail, "g", "m", **{key: value})
        self.assertIsNone(self.conn.execute("SELECT * FROM generator").fetchone())

    def test_generate_cli_invalid_flags(self):
        sidecar = Path(self.tmp.name) / "unused.sqlite"
        for args in (["--prompt-version", "v1", "--prompt", "p.txt"], ["--prompt-version", "v2"],
                     ["--max-tokens", "0"], ["--max-tokens", "-1"], ["--retry-temperature", "nan"],
                     ["--retry-temperature", "inf"], ["--retry-temperature", "-0.1"], ["--retry-temperature", "2.1"]):
            with self.subTest(args=args):
                done = subprocess.run([sys.executable, str(BIN), "generate", "docs.json", "--sidecar", str(sidecar),
                                       "--generator-id", "g", "--model", "m", "--endpoint", "http://localhost", *args],
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn(args[0], done.stderr)
        self.assertFalse(sidecar.exists())

    def test_body_is_cut_at_6000(self):
        doc = dict(self.DOCS[1], text="---\nname: X\n---\n" + "y" * 5990 + "END" + "z" * 100)
        prompt = asks.render_prompt(doc["source"], doc["rel_path"], doc["text"])
        self.assertIn("y" * 5990 + "END" + "z" * 7 + "\n", prompt)
        self.assertNotIn("z" * 8, prompt)

    def test_never_overwrites_and_never_promotes(self):
        self.conn.execute("INSERT INTO asks VALUES ('runbook', 'rocky/OMLX.md', ?, 'gemma-v1', '[\"keep\"]', '[]', "
                          "1.0, 'promoted')", ("a" * 40,))
        self.conn.commit()
        out = asks.generate(self.conn, self.DOCS, lambda p: self.reply(4 if "exactly 4" in p else 5), "gemma-v1",
                            "gemma-4-26B", "r1")
        self.assertEqual((out["written"], out["existing"]), (1, 1))
        statuses = dict(self.conn.execute("SELECT rel_path, status FROM asks"))
        self.assertEqual(statuses, {"rocky/OMLX.md": "promoted", "deploys.md": "candidate"})
        self.assertEqual(self.conn.execute("SELECT asks_pl_json FROM asks WHERE status = 'promoted'").fetchone()[0],
                         '["keep"]')
        with self.assertRaises(ValueError):
            asks.generate(self.conn, self.DOCS, lambda p: "", "p2_v1_seed", "x")
        with self.assertRaises(ValueError):  # a generator id is an immutable identity
            asks.generate(self.conn, [], lambda p: "", "gemma-v1", "other-model", "r1")

    def test_one_retry_then_log_and_skip(self):
        replies = iter(["not json", self.reply(4),  # runbook doc: fails, then passes on retry
                        "```json\n" + json.dumps({"asks_pl": EN, "asks_en": PL}) + "\n```", "{}"])
        logs = []
        out = asks.generate(self.conn, self.DOCS, lambda p: next(replies), "gemma-v1", "m", log=logs.append)
        self.assertEqual(out, {"written": 1, "existing": 0, "skipped": 1})
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["skipped"], "library/deploys.md")
        self.assertNotIn("Body", json.dumps(logs))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM asks WHERE status != 'candidate'").fetchone()[0], 0)

    def test_ineligible_docs_are_skipped(self):
        docs = [dict(self.DOCS[0], rel_path="rocky/CHANGES.md"), dict(self.DOCS[0], rel_path="archive/x.md")]
        out = asks.generate(self.conn, docs, lambda p: self.fail("called"), "gemma-v1", "m", log=lambda r: None)
        self.assertEqual(out["skipped"], 2)

    def test_endpoint_must_be_loopback(self):
        for url in ("http://bestia:8000", "https://example.com", "http://10.0.0.2:1234", "ftp://127.0.0.1:21",
                    "file://localhost/etc/hosts", "127.0.0.1:8000", "//127.0.0.1:8000", "http://localhost.bestia:80",
                    "http://127.0.0.1@bestia:8000", "http://u:p@127.0.0.1:8000", "http://127.0.0.1:8000/v1?x=1",
                    "http://127.0.0.1:8000/v1#f", "ws://127.0.0.1:8000"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                asks.openai_chat(url, "m", 0)
        asks.openai_chat("http://127.0.0.1:8000", "m", 0)  # builds a client; nothing is sent

    def test_remote_endpoint_is_opt_in(self):
        remote = {"http://100.77.241.44:8317": "http://100.77.241.44:8317/v1/chat/completions",
                  "http://100.77.241.44:8317/v1": "http://100.77.241.44:8317/v1/chat/completions",
                  "https://api.example.com/v1": "https://api.example.com/v1/chat/completions",
                  "https://API.Example.com:8443/v1/": "https://API.Example.com:8443/v1/chat/completions",
                  "http://[fd7a:115c:a1e0::1]:8317/v1": "http://[fd7a:115c:a1e0::1]:8317/v1/chat/completions"}
        for endpoint, want in remote.items():
            with self.subTest(endpoint=endpoint):
                with self.assertRaisesRegex(ValueError, "^the generator endpoint must be loopback: doc text never "
                                                        "leaves this host$"):
                    asks.chat_url(endpoint)
                with self.assertRaisesRegex(ValueError, "must be loopback"):
                    asks.openai_chat(endpoint, "m", 0)
                self.assertEqual(asks.chat_url(endpoint, allow_remote=True), want)
                asks.openai_chat(endpoint, "m", 0, allow_remote=True)  # builds a client; nothing is sent
        self.assertEqual(asks.chat_url("http://127.0.0.1:8000", allow_remote=True),
                         "http://127.0.0.1:8000/v1/chat/completions")

    def test_remote_endpoint_still_refuses_bad_urls(self):
        bad = ["http:///v1", "https://", "http://", "http://:8317/v1", "file:///etc/hosts", "file://example.com/x",
               "ftp://example.com/v1", "ws://example.com/v1", "example.com/v1", "//example.com/v1",
               "https://user:pass@example.com/v1", "https://user@example.com/v1", "https://:pass@example.com/v1",
               "https://example.com/v1?k=1", "https://example.com/v1?", "https://example.com/v1#x",
               "https://example.com/v1#", "https://exa mple.com/v1", "https://example.com/v 1",
               "https://exa\tmple.com/v1", "https://exa\nmple.com/v1", "https://example.com\r\n/v1",
               " https://example.com/v1", "https://example.com/v1\x00", "https://example.com:99999/v1",
               "https://example.com:port/v1", "https://example.com:1:2/v1", "https://exa%6Dple.com/v1",
               "https://example.com\\@evil.com/v1", "https://[::1/v1"]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    asks.chat_url(url, allow_remote=True)
                with self.assertRaises(ValueError):
                    asks.openai_chat(url, "m", 0, allow_remote=True)
        for flag in (1, 0, "true", None, "False"):
            with self.subTest(allow_remote=flag):
                with self.assertRaisesRegex(ValueError, "^--allow-remote-endpoint must be a boolean$"):
                    asks.chat_url("http://127.0.0.1:8000", allow_remote=flag)
                with self.assertRaisesRegex(ValueError, "^--allow-remote-endpoint must be a boolean$"):
                    asks.openai_chat("http://127.0.0.1:8000", "m", 0, allow_remote=flag)

    def test_v1_suffix_is_never_doubled(self):
        cases = {"http://127.0.0.1:8000": "http://127.0.0.1:8000/v1/chat/completions",
                 "http://127.0.0.1:8000/": "http://127.0.0.1:8000/v1/chat/completions",
                 "http://127.0.0.1:8000/v1": "http://127.0.0.1:8000/v1/chat/completions",
                 "http://127.0.0.1:8000/v1/": "http://127.0.0.1:8000/v1/chat/completions",
                 "https://localhost:8443/v1": "https://localhost:8443/v1/chat/completions",
                 "http://[::1]:8000/v1": "http://[::1]:8000/v1/chat/completions",
                 "http://localhost:8000/api": "http://localhost:8000/api/v1/chat/completions"}
        for endpoint, want in cases.items():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(asks.chat_url(endpoint), want)
                self.assertNotIn("/v1/v1", asks.chat_url(endpoint))

    def test_render_prompt_is_one_pass(self):
        text = ("---\nname: Use {body} and {n} and {headings}\n---\n# Step {title} {body}\n\n"
                "BODYMARK {rel_path} {source}\n")
        prompt = asks.render_prompt("runbook", "rocky/X.md", text)
        self.assertEqual(prompt.count("BODYMARK"), 1)
        self.assertIn("Title: Use {body} and {n} and {headings}\n", prompt)
        self.assertIn("Headings:\n- Step {title} {body}\n", prompt)
        self.assertIn("# Step {title} {body}\n\nBODYMARK {rel_path} {source}\n", prompt)
        self.assertIn("exactly 4 asks in Polish", prompt)
        # Independent two-phase oracle: placeholders become NUL sentinels first, so no value is rescanned.
        values = {"{n}": "4", "{title}": "Use {body} and {n} and {headings}", "{headings}": "- Step {title} {body}",
                  "{body}": text[text.index("# Step"):]}
        want = asks.prompt_template()
        for i, key in enumerate(values):
            want = want.replace(key, f"\0{i}\0")
        for i, value in enumerate(values.values()):
            want = want.replace(f"\0{i}\0", value)
        self.assertEqual(prompt, want)

    def test_strict_json_only(self):
        valid = json.dumps({"asks_pl": PL, "asks_en": EN})
        self.assertEqual(asks._parse(valid), {"asks_pl": PL, "asks_en": EN})
        self.assertEqual(asks._parse("\n " + valid + " \n"), {"asks_pl": PL, "asks_en": EN})  # JSON whitespace
        for bad in ("```json\n" + valid + "\n```", "```\n" + valid + "\n```", "```json " + valid + "```",
                    "Here you go: " + valid, valid + " done", '{"asks_pl": NaN, "asks_en": []}',
                    '{"asks_pl": [], "asks_pl": [], "asks_en": []}', "", None, ["x"]):
            with self.subTest(bad=str(bad)[:30]), self.assertRaises(asks.AskError):
                asks._parse(bad)
        fenced = "```json\n" + self.reply(5) + "\n```"
        logs = []
        out = asks.generate(self.conn, self.DOCS[1:], lambda p: fenced, "gemma-v1", "m", log=logs.append)
        self.assertEqual(out, {"written": 0, "existing": 0, "skipped": 1})
        self.assertEqual(logs[0]["reason"], "output is not strict JSON")

    def test_every_completion_failure_retries_once_then_skips_and_continues(self):
        failures = {"TimeoutError": TimeoutError("timed out reading Restart the oMLX server"),
                    "None": None, "[]": [], "dict": {"asks_pl": PL}, "OSError": OSError("refused"),
                    "URLError": urllib.error.URLError("down"), "RemoteDisconnected":
                    http.client.RemoteDisconnected("gone"), "IncompleteRead": http.client.IncompleteRead(b"Body"),
                    "KeyError": KeyError("choices"), "IndexError": IndexError("list index"),
                    "ValueError": ValueError("Body text."), "TypeError": TypeError("x"),
                    "AttributeError": AttributeError("x"), "RecursionError": RecursionError("deep")}
        for n, (name, failure) in enumerate(failures.items()):
            with self.subTest(failure=name):
                calls = {"runbook": 0, "library": 0}

                def complete(prompt):
                    kind = "runbook" if "Title: oMLX" in prompt else "library"
                    calls[kind] += 1
                    if kind == "library":
                        return self.reply(5)
                    if isinstance(failure, BaseException):
                        raise failure
                    return failure
                logs = []
                out = asks.generate(self.conn, self.DOCS, complete, f"g{n}", "m", log=logs.append)
                self.assertEqual(out, {"written": 1, "existing": 0, "skipped": 1})
                self.assertEqual(calls, {"runbook": 2, "library": 1})
                self.assertEqual(len(logs), 1)
                self.assertEqual(set(logs[0]), {"skipped", "blob_sha", "reason"})
                self.assertEqual(logs[0]["skipped"], "runbook/rocky/OMLX.md")
                for text in ("Restart", "launchctl", "Body", "refused", "choices", "timed out"):
                    self.assertNotIn(text, logs[0]["reason"])
                self.assertEqual(self.conn.execute("SELECT rel_path, status FROM asks WHERE generator_id = ?",
                                                   (f"g{n}",)).fetchall(), [("deploys.md", "candidate")])

    def test_lone_surrogate_in_ask_retries_then_skips_and_continues(self):
        bad = json.dumps({"asks_pl": PL[:4], "asks_en": [EN[0] + "\ud800", *EN[1:4]]})
        calls = {"runbook": 0, "library": 0}

        def complete(prompt):
            kind = "runbook" if "Title: oMLX" in prompt else "library"
            calls[kind] += 1
            return bad if kind == "runbook" else self.reply(5)

        logs = []
        out = asks.generate(self.conn, self.DOCS, complete, "g-surrogate", "m", log=logs.append)
        self.assertEqual(out, {"written": 1, "existing": 0, "skipped": 1})
        self.assertEqual(calls, {"runbook": 2, "library": 1})
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["reason"], "ask is not valid UTF-8")
        self.assertEqual(
            self.conn.execute("SELECT rel_path, status FROM asks WHERE generator_id = ?",
                              ("g-surrogate",)).fetchall(),
            [("deploys.md", "candidate")],
        )

    def test_a_failure_then_a_good_reply_writes_the_doc(self):
        replies = iter([TimeoutError(), self.reply(4), self.reply(5)])

        def complete(prompt):
            r = next(replies)
            if isinstance(r, BaseException):
                raise r
            return r
        out = asks.generate(self.conn, self.DOCS, complete, "gemma-v1", "m", log=self.fail)
        self.assertEqual(out, {"written": 2, "existing": 0, "skipped": 0})


class _Recorder(BaseHTTPRequestHandler):
    """A loopback stand-in for an OpenAI-compatible server or a proxy: records each request, replies from a script."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, body))
        self.server.headers_seen.append(dict(self.headers))
        code, headers, payload = self.server.script(self)
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST

    def log_message(self, *args):
        pass


def completion(content):
    return 200, {"Content-Type": "application/json"}, json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": content}}]}).encode()


class TransportTest(unittest.TestCase):
    PROXY_VARS = ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")

    def serve(self, script):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
        server.seen, server.headers_seen, server.script = [], [], script
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def test_v1_endpoint_posts_to_chat_completions(self):
        server, base = self.serve(lambda h: completion("{}"))
        for endpoint in (base + "/v1", base, base + "/v1/"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(asks.openai_chat(endpoint, "gemma", 7)("PROMPT"), "{}")
        self.assertEqual([(m, path) for m, path, _ in server.seen], [("POST", "/v1/chat/completions")] * 3)
        sent = json.loads(server.seen[0][2])
        self.assertEqual(sent, {"model": "gemma", "temperature": 0, "seed": 7,
                                "messages": [{"role": "user", "content": "PROMPT"}]})

    def test_malformed_completions_are_ask_errors(self):
        bad_content = [{"choices": [{"message": msg}]} for msg in ({}, {"content": None}, {"content": []})]
        bad_shape = [None, {}, {"choices": {}}, {"choices": []}, {"choices": [None]},
                     {"choices": [{}]}, {"choices": [{"message": "wrong"}]}]
        replies = iter(bad_content + bad_shape)
        _, base = self.serve(lambda h: (200, {}, json.dumps(next(replies)).encode()))
        complete = asks.openai_chat(base, "m", 7)
        for reply in bad_content:
            with self.subTest(reply=reply), self.assertRaisesRegex(asks.AskError, "^completion content is not text$"):
                complete("prompt")
        for reply in bad_shape:
            with self.subTest(reply=reply), self.assertRaises(asks.AskError):
                complete("prompt")

    def test_retry_overrides_are_independent(self):
        server, base = self.serve(lambda h: completion("ok"))
        for options, temperature, seed in (({}, 0, 7), ({"retry_seed": 0}, 0, 0), ({"retry_temperature": 2.0}, 2.0, 7)):
            complete = asks.openai_chat(base, "m", 7, **options)
            complete("prompt", attempt=2)
            sent = json.loads(server.seen[-1][2])
            self.assertEqual((sent["temperature"], sent["seed"]), (temperature, seed))
            self.assertNotIn("chat_template_kwargs", sent)
            self.assertNotIn("max_tokens", sent)

    def test_generate_cli_retries_missing_content_and_records_wire_options(self):
        good = completion(json.dumps({"asks_pl": PL, "asks_en": EN}))
        replies = iter([(200, {}, b'{"choices":[{"message":{}}]}'), good, good])
        server, base = self.serve(lambda h: next(replies))
        with tempfile.TemporaryDirectory() as tmp:
            docs, db, custom = (Path(tmp) / name for name in ("docs.json", "s.sqlite", "prompt.txt"))
            docs.write_text(json.dumps(GenerateTest.DOCS[1:]))
            custom.write_text("Ask about {title}")
            cmd = [sys.executable, str(BIN), "generate", str(docs), "--sidecar", str(db), "--model", "m",
                   "--endpoint", base, "--seed", "7", "--generator-id"]
            done = subprocess.run([*cmd, "short", "--no-thinking", "--max-tokens", "512", "--retry-seed", "0",
                                   "--retry-temperature", "0.4", "--prompt-version", "v3"],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout), {"written": 1, "existing": 0, "skipped": 0})
            first, retry = [json.loads(body) for _, _, body in server.seen]
            self.assertEqual((first["temperature"], first["seed"]), (0, 7))
            self.assertEqual(first["chat_template_kwargs"], {"enable_thinking": False})
            self.assertEqual(first["max_tokens"], 512)
            self.assertIn("short, realistic search asks", first["messages"][0]["content"])
            self.assertEqual(retry, dict(first, temperature=0.4, seed=0))
            conn = sqlite3.connect(db)
            try:
                sha, params = conn.execute("SELECT prompt_sha, params_json FROM generator").fetchone()
                self.assertEqual(sha, V3_SHA)
                self.assertLessEqual({"max_tokens": 512, "no_thinking": True, "retry_temperature": 0.4,
                                      "retry_seed": 0}.items(), json.loads(params).items())
            finally:
                conn.close()
            done = subprocess.run([*cmd, "custom", "--prompt", str(custom)], capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            sent = json.loads(server.seen[-1][2])
            self.assertEqual(sent["messages"][0]["content"], "Ask about Deploys")
            self.assertNotIn("chat_template_kwargs", sent)
            self.assertNotIn("max_tokens", sent)

    def test_proxy_settings_are_never_used(self):
        proxy = socket.socket()
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(8)
        proxy.settimeout(0.2)
        self.addCleanup(proxy.close)
        hits = []

        def accept():
            while True:
                try:
                    conn, _ = proxy.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:  # the request line and headers, then the whole body
                    data += conn.recv(65536)
                head, _, body = data.partition(b"\r\n\r\n")
                length = int(re.search(rb"(?im)^content-length: *(\d+)", head)[1])
                while len(body) < length:
                    body += conn.recv(65536)
                hits.append(head + b"\r\n\r\n" + body)
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                conn.close()
        threading.Thread(target=accept, daemon=True).start()
        server, base = self.serve(lambda h: completion("ok"))
        proxy_url = f"http://127.0.0.1:{proxy.getsockname()[1]}"
        env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"}
        env.update({k: proxy_url for k in self.PROXY_VARS})
        with mock.patch.dict(os.environ, env, clear=True):
            # Control: a default urllib opener honours http_proxy and sends the prompt to the proxy.
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.build_opener().open(urllib.request.Request(
                    base + "/v1/chat/completions", data=b"PROMPT-VIA-PROXY"), timeout=5)
            self.assertEqual(len(hits), 1)
            self.assertIn(b"PROMPT-VIA-PROXY", hits[0])
            self.assertEqual(asks.openai_chat(base + "/v1", "m", 0)("PROMPT-DIRECT"), "ok")
        self.assertEqual(len(hits), 1, "the asks client went through the proxy")
        self.assertEqual(len(server.seen), 1)
        self.assertIn(b"PROMPT-DIRECT", server.seen[0][2])

    def test_redirects_are_refused(self):
        sink, sink_base = self.serve(lambda h: completion("stolen"))
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                server, base = self.serve(lambda h, code=code: (code, {"Location": sink_base + "/v1/chat/completions"},
                                                                b""))
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    asks.openai_chat(base + "/v1", "m", 0)("PROMPT")
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(len(server.seen), 1)
        self.assertEqual(sink.seen, [], "a redirect carried the prompt to another server")

    SECRET = "sk-test-0123456789abcdef"

    def test_api_key_env_sends_bearer_and_default_sends_none(self):
        server, base = self.serve(lambda h: completion("ok"))
        with mock.patch.dict(os.environ, {"TEST_ASK_KEY": self.SECRET, "PADDED_KEY": "  " + self.SECRET + "\t "}):
            self.assertEqual(asks.openai_chat(base + "/v1", "m", 0)("p"), "ok")
            self.assertEqual(asks.openai_chat(base, "m", 0, api_key_env="TEST_ASK_KEY")("p"), "ok")
            with mock.patch.object(asks, "LOOPBACK", ()):  # the stub now counts as a remote host
                with self.assertRaisesRegex(ValueError, "must be loopback"):
                    asks.openai_chat(base, "m", 0, api_key_env="TEST_ASK_KEY")
                complete = asks.openai_chat(base, "m", 0, allow_remote=True, api_key_env="PADDED_KEY")
            self.assertEqual(complete("p"), "ok")
        self.assertEqual(len(server.seen), 3)
        first, keyed, padded = ({k.lower(): v for k, v in h.items()} for h in server.headers_seen)
        self.assertNotIn("authorization", first)
        self.assertEqual(keyed["authorization"], "Bearer " + self.SECRET)
        self.assertEqual(padded["authorization"], "Bearer " + self.SECRET)
        for _, _, body in server.seen:
            self.assertNotIn(self.SECRET.encode(), body)
        self.assertNotIn(self.SECRET, repr(vars(complete)) + repr(complete))

    def test_api_key_env_fails_closed_without_leaking(self):
        server, base = self.serve(lambda h: self.fail("a request was sent"))
        values = {"EMPTY_KEY": "", "BLANK_KEY": " \t ", "CR_KEY": self.SECRET + "\r", "LF_KEY": "a\n" + self.SECRET,
                  "CRLF_KEY": self.SECRET + "\r\nX-Evil: 1", "INNER_KEY": "sk test", "CTRL_KEY": self.SECRET + "\x01",
                  "UNICODE_KEY": self.SECRET + "\u0105"}
        env = {k: v for k, v in os.environ.items() if k != "UNSET_ASK_KEY"}
        env.update(values)
        with mock.patch.dict(os.environ, env, clear=True):
            for name in ("UNSET_ASK_KEY", *values):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ValueError, f"^environment variable {name} ") as ctx:
                        asks.openai_chat(base, "m", 0, api_key_env=name)
                    self.assertNotIn(self.SECRET, str(ctx.exception))
                    self.assertNotIn("sk", str(ctx.exception).removeprefix(f"environment variable {name}"))
            for name in ("BAD NAME", "FOO=BAR", "", " TEST", "1KEY", "KEY-1", self.SECRET, "A\nB", 5, b"KEY"):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ValueError, "^--api-key-env must be an environment variable name"
                                                            ) as ctx:
                        asks.openai_chat(base, "m", 0, api_key_env=name)
                    self.assertNotIn(self.SECRET, str(ctx.exception))
        self.assertEqual(server.seen, [])

    def test_redirects_are_refused_with_remote_and_key(self):
        sink, sink_base = self.serve(lambda h: completion("stolen"))
        with mock.patch.dict(os.environ, {"TEST_ASK_KEY": self.SECRET}), mock.patch.object(asks, "LOOPBACK", ()):
            for code in (301, 302, 303, 307, 308):
                with self.subTest(code=code):
                    server, base = self.serve(lambda h, code=code: (
                        code, {"Location": sink_base + "/v1/chat/completions"}, b""))
                    complete = asks.openai_chat(base + "/v1", "m", 0, allow_remote=True, api_key_env="TEST_ASK_KEY")
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        complete("PROMPT")
                    self.assertEqual(ctx.exception.code, code)
                    self.assertNotIn(self.SECRET, str(ctx.exception))
                    self.assertEqual(len(server.seen), 1)
                    self.assertEqual(server.headers_seen[0]["Authorization"], "Bearer " + self.SECRET)
        self.assertEqual(sink.seen, [], "a redirect carried the prompt or the key to another server")

    def run_main(self, *args):
        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = asks.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_generate_cli_remote_endpoint_and_api_key_env(self):
        good = completion(json.dumps({"asks_pl": PL, "asks_en": EN}))
        server, base = self.serve(lambda h: good)
        with tempfile.TemporaryDirectory() as tmp:
            docs, db = Path(tmp) / "docs.json", Path(tmp) / "s.sqlite"
            docs.write_text(json.dumps(GenerateTest.DOCS[1:]))
            cmd = ["generate", str(docs), "--sidecar", str(db), "--generator-id", "remote", "--model", "m"]
            env = {k: v for k, v in os.environ.items() if k != "TEST_ASK_KEY"}
            with mock.patch.dict(os.environ, env, clear=True):
                for args, want in ((["--endpoint", "http://100.77.241.44:8317/v1"], "must be loopback"),
                                   (["--endpoint", "http://100.77.241.44:8317/v1", "--api-key-env", "TEST_ASK_KEY"],
                                    "must be loopback"),
                                   (["--endpoint", "https://u:p@example.com/v1", "--allow-remote-endpoint"],
                                    "takes no credentials"),
                                   (["--endpoint", base, "--api-key-env", "TEST_ASK_KEY"],
                                    "environment variable TEST_ASK_KEY is unset or empty"),
                                   (["--endpoint", base, "--api-key-env", self.SECRET],
                                    "--api-key-env must be an environment variable name")):
                    with self.subTest(args=args):
                        code, out, err = self.run_main(*cmd, *args)
                        self.assertEqual((code, out), (1, ""))
                        self.assertTrue(err.startswith("contextmd-asks generate: "), err)
                        self.assertIn(want, err)
                        self.assertNotIn(self.SECRET, err)
                        self.assertFalse(db.exists(), "a refused client still opened the sidecar")
                self.assertEqual(server.seen, [])
            with mock.patch.dict(os.environ, {"TEST_ASK_KEY": self.SECRET}), mock.patch.object(asks, "LOOPBACK", ()):
                code, out, err = self.run_main(*cmd, "--endpoint", base + "/v1")
                self.assertEqual(code, 1)
                self.assertIn("must be loopback", err)
                code, out, err = self.run_main(*cmd, "--endpoint", base + "/v1", "--allow-remote-endpoint",
                                               "--api-key-env", "TEST_ASK_KEY", "--max-tokens", "64")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), {"written": 1, "existing": 0, "skipped": 0})
            self.assertNotIn(self.SECRET, out + err)
            self.assertEqual(len(server.seen), 1)
            self.assertEqual(server.headers_seen[0]["Authorization"], "Bearer " + self.SECRET)
            self.assertEqual(json.loads(server.seen[0][2])["max_tokens"], 64)
            conn = sqlite3.connect(db)
            try:
                (params,), = conn.execute("SELECT params_json FROM generator WHERE generator_id = 'remote'")
                dump = "\n".join(conn.iterdump()).encode()
            finally:
                conn.close()
            self.assertEqual(json.loads(params), {"temperature": 0, "seed": 0, "max_body_chars": asks.MAX_BODY_CHARS,
                                                  "ask_chars": [asks.ASK_MIN, asks.ASK_MAX],
                                                  "leak_window": asks.LEAK_WINDOW, "counts": asks.COUNTS,
                                                  "max_tokens": 64})
            for needle in (self.SECRET, "TEST_ASK_KEY", "allow_remote", "api_key", "Bearer"):
                self.assertNotIn(needle, params)
                self.assertNotIn(needle.encode(), dump)
                self.assertNotIn(needle.encode(), db.read_bytes())

    def test_generate_over_http_skips_bad_replies_and_continues(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = asks.connect(Path(tmp.name) / "s.sqlite")
        self.addCleanup(conn.close)
        replies = {"oMLX": [completion(None), (200, {}, b'{"choices": []}')],
                   "Deploys": [completion(json.dumps({"asks_pl": PL, "asks_en": EN}))]}

        def script(h):
            prompt = json.loads(h.server.seen[-1][2])["messages"][0]["content"]
            return replies["oMLX" if "Title: oMLX" in prompt else "Deploys"].pop(0)
        server, base = self.serve(script)
        logs = []
        out = asks.generate(conn, GenerateTest.DOCS, asks.openai_chat(base + "/v1", "m", 0), "g", "m",
                            log=logs.append)
        self.assertEqual(out, {"written": 1, "existing": 0, "skipped": 1})
        self.assertEqual(len(server.seen), 3)
        self.assertEqual([r["reason"] for r in logs], ["IndexError"])


class ExportTest(Sidecar):
    def test_backup_copy_is_consistent_and_atomic(self):
        asks.import_seed(self.conn, self.write_seed(seed_rows()))
        dest = asks.export_backup(self.path)
        self.assertEqual(dest, self.path.resolve().with_name("knowledge-sidecar.sqlite.new"))
        copy = sqlite3.connect(f"file:{dest}?mode=ro", uri=True)
        try:
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(copy.execute("SELECT * FROM asks ORDER BY rel_path").fetchall(),
                             self.conn.execute("SELECT * FROM asks ORDER BY rel_path").fetchall())
        finally:
            copy.close()
        self.assertEqual(sorted(p.name for p in Path(self.tmp.name).iterdir()),
                         ["knowledge-sidecar.sqlite", "knowledge-sidecar.sqlite.new", "seed.json"])
        # A second export replaces the copy in one rename.
        self.conn.execute("DELETE FROM asks WHERE source = 'library'")
        self.conn.commit()
        asks.export_backup(self.path, dest)
        copy = sqlite3.connect(dest)
        self.assertEqual(copy.execute("SELECT count(*) FROM asks WHERE source = 'library'").fetchone()[0], 0)
        copy.close()

    def test_refuses_to_overwrite_the_source(self):
        with self.assertRaises(ValueError):
            asks.export_backup(self.path, self.path)

    def test_cli(self):
        seed = self.write_seed(seed_rows())
        run = lambda *a: subprocess.run([sys.executable, str(BIN), *a], capture_output=True, text=True, timeout=60)
        other = Path(self.tmp.name) / "cli.sqlite"
        done = run("seed", str(seed), "--sidecar", str(other))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["paths"], 9)
        done = run("export", "--sidecar", str(other))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(Path(str(other) + ".new").is_file())
        done = run("generate", str(seed), "--sidecar", str(other), "--generator-id", "g", "--model", "m",
                   "--endpoint", "http://bestia:1234")
        self.assertEqual(done.returncode, 1)
        self.assertIn("loopback", done.stderr)


if __name__ == "__main__":
    unittest.main()
