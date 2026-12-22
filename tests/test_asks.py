"""The asks sidecar (#106): schema, audited seed import, candidate-only generator, leakage validator, export."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import asks  # noqa: E402

BIN = Path(__file__).resolve().parents[1] / "bin" / "contextmd-asks"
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
        for url in ("http://bestia:8000", "https://example.com", "http://10.0.0.2:1234"):
            with self.assertRaises(ValueError):
                asks.openai_chat(url, "m", 0)
        asks.openai_chat("http://127.0.0.1:8000", "m", 0)  # builds a client; nothing is sent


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
