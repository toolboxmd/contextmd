import json
import random
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contextmd.cue import prefilter, qwen, service, window as W  # noqa: E402

BIN = Path(__file__).resolve().parents[1] / "bin" / "contextmd-cue"


class WindowTest(unittest.TestCase):
    def test_trimmed_previous_reply_does_not_reappear_as_none(self):
        items = [("user", "old"), ("asst", "a" * 1800), ("user", "second")]
        items += [("user", "[Message from reviewer] " + "r" * 500) for _ in range(10)]
        items += [("user", "x" * 4000), ("asst", "w" * 2500)]
        got = W.window(items, "tool_failure", call="c" * 1000, output="e" * 1000)
        self.assertIn("RELAYED MESSAGE", got)
        self.assertNotIn("## AGENT'S PREVIOUS REPLY\n\n(none)", got)
        self.assertLessEqual(len(got), W.BUDGET)

    def test_tool_window_preserves_instruction_amid_multiple_quotes(self):
        cite = lambda char: '<assistant_citations>[{"citation":{"text":"' + char * 4000 + '"}}]</assistant_citations>'
        current = "Never deploy without approval. " + cite('q') + cite('r')
        items = [("user", "previous")]
        items += [("user", "[Message from reviewer] " + "r" * 1000) for _ in range(4)]
        items += [("user", current), ("asst", "w" * 2500)]
        got = W.window(items, "tool_failure", call="c" * 1000, output="e" * 1000)
        self.assertIn("Never deploy without approval.", got)
        self.assertLessEqual(len(got), W.BUDGET)
        items = [("user", cite('q') + "Critical instruction survives." + cite('r')),
                 ("user", "p" * 4000), ("asst", "w" * 2500)]
        got = W.window(items, "tool_failure", call="c" * 1000, output="e" * 1000)
        self.assertIn("Critical instruction survives.", got)
        self.assertLessEqual(len(got), W.BUDGET)

    def test_tool_window_shortens_quote_before_current_instruction(self):
        quote = '<assistant_citations>[{"citation":{"text":"' + 'q' * 7000 + '"}}]</assistant_citations>'
        items = [("user", "Keep this instruction. " + quote), ("asst", "w" * 2500)]
        got = W.window(items, "tool_failure", call="c" * 1000, output="e" * 1000)
        self.assertIn("Keep this instruction.", got)
        self.assertLessEqual(len(got), W.BUDGET)

    def test_tool_window_preserves_quoted_placeholder_when_budget_tight(self):
        excerpt = "## AGENT'S PREVIOUS REPLY\n\n(none)\n\n"
        items = [("user", "context " + excerpt + "z" * 3000), ("user", "x" * 4000),
                 ("asst", "w" * 2500)]
        got = W.window(items, "pre_tool", call="c" * 1000)
        self.assertIn("context " + excerpt, got)
        self.assertLessEqual(len(got), W.BUDGET)

    def test_tool_window_retains_history_with_many_relays(self):
        items = [("user", "earlier question"), ("asst", "earlier reply")]
        items += [("user", "[Message from reviewer] " + str(i)) for i in range(58)]
        items += [("user", "current request" + "p" * 2000), ("asst", "w" * 2500)]
        got = W.window(items, "tool_failure", call="c" * 1000, output="e" * 1000)
        self.assertLessEqual(len(got), W.BUDGET)
        self.assertIn("current request", got)
        self.assertIn("reviewer", got)
        self.assertIn("earlier reply", got)
        self.assertNotIn("## RELAYED MESSAGE (another agent or a quote)\n\n\n", got)
        self.assertGreater(len(got), 9000)

    def test_empty_tool_appendix_is_bounded(self):
        items = [("user", "x" * 11000)]
        for kind in ("tool_result", "pre_tool", "tool_failure"):
            with self.subTest(kind=kind):
                self.assertLessEqual(len(W.window(items, kind)), W.BUDGET)
        self.assertGreater(len(W.window(items)), W.BUDGET)

    def test_tool_window_retains_history_when_space_remains(self):
        items = [("user", "h" * 3200), ("asst", "a" * 3600),
                 ("user", "current" * 230), ("asst", "w" * 2500)]
        got = W.window(items, "tool_failure", call="c" * 1000, output="e" * 1000)
        self.assertLessEqual(len(got), W.BUDGET)
        self.assertIn("a" * 100, got)

    def test_tool_windows_fit_total_budget(self):
        items = [("user", "old " * 4000), ("asst", "history " * 2000),
                 ("user", "current request"), ("asst", "w" * W.WORK_CHARS)]
        for kind in ("pre_tool", "tool_failure"):
            with self.subTest(kind=kind):
                got = W.window(items, kind, call="c" * W.CALL_CHARS, output="e" * W.OUTPUT_CHARS)
                self.assertLessEqual(len(got), W.BUDGET)
                self.assertIn("current request", got)
                self.assertIn("w" * W.WORK_CHARS, got)
                self.assertIn("c" * W.CALL_CHARS, got)
                if kind == "tool_failure":
                    self.assertIn("e" * W.OUTPUT_CHARS, got)

    def test_message_window_matches_the_trained_layout(self):
        items = [("user", "Fix the bug"), ("tool", "Bash: pytest"), ("asst", "Done."), ("user", "Now open the PR")]
        self.assertEqual(
            W.window(items),
            "## EARLIER USER MESSAGE 1\n\nFix the bug\n\n## AGENT'S REPLY\n\nDone.\n\n"
            "## USER MESSAGE (current turn)\n\nNow open the PR")

    def test_relays_are_context_not_turns(self):
        items = [("user", "Plan the release"), ("asst", "Here is the plan."),
                 ("user", "[Message from reviewer] two findings"), ("user", "Fix them")]
        self.assertEqual(
            W.window(items),
            "## EARLIER USER MESSAGE 1\n\nPlan the release\n\n## AGENT'S REPLY\n\nHere is the plan.\n\n"
            "## RELAYED MESSAGE (another agent or a quote)\n\n[Message from reviewer] two findings\n\n"
            "## USER MESSAGE (current turn)\n\nFix them")

    def test_a_long_current_message_keeps_its_end_within_the_budget(self):
        text = " ".join(f"{k:05d}" for k in range(2000))  # 11,999 characters
        got = W.window([("user", text)])
        # The whole 10,000-character budget goes to the message: its last 9,995 characters after the mark.
        self.assertEqual(got, "## AGENT'S PREVIOUS REPLY\n\n(none)\n\n## USER MESSAGE (current turn)\n\n"
                              "[...]" + text[-9995:])

    def test_tool_moments_add_the_turn_the_call_and_a_failure(self):
        items = [("user", "Ship it"), ("asst", "Running the tests."), ("tool", "Bash: pytest")]
        base = W.window(items)
        self.assertEqual(base, "## AGENT'S PREVIOUS REPLY\n\n(none)\n\n## USER MESSAGE (current turn)\n\nShip it")
        pre = W.window(items, "pre_tool", call="Bash: git push")
        self.assertEqual(pre, base + "\n\n## AGENT'S WORK THIS TURN (latest last)\n\nRunning the tests.\n"
                                     "Tool call: Bash: pytest\n\n## AGENT'S NEXT TOOL CALL\n\nBash: git push")
        failed = W.window(items, "tool_failure", call="Bash: pytest", output="x" * 3000 + "1 failed")
        self.assertTrue(failed.startswith(base + "\n\n## AGENT'S WORK THIS TURN"))
        self.assertTrue(failed.endswith("## TOOL CALL THAT FAILED\n\nBash: pytest\n\nEnd of its output:\n[...]"
                                        + ("x" * 3000 + "1 failed")[-(W.OUTPUT_CHARS - len(W.MARK)):]))

    def test_malformed_citation_markup_stays_text(self):
        text = 'See <assistant_citations>["x"]</assistant_citations> here'
        self.assertEqual(W.window([("user", text)]),
                         f"## AGENT'S PREVIOUS REPLY\n\n(none)\n\n## USER MESSAGE (current turn)\n\n{text}")

    def test_no_user_message_is_an_error(self):
        with self.assertRaises(W.NoMessage):
            W.window([("asst", "hello")])


class FakeScorer:
    def __init__(self):
        self.calls = []
        self.gate = None

    def __call__(self, text, docs):
        self.calls.append((text, docs))
        if self.gate is not None:
            self.gate.wait(5)
        return [float(len(d)) / 10 for d in docs], {"window_tokens": 7, "window_cut": False}


class FlexTest(unittest.TestCase):
    @staticmethod
    def layout(prefix, lengths):
        owners = [-1] * prefix
        ends = []
        for i, size in enumerate(lengths):
            owners.extend([i] * size)
            ends.append(len(owners) - 1)
        return owners, ends

    def test_block_spans_without_torch(self):
        layouts = [(prefix, lengths)
                   for prefix in (1, 127, 128, 129, 256)
                   for lengths in ([1], [127], [128], [129], [513, 1, 127, 128, 129], [1] * 260)]
        # The last query in block 2 belongs to a different suffix.
        layouts.append((128, [255, 50]))
        rng = random.Random(99)
        layouts.extend((rng.randint(1, 256), [rng.randint(1, 384) for _ in range(rng.randint(1, 4))])
                       for _ in range(12))
        for prefix, lengths in layouts:
            with self.subTest(prefix=prefix, lengths=lengths):
                owners, ends = self.layout(prefix, lengths)
                n = len(owners)
                count, buf = qwen._kv_metadata(prefix, ends)
                self.assertEqual(count, (n + 127) // 128)
                owners.extend([-2] * (count * 128 - n))
                visible = qwen._visibility(owners)
                for row in range(count):
                    blocks = []
                    for base in (0, count * (count + 1)):
                        offset = base + count + row * count
                        cols = list(buf[offset:offset + buf[base + row]])
                        self.assertEqual(cols, sorted(set(cols)))
                        blocks.append(set(cols))
                    partial, full = blocks
                    hits = [0] * count
                    for q in range(row * 128, (row + 1) * 128):
                        for k in range(count * 128):
                            actual = k // 128 in full or (k // 128 in partial and visible(0, 0, q, k))
                            expected = k <= q < n and (k < prefix or owners[k] == owners[q])
                            hits[k // 128] += expected
                            if actual != expected:
                                self.fail((prefix, lengths, q, k))
                    self.assertEqual(full, {i for i, size in enumerate(hits) if size == 128**2})
                    self.assertEqual(partial, {i for i, size in enumerate(hits) if 0 < size < 128**2})

    @unittest.skipIf(qwen.torch is None, "requires torch")
    def test_real_cpu_block_mask_matches_dense_across_chunks(self):
        torch = qwen.torch
        scorer = object.__new__(qwen.Scorer)
        scorer.pre = scorer.head = []
        scorer.prefix = lambda window: ([0] * 129, False)
        scorer.doc = lambda length: [1] * length
        chunks = []

        def packed(pre, docs):
            chunks.append(docs)
            owners, ends = self.layout(len(pre), docs)
            bm = qwen._make_flex(owners, len(pre), ends, device="cpu")
            self.assertEqual(bm.BLOCK_SIZE, (128, 128))
            n = len(owners)
            q = torch.arange(n)[:, None]
            k = q.T
            owner = torch.tensor(owners)
            dense = ((q >= k) & ((owner[k] == -1) | (owner[q] == owner[k])))[None, None]
            actual = torch.zeros_like(dense)
            for counts, indices, full in ((bm.kv_num_blocks, bm.kv_indices, False),
                                          (bm.full_kv_num_blocks, bm.full_kv_indices, True)):
                for row, count in enumerate(counts[0, 0].tolist()):
                    cols = indices[0, 0, row, :count].tolist()
                    expected = []
                    for col in range((n + 127) // 128):
                        tile = dense[0, 0, row*128:(row+1)*128, col*128:(col+1)*128]
                        hits = tile.sum().item()
                        if hits and (hits == 128**2) == full:
                            expected.append(col)
                    self.assertEqual(cols, expected)
                    for col in cols:
                        r = slice(row * 128, (row + 1) * 128)
                        c = slice(col * 128, (col + 1) * 128)
                        actual[:, :, r, c] = True if full else bm.mask_mod(0, 0, q[r], k[:, c])
            self.assertTrue(torch.equal(actual, dense))
            return torch.zeros(len(docs))

        scorer.packed = packed
        with mock.patch.object(qwen, "MAX_TOKENS", 650):
            _, info = scorer.score("", [127, 128, 129, 512, 1, 9])
        self.assertEqual(info["sequences"], 3)
        self.assertEqual(chunks, [[127, 128, 129], [512, 1], [9]])

    def test_flex_routes_block_mask_directly_to_decoder(self):
        hf = mock.MagicMock()
        model = hf.AutoModelForCausalLM.from_pretrained.return_value.to.return_value
        hf.AutoTokenizer.from_pretrained.return_value.encode.return_value = [1]
        with mock.patch.dict(sys.modules, transformers=hf), mock.patch.object(qwen, "torch") as t, \
                mock.patch.object(qwen, "_make_flex") as build:
            t.compile.side_effect = lambda fn, **kw: fn
            t.compiler.is_compiling.return_value = True
            scorer = qwen.Scorer("qwen3-4b", "judge", None, attention="flex", compile=True)
            t.compile.assert_called_once_with(mock.ANY, dynamic=True, fullgraph=True)
            model.set_attn_implementation.assert_called_once_with("flex_attention")
            self.assertEqual(model.lm_head.weight.__getitem__.call_count, 1)
            scorer.packed([1, 2], ["a", "b"])
            scorer.packed([1, 2], ["a", "b"])
            self.assertEqual(model.lm_head.weight.__getitem__.call_count, 1)
            self.assertEqual(build.call_count, 2)
            build.assert_called_with([-1, -1, 0, 0, 1, 1], 2, [3, 5])
            self.assertIs(model.model.call_args.kwargs["attention_mask"], build.return_value)
            t.full.assert_not_called()

    def test_compile_guard_rejects_eager(self):
        with mock.patch.object(qwen, "torch") as t:
            t.compile.side_effect = lambda fn, **kw: fn
            t.compiler.is_compiling.return_value = False
            decoder = qwen._compile_flex(mock.Mock())
            with self.assertRaisesRegex(RuntimeError, "fell back to eager"):
                decoder(None, None, None, False)

    def test_flex_requires_compile(self):
        error = "attention='flex' requires compile=True"
        spec = {"threshold": 0.5, "attention": "flex", "compile": False}
        with self.assertRaisesRegex(ValueError, error):
            service.Variant("bad", spec)
        with self.assertRaisesRegex(ValueError, error):
            qwen.Scorer("qwen3-4b", "judge", None, attention="flex", compile=False)
        config = json.loads((BIN.parents[1] / "deploy/cue/service.example.json").read_text())
        config["variants"]["bad"] = spec
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for active in (config["active"], "bad"):
                config["active"] = active
                path.write_text(json.dumps(config))
                with self.assertRaisesRegex(ValueError, error):
                    service.load_config(path)

    def test_attention_validation_and_health(self):
        for invalid in ("flash", "", True, None, []):
            with self.assertRaisesRegex(ValueError, "attention must be sdpa or flex"):
                service.Variant("bad", {"threshold": 0.5, "attention": invalid})
        variant = service.Variant("v2", {"threshold": 0.5, "attention": "flex", "compile": True})
        with service.make_server("127.0.0.1", 0, variant, FakeScorer()) as server:
            threading.Thread(target=server.handle_request, daemon=True).start()
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/health", timeout=5) as r:
                self.assertEqual(json.load(r)["attention"], "flex")

    def test_unit_cache_environment_wins(self):
        env = {"TORCHINDUCTOR_CACHE_DIR": "/unit/cache", "TORCHINDUCTOR_FX_GRAPH_CACHE": "0",
               "TORCHINDUCTOR_COMPILE_THREADS": "2"}
        with mock.patch.dict(service.os.environ, env), mock.patch.object(qwen, "Scorer"), \
                mock.patch.object(service, "make_server"):
            service.serve(BIN.parents[1] / "deploy/cue/service.example.json")
            for key, value in env.items():
                self.assertEqual(service.os.environ[key], value)

    def test_serve_defaults_compile_threads_and_shuts_down_compile_workers_after_warmup(self):
        events = []
        with mock.patch.dict(service.os.environ, {}, clear=True), \
                mock.patch.object(qwen, "Scorer") as factory, \
                mock.patch.object(qwen, "torch") as t, \
                mock.patch.object(service, "make_server") as bind:
            factory.return_value.score.side_effect = lambda *a: events.append("warmup")
            t._inductor.async_compile.shutdown_compile_workers.side_effect = lambda: events.append("shutdown")
            bind.side_effect = lambda *a, **kw: (events.append("bind"), mock.MagicMock())[1]
            service.serve(BIN.parents[1] / "deploy/cue/service.example.json")
            self.assertEqual(service.os.environ["TORCHINDUCTOR_COMPILE_THREADS"], "4")
            t._inductor.async_compile.shutdown_compile_workers.assert_called_once()
            self.assertEqual(events[-2:], ["shutdown", "bind"])
            self.assertIn("warmup", events[:-2])

    def test_flex_warms_before_bind(self):
        config = json.loads((BIN.parents[1] / "deploy/cue/service.example.json").read_text())
        config["variants"][config["active"]]["attention"] = "flex"
        config["TORCHINDUCTOR_FX_GRAPH_CACHE"] = 1
        with mock.patch.object(service, "load_config", return_value=config), \
                mock.patch.dict(service.os.environ, {}, clear=True), \
                mock.patch.object(qwen, "Scorer") as factory, mock.patch.object(qwen, "torch") as t, \
                mock.patch.object(service, "make_server") as bind:
            score = factory.return_value.score
            active = None
            stances = []

            @contextmanager
            def stance(name):
                nonlocal active
                active = name
                try:
                    yield
                finally:
                    active = None

            def record(*args):
                bind.assert_not_called()
                stances.append(active)

            t.compiler.set_stance.side_effect = stance
            score.side_effect = record
            service.serve(Path("config"))
            self.assertEqual(factory.call_args.kwargs["attention"], "flex")
            self.assertEqual(service.os.environ["TORCHINDUCTOR_FX_GRAPH_CACHE"], "1")
            calls = [c.args for c in score.call_args_list]
            self.assertEqual([len(docs) for _, docs in calls], [1, 16, 21, 29, 16, 45, 12, 32])
            self.assertGreater(len(calls[5][0]), len(calls[1][0]) * 10)
            t.compiler.set_stance.assert_called_once_with("fail_on_recompile")
            self.assertEqual(stances, [None] * 6 + ["fail_on_recompile"] * 2)
            bind.assert_called_once()
            score.side_effect = [None] * 6 + [RuntimeError("recompiled")]
            bind.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "recompiled"):
                service.serve(Path("config"))
            bind.assert_not_called()


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.scorer = FakeScorer()
        self.server = service.make_server("127.0.0.1", 0, service.Variant("v1", {"threshold": 0.5}), self.scorer)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, body, timeout=5):
        req = urllib.request.Request(f"{self.url}/score", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    REQ = {"items": [["user", "Open the PR"]], "moment": {"kind": "user_message"},
           "entries": [{"id": "a", "doc": "A: when"}, {"id": "b", "doc": "B: when it applies"}]}

    def test_scores_each_entry_on_the_built_window(self):
        status, out = self.post(self.REQ)
        self.assertEqual(status, 200)
        self.assertEqual(out["scores"], {"a": 0.7, "b": 1.8})
        self.assertEqual((out["adapter"], out["threshold"]), ("v1", 0.5))
        [(text, docs)] = self.scorer.calls
        self.assertEqual(text, W.window([("user", "Open the PR")]))
        self.assertEqual(docs, ["A: when", "B: when it applies"])
        with urllib.request.urlopen(f"{self.url}/health", timeout=5) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True, "adapter": "v1", "threshold": 0.5, "attention": "sdpa"})

    def test_a_scorer_failure_answers_500(self):
        def boom(text, docs):
            raise RuntimeError("CUDA out of memory")
        server = service.make_server("127.0.0.1", 0, service.Variant("v1", {"threshold": 0.5}), boom)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/score",
                                         data=json.dumps(self.REQ).encode())
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 500)
        finally:
            server.shutdown()
            server.server_close()

    def test_bad_requests_are_refused_without_scoring(self):
        for bad in ({**self.REQ, "items": []}, {**self.REQ, "entries": [{"id": "a"}]},
                    {**self.REQ, "items": [["system", "x"]]}, {**self.REQ, "items": [["asst", "no user"]]},
                    {**self.REQ, "moment": {"kind": "pre_tool", "call": {"not": "text"}}}, [1, 2]):
            with self.subTest(bad=bad):
                status, _ = self.post(bad)
                self.assertEqual(status, 400)
        self.assertEqual(self.scorer.calls, [])

    def test_a_request_that_waits_past_its_deadline_is_dropped_not_run(self):
        self.scorer.gate = threading.Event()
        first = {}
        t = threading.Thread(target=lambda: first.update(zip(("status", "out"), self.post(self.REQ))))
        t.start()
        while not self.scorer.calls:
            pass
        late = {}
        t2 = threading.Thread(target=lambda: late.update(zip(("status", "out"),
                                                             self.post({**self.REQ, "deadline_ms": 50}))))
        t2.start()
        t2.join(0.3)  # the late request is queued behind the GPU lock
        self.scorer.gate.set()
        t.join(5)
        t2.join(5)
        self.assertEqual(first["status"], 200)
        self.assertEqual((late["status"], late["out"]["error"]), (503, "expired"))
        self.assertEqual(len(self.scorer.calls), 1)

    def test_pins_are_additive_and_scored_ids_follow_model_order(self):
        entries = [{"id": str(i), "doc": d} for i, d in enumerate(
            ["rollback", "unrelated", "rollback deployment", "other"])]
        entries[0]["pinned"] = entries[3]["pinned"] = True
        req = {"items": [["user", "rollback deployment"]], "entries": entries, "prefilter_top_k": 1}
        status, out = self.post(req)
        self.assertEqual(status, 200)
        self.assertEqual(out["scored_ids"], ["0", "2", "3"])
        self.assertEqual(self.scorer.calls[0][1], ["rollback", "rollback deployment", "other"])
        self.assertEqual(out["scores"]["1"], 0.0)
        entries[0]["pinned"] = "false"
        self.assertEqual(self.post(req)[0], 400)

    def test_max_scored_caps_total_entries_in_request_and_variant(self):
        entries = [{"id": f"e-{i:02d}", "doc": f"Topic {i}: keyword{i}"} for i in range(20)]
        for i in (0, 1, 2, 3, 4):
            entries[i]["pinned"] = True
        base_req = {"items": [["user", "keyword12 keyword15 keyword18"]], "entries": entries, "prefilter_top_k": 10}
        # Without max_scored, 5 pinned + 10 BM25 = 15 scored.
        status, out = self.post(base_req)
        self.assertEqual((status, out["entries_scored"]), (200, 15))
        # Per-request max_scored=7 keeps all 5 pinned + 2 BM25 = 7 total.
        status, out = self.post({**base_req, "max_scored": 7})
        self.assertEqual((status, out["entries_scored"]), (200, 7))
        for i in range(5):
            self.assertIn(f"e-{i:02d}", out["scored_ids"])
        # Per-request max_scored <= len(pinned) keeps all pinned and 0 non-pinned.
        status, out = self.post({**base_req, "max_scored": 3})
        self.assertEqual((status, out["scored_ids"]), (200, [f"e-{i:02d}" for i in range(5)]))
        # Invalid max_scored rejected with 400.
        for bad in (-1, True, "8", 2.5):
            self.assertEqual(self.post({**base_req, "max_scored": bad})[0], 400, bad)
        # Variant-level max_scored applies by default and can be bypassed per-request with null or 0.
        scorer = FakeScorer()
        server = service.make_server(
            "127.0.0.1", 0, service.Variant("capped", {"threshold": 0.5, "max_scored": 6}), scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/score"
            def post_capped(body):
                r = urllib.request.Request(url, data=json.dumps(body).encode(),
                                           headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(r, timeout=5) as resp:
                    return json.loads(resp.read())
            self.assertEqual(post_capped(base_req)["entries_scored"], 6)
            self.assertEqual(post_capped({**base_req, "max_scored": None})["entries_scored"], 15)
            self.assertEqual(post_capped({**base_req, "max_scored": 0})["entries_scored"], 15)
        finally:
            server.shutdown()
            server.server_close()

    def test_accepts_more_than_64_entries_and_prefilters_preserving_alignment(self):
        entries = [
            {"id": f"e-{i:03d}", "doc": f"Topic {i}: unrelated procedure about widget {i} and sprocket {i}."}
            for i in range(120)
        ]
        entries[73] = {"id": "e-073", "doc": "Release Rollback: when rolling back a failed production deployment."}
        entries[105] = {"id": "e-105", "doc": "Database Migration: when running reversible SQLite schema migrations."}
        req = {
            "items": [["user", "How should we roll back the failed production deployment and SQLite migration?"]],
            "moment": {"kind": "user_message"},
            "entries": entries,
        }
        status, out = self.post(req)
        self.assertEqual(status, 200)
        self.assertEqual(len(out["scores"]), 120)
        self.assertEqual(set(out["scores"]), {e["id"] for e in entries})
        self.assertEqual(out["entries_total"], 120)
        self.assertEqual(out["entries_scored"], service.DEFAULT_PREFILTER_TOP_K)
        [(_, scored_docs)] = self.scorer.calls
        self.assertEqual(out["scored_ids"], [e["id"] for e in entries if e["doc"] in scored_docs])
        self.assertEqual(len(scored_docs), service.DEFAULT_PREFILTER_TOP_K)
        self.assertIn(entries[73]["doc"], scored_docs)
        self.assertIn(entries[105]["doc"], scored_docs)
        # Scored entries get exact scorer outputs; pruned entries get 0.0 (below threshold 0.5).
        self.assertAlmostEqual(out["scores"]["e-073"], len(entries[73]["doc"]) / 10)
        self.assertAlmostEqual(out["scores"]["e-105"], len(entries[105]["doc"]) / 10)
        pruned_ids = [e["id"] for e in entries if e["doc"] not in scored_docs]
        self.assertEqual(len(pruned_ids), 120 - service.DEFAULT_PREFILTER_TOP_K)
        for pid in pruned_ids:
            self.assertEqual(out["scores"][pid], 0.0)
            self.assertLess(out["scores"][pid], out["threshold"])

    def test_prefilter_can_be_bypassed_per_request_or_variant_for_full_corpus_eval(self):
        entries = [{"id": f"e-{i:03d}", "doc": f"Topic {i}: rule {i}"} for i in range(80)]
        base_req = {"items": [["user", "rule 42"]], "moment": {"kind": "user_message"}, "entries": entries}

        # Per-request bypass (prefilter_top_k: 0 or null) scores the full corpus without changing server default.
        status, out = self.post({**base_req, "prefilter_top_k": 0})
        self.assertEqual(status, 200)
        self.assertEqual((out["entries_total"], out["entries_scored"]), (80, 80))
        self.assertEqual(len(self.scorer.calls[-1][1]), 80)

        status, out = self.post({**base_req, "prefilter_top_k": None})
        self.assertEqual(status, 200)
        self.assertEqual(out["entries_scored"], 80)

        # Per-request override (prefilter_top_k: 5) and default fallback (16) both work.
        status, out = self.post({**base_req, "prefilter_top_k": 5})
        self.assertEqual((status, out["entries_scored"]), (200, 5))
        status, out = self.post(base_req)
        self.assertEqual((status, out["entries_scored"]), (200, service.DEFAULT_PREFILTER_TOP_K))

        # Invalid prefilter_top_k values are rejected cleanly with 400.
        for bad_k in (-1, True, "16", 1.5):
            status, _ = self.post({**base_req, "prefilter_top_k": bad_k})
            self.assertEqual(status, 400, bad_k)

        # Variant-level prefilter_top_k: 0 disables pre-filtering by default.
        scorer = FakeScorer()
        server = service.make_server(
            "127.0.0.1", 0, service.Variant("eval", {"threshold": 0.5, "prefilter_top_k": 0}), scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/score",
                data=json.dumps(base_req).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                out = json.loads(r.read())
            self.assertEqual((out["entries_total"], out["entries_scored"]), (80, 80))
            self.assertEqual(len(scorer.calls[-1][1]), 80)
        finally:
            server.shutdown()
            server.server_close()

    def test_negative_threshold_keeps_pruned_entries_strictly_below_threshold(self):
        scorer = FakeScorer()
        server = service.make_server("127.0.0.1", 0, service.Variant("vneg", {"threshold": -0.5}),
                                     scorer, prefilter_top_k=4)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            entries = [{"id": f"e-{i}", "doc": f"Entry {i}: topic {i}"} for i in range(10)]
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/score",
                data=json.dumps({"items": [["user", "topic 7"]], "moment": {"kind": "user_message"},
                                 "entries": entries}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                out = json.loads(r.read())
            [(_, scored_docs)] = scorer.calls
            self.assertEqual(len(scored_docs), 4)
            for e in entries:
                if e["doc"] not in scored_docs:
                    self.assertLess(out["scores"][e["id"]], out["threshold"])
        finally:
            server.shutdown()
            server.server_close()

    def test_user_message_runs_ahead_of_queued_tool_moments(self):
        order = []
        started_first = threading.Event()
        release_first = threading.Event()

        def tracking_scorer(text, docs):
            tag = text.splitlines()[-1]
            order.append(tag)
            if tag == "first":
                started_first.set()
                release_first.wait(5)
            return [0.1 for _ in docs], {"window_tokens": 5, "window_cut": False}

        server = service.make_server("127.0.0.1", 0, service.Variant("v1", {"threshold": 0.5}), tracking_scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/score"
        results = {}

        def send(name, kind, text):
            body = {"items": [["user", text]], "moment": {"kind": kind},
                    "entries": [{"id": "a", "doc": "A: x"}], "deadline_ms": 5000}
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                results[name] = r.status

        try:
            t0 = threading.Thread(target=send, args=("first", "pre_tool", "first"))
            t0.start()
            self.assertTrue(started_first.wait(2))
            t_tool = threading.Thread(target=send, args=("tool", "pre_tool", "bg_tool"))
            t_tool.start()
            time.sleep(0.05)  # ensure pre_tool is queued before user_message arrives
            t_user = threading.Thread(target=send, args=("user", "user_message", "urgent_user"))
            t_user.start()
            time.sleep(0.05)  # ensure both are queued behind first
            release_first.set()
            for t in (t0, t_tool, t_user):
                t.join(5)
            self.assertEqual(results, {"first": 200, "tool": 200, "user": 200})
            self.assertEqual(order, ["first", "urgent_user", "bg_tool"])
        finally:
            server.shutdown()
            server.server_close()

    def test_disconnected_queued_client_skips_gpu_scoring_and_broken_pipe_is_clean(self):
        started_first = threading.Event()
        release_first = threading.Event()
        calls = []

        def gated_scorer(text, docs):
            calls.append(text)
            if len(calls) == 1:
                started_first.set()
                release_first.wait(5)
            return [0.2 for _ in docs], {"window_tokens": 5, "window_cut": False}

        server = service.make_server("127.0.0.1", 0, service.Variant("v1", {"threshold": 0.5}), gated_scorer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host, port = server.server_address
        payload = json.dumps({**self.REQ, "deadline_ms": 5000}).encode()
        raw_http = (f"POST /score HTTP/1.0\r\nHost: {host}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload
        try:
            # 1. Start an active GPU call and close its socket mid-inference (triggers BrokenPipeError on reply).
            s1 = socket.create_connection((host, port), timeout=5)
            s1.sendall(raw_http)
            self.assertTrue(started_first.wait(2))
            # 2. Queue a second request, then close its socket while still queued behind s1.
            s2 = socket.create_connection((host, port), timeout=5)
            s2.sendall(raw_http)
            time.sleep(0.05)
            s2.close()
            s1.close()
            time.sleep(0.1)  # let queued waiter notice disconnect
            release_first.set()
            time.sleep(0.1)
            # 3. Server remains healthy and serves a new request; s2 never ran on GPU.
            req = urllib.request.Request(f"http://{host}:{port}/score", data=payload,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
            self.assertEqual(len(calls), 2)  # s1 + final healthy request; s2 was skipped
        finally:
            server.shutdown()
            server.server_close()


class PrefilterTest(unittest.TestCase):
    def test_polish_inflections_and_identifier_boundaries(self):
        self.assertEqual(prefilter.tokenize("ŁĄCZENIU gałęzi_żółtych zmianami"),
                         ["łączeniu", "gałęzi", "żółtych", "zmianami"])
        self.assertEqual(prefilter.select("gałęzi", ["galęzi", "Gałęzi"], 1), [1])

    def test_pins_leave_the_full_budget_even_without_matches(self):
        for query in ("the", "absent", "first"):
            self.assertEqual(prefilter.select(query, ["first", "next", "last", "pin"], 1,
                                              pinned={0, 3}), [0, 1, 3])

    def test_max_scored_caps_non_pinned_entries_and_preserves_none_default(self):
        docs = [f"Entry {i}: alpha{i}" for i in range(10)]
        pinned = {0, 2, 4}
        # None preserves additive pins: 3 pinned + 4 non-pinned = 7.
        self.assertEqual(len(prefilter.select("alpha7 alpha9", docs, top_k=4, pinned=pinned, max_scored=None)), 7)
        # max_scored=5 caps non-pinned to max(0, 5 - 3) = 2: 3 pinned + 2 best BM25 (7, 9).
        picked = prefilter.select("alpha7 alpha9", docs, top_k=4, pinned=pinned, max_scored=5)
        self.assertEqual(picked, [0, 2, 4, 7, 9])
        # max_scored <= len(pinned) keeps all pinned and 0 non-pinned.
        self.assertEqual(prefilter.select("alpha7 alpha9", docs, top_k=4, pinned=pinned, max_scored=2), [0, 2, 4])
        # Without pins, max_scored caps top_k.
        self.assertEqual(prefilter.select("alpha7 alpha9", docs, top_k=4, max_scored=2), [7, 9])

    def test_selects_relevant_entries_and_ignores_not_exclusion_clause(self):
        docs = [f"Filler {i}: routine boilerplate item number {i}." for i in range(40)]
        # Positive match on migration; decoy only mentions migration inside Not: clause.
        docs[12] = "Schema Migration: applies when planning a database schema migration or alter table."
        docs[25] = "Style Guide: applies to CSS formatting. Not: database schema migration or alter table."
        window = "## USER MESSAGE (current turn)\n\nWe need to run a database schema migration with alter table."
        pf = prefilter.Prefilter()
        picked = pf.select(window, docs, top_k=5)
        self.assertEqual(len(picked), 5)
        self.assertEqual(picked, sorted(picked))
        self.assertIn(12, picked)
        # Re-running is completely deterministic.
        self.assertEqual(picked, pf.select(window, docs, top_k=5))
        # When top_k=1, the positive match beats the Not:-only decoy.
        self.assertEqual(pf.select(window, docs, top_k=1), [12])

    def test_doc_cache_is_bounded_lru(self):
        pf = prefilter.Prefilter(max_doc_cache=4)
        docs = [f"Doc {i}: unique keyword alpha{i}" for i in range(10)]
        pf.select("alpha0 alpha9", docs, top_k=3)
        self.assertLessEqual(pf.cache_size, 4)


class QwenHelpersTest(unittest.TestCase):
    @unittest.skipIf(qwen.torch is None, "requires torch")
    def test_projection_preserves_a_score_just_below_threshold(self):
        torch = qwen.torch
        h = torch.tensor([[1., 1.]], dtype=torch.bfloat16)
        weights = torch.tensor([[10., 0.546875], [10., 0.]], dtype=torch.bfloat16)
        self.assertEqual(qwen._logit_difference(h, weights).item(), 0.546875)

    def test_cuda_blocking_sync_sets_flag_4_on_linux_and_skips_non_linux(self):
        seen = []

        class FakeLib:
            def cudaSetDeviceFlags(self, flags):
                seen.append(flags)
                return 0

        self.assertFalse(qwen.configure_cuda_blocking_sync(platform="darwin", loader=lambda _: FakeLib()))
        self.assertEqual(seen, [])
        self.assertTrue(qwen.configure_cuda_blocking_sync(
            platform="linux", loader=lambda _: FakeLib(), candidates=["libcudart.so"]))
        self.assertEqual(seen, [qwen.CUDA_DEVICE_SCHEDULE_BLOCKING_SYNC])
        self.assertEqual(qwen.CUDA_DEVICE_SCHEDULE_BLOCKING_SYNC, 4)

    def test_cuda_blocking_sync_falls_through_on_missing_or_failing_lib(self):
        tried = []

        def fake_loader(name):
            tried.append(name)
            if name == "bad.so":
                raise OSError("not found")
            class Lib:
                def cudaSetDeviceFlags(self, flags):
                    return 35 if name == "busy.so" else 0
            return Lib()

        ok = qwen.configure_cuda_blocking_sync(
            platform="linux", loader=fake_loader, candidates=["bad.so", "busy.so", "good.so"])
        self.assertTrue(ok)
        self.assertEqual(tried, ["bad.so", "busy.so", "good.so"])

    def test_doc_cache_evicts_least_recently_used(self):
        cache = qwen._DocCache(max_size=2)
        enc_calls = []
        enc = lambda s: (enc_calls.append(s), [len(s)])[1]
        self.assertEqual(cache.get_or_encode("a", enc), [1])
        self.assertEqual(cache.get_or_encode("bb", enc), [2])
        self.assertEqual(cache.get_or_encode("a", enc), [1])  # refreshes "a"
        self.assertEqual(cache.get_or_encode("ccc", enc), [3])  # evicts "bb"
        self.assertEqual(len(cache), 2)
        self.assertIn("a", cache)
        self.assertIn("ccc", cache)
        self.assertNotIn("bb", cache)
        self.assertEqual(enc_calls, ["a", "bb", "ccc"])


class SwitchTest(unittest.TestCase):
    def config(self, d, **extra):
        cfg = {"host": "127.0.0.1", "port": 1, "active": "new", "previous": "old",
               "deployments": str(Path(d) / "state" / "deployments.jsonl"),
               "variants": {"new": {"threshold": 0.4}, "old": {"threshold": 0.9}, "next": {"threshold": 0.5}},
               **extra}
        path = Path(d) / "service.json"
        path.write_text(json.dumps(cfg))
        return path

    def test_rollback_is_one_step_and_logged(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.config(d)
            path.chmod(0o600)
            out = subprocess.run([sys.executable, str(BIN), "rollback", str(path), "--no-restart"],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            cfg = json.loads(path.read_text())
            self.assertEqual((cfg["active"], cfg["previous"]), ("old", "new"))
            [line] = (Path(d) / "state" / "deployments.jsonl").read_text().splitlines()
            rec = json.loads(line)
            self.assertEqual((rec["action"], rec["from"], rec["to"], rec["restart"]),
                             ("rollback", "new", "old", "skipped"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_deploy_keeps_the_active_variant_as_previous(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.config(d)
            service.switch(path, "deploy", "next")
            cfg = json.loads(path.read_text())
            self.assertEqual((cfg["active"], cfg["previous"]), ("next", "new"))
            with self.assertRaises(ValueError):
                service.switch(path, "deploy", "missing")
            with self.assertRaises(ValueError):
                service.switch(path, "deploy", "next")

    def test_rollback_without_a_previous_variant_fails_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            path = self.config(d, previous=None)
            before = path.read_text()
            with self.assertRaises(ValueError):
                service.switch(path, "rollback")
            self.assertEqual(path.read_text(), before)
            self.assertFalse((Path(d) / "state").exists())


if __name__ == "__main__":
    unittest.main()
