"""The Cue service: one HTTP process on the GPU serving host that scores a moment's window against Cue entries.

    contextmd-cue serve CONFIG          run the active variant (the systemd unit runs this)
    contextmd-cue deploy CONFIG ID      make variant ID active; the active one becomes previous; restart
    contextmd-cue rollback CONFIG       swap active and previous; restart
    contextmd-cue status CONFIG         active, previous and the live /health

API (bound to one address, the tailnet's; the caller is a Chromeria serving module):

    POST /score  {"items": [[kind, text], ...], "moment": {"kind": ..., "call": ..., "output": ...},
                  "entries": [{"id": ..., "doc": "<name>: <applies>", "pinned": false}], "deadline_ms": 1500,
                  "prefilter_top_k": 16}  # optional; 0 or null bypasses pre-filtering for full-corpus eval
             ->  {"adapter": id, "attention": backend, "threshold": t, "scores": {id: score}, "ms": n, "queue_ms": n, "window_chars": n,
                  "window_tokens": n, "window_cut": bool, "entries_total": n, "entries_scored": n, "scored_ids": [id, ...]}
                 503 {"error": "expired"} when the request waited past its deadline for the GPU
    GET  /health -> {"ok": true, "adapter": id, "threshold": t, "attention": backend}

Card-bearing requests (``routing.py``, #106): when any entry carries ``"card": {"type", "title", "scope",
"applies", "matched"}``, pinned entries carry none and every other entry carries one, and ``prefilter_top_k``
is the literal integer 0 (absent, ``null`` and ``false`` are refused; ``null`` still means 0 without cards),
the service renders each V2 card itself and admits cards in received order within one 12,288-token sequence.
Invalid input is one HTTP 400 ``{"error": code, "entry": id, "index": i, ...}`` before the GPU gate, with code
``card_invalid`` or ``duplicate_id`` (wire errors, before any tokenization), ``fixed_pack_oversize`` (checked
before any card is built) or ``card_envelope``. Wire errors name the offending entry even for the legacy entry
rules (missing ``id`` or ``doc``, a ``doc`` over 4,000 code points, a non-boolean ``pinned``), with ``entry``
null when the entry has no text id. The reply adds
``card_v1``, ``pack_tokens``, ``cards_admitted``, ``cards_capped``, ``instruction_sha`` and ``card_meta``
{id: {card_hash, wrapped_tokens}}:

- ``card_meta`` covers every card in the request, admitted or not; ``scored_ids`` shows which entries were
  scored (pinned entries and admitted cards, in received order), and cards that were not admitted are absent
  from it. ``cards_capped`` counts admitted cards that had to be shortened, never non-admitted ones.
- A card request with no pinned entries and no admitted card answers 200 with ``sequences: 0``,
  ``entries_scored: 0`` and ``scored_ids: []`` without running a forward pass.

Requests without cards are answered exactly as before.

Stage-2 contract echo (#108): a variant may name ``stage2_contract`` (e.g. ``"cue-score/2"``) and ``policies``
together in ``service.json``: either one calibrated policy tuple ``{policy_id, adapter, backend, instruction_sha,
procedure_min, library_min, library_inline_min, runbook_min}`` or a non-empty object of named tuples. Both are
validated when the variant loads (an invalid value, or one of the two without the other, is ``ValueError``), and
card-bearing replies then add ``stage2_contract`` and ``policies`` exactly as configured. Replies to requests
without cards, the card reply of a variant without them and ``/health`` do not change.

Optional pinned entries bypass pruning and leave the full top-K budget for other entries.
The window is built here (``window.py``), because its format belongs to the adapter. Requests run one at a time on
the GPU; one still waiting when its deadline passes is dropped, not run. Windows exist only in memory: nothing about
a request is written to disk, and the caller's serving log keeps ids, scores and timing. The process binds only
after its warm-up (a compiled variant takes minutes), so a starting service refuses connections instead of stalling
callers. Deploys and rollbacks are appended to the deployments log.
"""

from __future__ import annotations

import copy
import datetime
import heapq
import json
import math
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import prefilter, routing, window as W

MAX_BODY = 4_194_304
MAX_ENTRIES = 1024
MAX_DOC_CHARS = 4000
MAX_ITEMS = 400
DEFAULT_PREFILTER_TOP_K = prefilter.DEFAULT_TOP_K
UNIT = "contextmd-cue.service"

_CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)
_DISCONNECT_POLL_S = 0.05


class Variant:
    """One deployable scorer: base model, adapter, quantization, compile and its own threshold."""

    def __init__(self, vid: str, spec: dict):
        self.id = vid
        self.spec = spec
        self.attention = spec.get("attention", "sdpa")
        if self.attention not in ("sdpa", "flex"):
            raise ValueError(f"{vid}: attention must be sdpa or flex, got {self.attention!r}")
        if self.attention == "flex" and spec.get("compile") is not True:
            raise ValueError("attention='flex' requires compile=True")
        self.threshold = float(spec["threshold"])
        raw_k = spec.get("prefilter_top_k", DEFAULT_PREFILTER_TOP_K)
        if raw_k is None:
            self.prefilter_top_k = 0
        elif isinstance(raw_k, bool) or not isinstance(raw_k, int) or raw_k < 0:
            raise ValueError("prefilter_top_k must be a non-negative integer or null")
        else:
            self.prefilter_top_k = raw_k
        self.stage2_contract, self.policies = _stage2(vid, spec)

    def stage2_fields(self) -> dict:
        """The additive card-reply keys: fresh copies, so a reply can never change the variant."""
        if self.stage2_contract is None:
            return {}
        return {"stage2_contract": self.stage2_contract, "policies": copy.deepcopy(self.policies)}


POLICY_KEYS = ("policy_id", "adapter", "backend", "instruction_sha", "procedure_min", "library_min",
               "library_inline_min", "runbook_min")
POLICY_THRESHOLDS = ("procedure_min", "library_min", "library_inline_min", "runbook_min")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _clean_text(value) -> bool:
    """A non-empty name: text, not only whitespace, with no control, surrogate or line-separator code point."""
    return isinstance(value, str) and bool(value.strip()) and not any(
        ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or 0xD800 <= ord(c) <= 0xDFFF or c in "\u2028\u2029"
        for c in value)


def _clean_name(value) -> bool:
    """``_clean_text`` without surrounding whitespace: ``" p1"`` and ``"p1"`` must never be two names."""
    return _clean_text(value) and value == value.strip()


def _finite(value) -> bool:
    """A finite non-boolean number; an integer too large for a float is not one (never OverflowError)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def validate_policy(policy, where: str = "policy") -> dict:
    """One calibrated policy tuple, exactly the eight ``knowledge.json`` keys, or ValueError. Nothing is coerced."""
    if not isinstance(policy, dict):
        raise ValueError(f"{where} must be an object")
    keys = set(policy)
    if keys != set(POLICY_KEYS):
        missing, extra = sorted(set(POLICY_KEYS) - keys), sorted(keys - set(POLICY_KEYS))
        raise ValueError(f"{where} needs exactly {', '.join(POLICY_KEYS)} (missing {missing}, extra {extra})")
    for key in ("policy_id", "adapter"):
        if not _clean_name(policy[key]):
            raise ValueError(f"{where}.{key} must be non-empty text without control characters or surrounding "
                             "whitespace")
    if not isinstance(policy["backend"], str) or policy["backend"] not in ("sdpa", "flex"):
        raise ValueError(f"{where}.backend must be sdpa or flex")
    sha = policy["instruction_sha"]
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        raise ValueError(f"{where}.instruction_sha must be 64 lowercase hex digits")
    for key in POLICY_THRESHOLDS:
        if not _finite(policy[key]):
            raise ValueError(f"{where}.{key} must be a finite number")
    if not policy["library_min"] < policy["library_inline_min"]:
        raise ValueError(f"{where}.library_min must be below library_inline_min")
    return policy


def _stage2(vid: str, spec: dict):
    """``(stage2_contract, policies)`` of a variant, both None when neither is configured. Raises ValueError."""
    has_contract, has_policies = "stage2_contract" in spec, "policies" in spec
    if not has_contract and not has_policies:
        return None, None
    if has_contract != has_policies:
        raise ValueError(f"{vid}: stage2_contract and policies are configured together or not at all")
    contract, policies = spec["stage2_contract"], spec["policies"]
    if not _clean_name(contract):
        raise ValueError(f"{vid}: stage2_contract must be non-empty text without control characters or "
                         "surrounding whitespace")
    if not isinstance(policies, dict) or not policies:
        raise ValueError(f"{vid}: policies must be one policy object or a non-empty object of named policies")
    if "policy_id" in policies:  # one tuple; a name can never be policy_id, since its value would be an object
        validate_policy(policies, f"{vid}: policies")
    else:
        for name, policy in policies.items():
            if not _clean_name(name):
                raise ValueError(f"{vid}: policy names must be non-empty text without control characters or "
                                 "surrounding whitespace")
            validate_policy(policy, f"{vid}: policies[{name!r}]")
    return contract, copy.deepcopy(policies)


def _moment_priority(kind: str | None) -> int:
    """Lower value runs sooner on the GPU: interactive user messages beat background tool moments."""
    if kind == "user_message":
        return 0
    if kind == "tool_failure":
        return 1
    return 2


def _client_disconnected(sock: socket.socket | None) -> bool:
    """Non-blocking probe: True when the client already closed or reset its TCP connection."""
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0.0)
    except (OSError, ValueError):
        return True
    if not readable:
        return False
    try:
        peek = sock.recv(1, socket.MSG_PEEK)
        return peek == b""
    except (BlockingIOError, InterruptedError):
        return False
    except _CLIENT_DISCONNECT_ERRORS:
        return True


class _WaitTicket:
    __slots__ = ("cancelled",)

    def __init__(self):
        self.cancelled = False


class _PriorityGate:
    """Single-slot GPU gate ordering queued requests by priority, FIFO within priority.

    Drops waiters whose deadline passed or whose client socket closed without
    running GPU work or waiting for the active call to finish.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._busy = False
        self._seq = 0
        self._waiters: list[tuple[int, int, _WaitTicket]] = []

    def _prune(self) -> None:
        while self._waiters and self._waiters[0][2].cancelled:
            heapq.heappop(self._waiters)

    def acquire(self, priority: int, deadline_at: float, is_disconnected) -> str:
        with self._cond:
            self._prune()
            if time.monotonic() > deadline_at:
                return "expired"
            if is_disconnected():
                return "disconnected"
            if not self._busy and not self._waiters:
                self._busy = True
                return "acquired"
            self._seq += 1
            ticket = _WaitTicket()
            heapq.heappush(self._waiters, (priority, self._seq, ticket))
            try:
                while True:
                    self._prune()
                    if not self._busy and self._waiters and self._waiters[0][2] is ticket:
                        heapq.heappop(self._waiters)
                        if time.monotonic() > deadline_at:
                            self._cond.notify_all()
                            return "expired"
                        if is_disconnected():
                            self._cond.notify_all()
                            return "disconnected"
                        self._busy = True
                        return "acquired"
                    remaining = deadline_at - time.monotonic()
                    if remaining <= 0:
                        ticket.cancelled = True
                        self._prune()
                        self._cond.notify_all()
                        return "expired"
                    if is_disconnected():
                        ticket.cancelled = True
                        self._prune()
                        self._cond.notify_all()
                        return "disconnected"
                    self._cond.wait(timeout=min(remaining, _DISCONNECT_POLL_S))
            except BaseException:
                ticket.cancelled = True
                self._prune()
                self._cond.notify_all()
                raise

    def release(self) -> None:
        with self._cond:
            self._busy = False
            self._prune()
            self._cond.notify_all()


def load_config(path: Path) -> dict:
    cfg = json.loads(Path(path).read_text())
    for key in ("host", "port", "active", "variants", "deployments"):
        if key not in cfg:
            raise ValueError(f"{path}: missing {key}")
    if cfg["active"] not in cfg["variants"]:
        raise ValueError(f"{path}: active variant {cfg['active']!r} is not in variants")
    for vid, spec in cfg["variants"].items():
        Variant(vid, spec)
    return cfg


def parse_request(raw: bytes) -> dict:
    """The validated request, or ValueError naming what is wrong.

    A card-bearing request is validated whole by ``routing.validate`` in place of the entry checks below, so
    every entry error names the entry: it raises ``routing.Rejected`` (HTTP 400 with its body) instead.
    """
    req = json.loads(raw)
    if not isinstance(req, dict):
        raise ValueError("request is not an object")
    items = req.get("items")
    if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
        raise ValueError(f"items must be a list of 1 to {MAX_ITEMS} [kind, text] pairs")
    pairs = []
    for it in items:
        if not (isinstance(it, list) and len(it) == 2 and it[0] in ("user", "asst", "tool")
                and isinstance(it[1], str)):
            raise ValueError("each item must be [user|asst|tool, text]")
        pairs.append((it[0], it[1]))
    entries = req.get("entries")
    if not isinstance(entries, list) or not entries or len(entries) > MAX_ENTRIES:
        raise ValueError(f"entries must be a list of 1 to {MAX_ENTRIES}")
    if routing.carries_card(entries):
        routing.validate(entries, req.get("prefilter_top_k", routing.OMITTED))
    for e in entries:
        if not (isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("doc"), str)
                and e["doc"] and len(e["doc"]) <= MAX_DOC_CHARS):
            raise ValueError(f"each entry needs an id and a doc of at most {MAX_DOC_CHARS} characters")
        if not isinstance(e.get("pinned", False), bool):
            raise ValueError("entry.pinned must be a boolean")
    moment = req.get("moment") or {}
    if not isinstance(moment, dict):
        raise ValueError("moment must be an object")
    for key in ("kind", "call", "output"):
        if moment.get(key) is not None and not isinstance(moment[key], str):
            raise ValueError(f"moment.{key} must be text")
    deadline = req.get("deadline_ms", 1500)
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or deadline <= 0:
        raise ValueError("deadline_ms must be a positive number")
    if "prefilter_top_k" not in req:
        req_top_k = None
    else:
        raw_k = req["prefilter_top_k"]
        if raw_k is None:
            req_top_k = 0
        elif isinstance(raw_k, bool) or not isinstance(raw_k, int) or raw_k < 0:
            raise ValueError("prefilter_top_k must be a non-negative integer or null")
        else:
            req_top_k = raw_k
    return {"items": pairs, "entries": entries, "moment": moment, "deadline_ms": float(deadline),
            "prefilter_top_k": req_top_k}


class _CueHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def _card_scorer(scorer) -> bool:
    return all(callable(getattr(scorer, name, None)) for name in ("score", "prefix", "doc", "count")) \
        and hasattr(scorer, "suf")


def make_server(host: str, port: int, variant: Variant, scorer,
                prefilter_top_k: int | None = None) -> ThreadingHTTPServer:
    """A server for one variant.

    ``scorer`` is a ``qwen.Scorer``: ``scorer.score(window, docs, pre=None, doc_tokens=None) -> (scores,
    info)`` runs on the GPU, one call at a time, and its tokenizer methods size cards before the gate (card
    requests pass the plan's ``pre`` and ``doc_tokens``, so nothing is encoded in the gate). A bare
    ``score(window, docs)`` callable still serves requests without cards; it answers card-bearing requests
    with 501.
    """
    score = scorer.score if callable(getattr(scorer, "score", None)) else scorer
    cards_supported = _card_scorer(scorer)
    gate = _PriorityGate()
    selector = prefilter.Prefilter()
    top_k = variant.prefilter_top_k if prefilter_top_k is None else max(0, int(prefilter_top_k))
    pruned_score = 0.0 if variant.threshold > 0.0 else variant.threshold - 1.0

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, obj) -> bool:
            body = json.dumps(obj).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return True
            except _CLIENT_DISCONNECT_ERRORS:
                return False

        def do_GET(self):
            if self.path != "/health":
                return self.reply(404, {"error": "not found"})
            self.reply(200, {"ok": True, "adapter": variant.id, "attention": variant.attention,
                             "threshold": variant.threshold})

        def do_POST(self):
            arrived = time.monotonic()
            if self.path != "/score":
                return self.reply(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self.reply(400, {"error": "body size"})
            if length <= 0 or length > MAX_BODY:
                return self.reply(413 if length > MAX_BODY else 400, {"error": "body size"})
            try:
                raw = self.rfile.read(length)
            except _CLIENT_DISCONNECT_ERRORS:
                return
            try:
                req = parse_request(raw)
                m = req["moment"]
                kind = m.get("kind") or "user_message"
                text = W.window(req["items"], kind, m.get("call"), m.get("output"))
            except routing.Rejected as exc:  # a card request: the body names the entry
                return self.reply(400, exc.body)
            except Exception as exc:  # any input the window cannot be built from is the caller's error
                return self.reply(400, {"error": f"{type(exc).__name__}: {exc}"})

            entries = req["entries"]
            plan = None
            if routing.carries_card(entries):
                if not cards_supported:
                    return self.reply(501, {"error": "card_unsupported"})
                try:  # parse_request already ran routing.validate: no tokenizer call before it
                    plan = routing.plan(entries, text, scorer)
                except routing.Rejected as exc:
                    return self.reply(400, exc.body)
                except Exception as exc:  # a tokenizer failure answers, never drops the call
                    return self.reply(500, {"error": type(exc).__name__})
                selected_idx, selected_docs = plan.selected, plan.docs
            else:
                all_docs = [e["doc"] for e in entries]
                effective_top_k = top_k if req["prefilter_top_k"] is None else req["prefilter_top_k"]
                pinned = {i for i, e in enumerate(entries) if e.get("pinned")}
                selected_idx = selector.select(text, all_docs, top_k=effective_top_k, pinned=pinned)
                selected_docs = [all_docs[i] for i in selected_idx]

            deadline_at = arrived + req["deadline_ms"] / 1000.0
            disconnected = lambda: _client_disconnected(self.connection)
            state = gate.acquire(_moment_priority(kind), deadline_at, disconnected)
            if state == "disconnected":
                return
            if state == "expired":
                waited = time.monotonic() - arrived
                self.reply(503, {"error": "expired", "queue_ms": round(waited * 1000, 1)})
                return
            try:
                waited = time.monotonic() - arrived
                if waited * 1000 > req["deadline_ms"]:
                    self.reply(503, {"error": "expired", "queue_ms": round(waited * 1000, 1)})
                    return
                if disconnected():
                    return
                t = time.monotonic()
                try:
                    if plan is None:
                        sel_scores, info = score(text, selected_docs)
                    else:
                        sel_scores, info = score(text, selected_docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
                except ValueError as exc:
                    self.reply(400, {"error": str(exc)})
                    return
                except Exception as exc:  # a scorer failure (CUDA out of memory) answers, never drops the call
                    self.reply(500, {"error": type(exc).__name__})
                    return
                ms = (time.monotonic() - t) * 1000
            finally:
                gate.release()

            full_scores = [pruned_score] * len(entries)
            for idx, s in zip(selected_idx, sel_scores):
                full_scores[idx] = s
            out = {"adapter": variant.id, "attention": variant.attention, "threshold": variant.threshold,
                   "scored_ids": [entries[i]["id"] for i in selected_idx],
                   "scores": {e["id"]: s for e, s in zip(entries, full_scores)},
                   "ms": round(ms, 1), "queue_ms": round(waited * 1000, 1), "window_chars": len(text),
                   "entries_total": len(entries), "entries_scored": len(selected_idx), **info}
            if plan is not None:
                instruction = getattr(scorer, "instruction", None)
                if not isinstance(instruction, str):
                    instruction = variant.spec.get("instruction")
                out.update(plan.reply_fields(instruction))
                out.update(variant.stage2_fields())
            self.reply(200, out)

        def log_message(self, *args):  # no access log: windows and moments stay off this host's disk
            pass

    return _CueHTTPServer((host, port), Handler)


# Warm-up windows: synthetic, of growing length, so a compiled variant has traced its dynamic shapes before it
# binds. No transcript text is needed or kept.
def warmup_windows():
    sentence = "The agent reads the request, checks the repository and plans the next step. "
    return [W.window([("user", sentence * n)]) for n in (2, 8, 20, 45, 90, 140)]


WARMUP_DOCS = [f"Entry {k}: The agent is about to do step {k} of a task and needs procedure {k}." for k in range(45)]


def _warmup(scorer, variant):
    if variant.attention == "sdpa":
        for text in warmup_windows():
            scorer.score(text, WARMUP_DOCS[:9])
        return

    # Replay K values across short and long windows, plus a tiny final chunk.
    # Use longer cards here so the largest pack approaches the token limit.
    docs = [doc + " Check the current procedure before continuing." * 12 for doc in WARMUP_DOCS]
    scorer.score("Hello", ["Entry"])
    for repeats, k in ((127, 16), (433, 21), (594, 29), (3949, 16), (6144, 45)):
        scorer.score(" step" * repeats, docs[:k])
    from .qwen import torch
    # Held-out shapes must reuse warm graphs before we advertise readiness.
    with torch.compiler.set_stance("fail_on_recompile"):
        scorer.score(" step" * 250, docs[:12])
        scorer.score(" step" * 3700, docs[:32])


def serve(config_path: Path) -> int:
    cfg = load_config(config_path)
    variant = Variant(cfg["active"], cfg["variants"][cfg["active"]])
    # Inductor reads these at import time. Unit environment takes precedence.
    for key in ("TORCHINDUCTOR_CACHE_DIR", "TORCHINDUCTOR_FX_GRAPH_CACHE"):
        if key in cfg:
            val = str(cfg[key])
            os.environ.setdefault(key, os.path.expanduser(val) if key == "TORCHINDUCTOR_CACHE_DIR" else val)
    from .qwen import Scorer
    s = variant.spec
    t0 = time.time()
    scorer = Scorer(s["model"], s["instruction"], s.get("adapter"), s.get("quant", "none"), bool(s.get("compile")),
                    attention=variant.attention)
    loaded = time.time() - t0
    _warmup(scorer, variant)
    server = make_server(cfg["host"], int(cfg["port"]), variant, scorer)
    print(json.dumps({"serving": variant.id, "attention": variant.attention, "threshold": variant.threshold,
                      "host": cfg["host"], "port": cfg["port"], "load_s": round(loaded, 1),
                      "warmup_s": round(time.time() - t0 - loaded, 1)}), flush=True)
    server.serve_forever()
    return 0


def _write_config(path: Path, cfg: dict) -> None:
    """Replace the config atomically, keeping its mode (it is 0600 on the host)."""
    mode = os.stat(path).st_mode & 0o777
    tmp = Path(f"{path}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(cfg, indent=2) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def record(cfg: dict, rec: dict) -> dict:
    """Append one deploy or rollback, with its restart result, to the deployments log."""
    rec = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), **rec}
    log = Path(os.path.expanduser(cfg["deployments"]))
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def switch(config_path: Path, action: str, target: str | None = None) -> dict:
    """Deploy ``target`` or roll back to the previous variant: rewrite the config. The caller logs the result."""
    cfg = load_config(config_path)
    before = cfg["active"]
    if action == "rollback":
        target = cfg.get("previous")
        if not target:
            raise ValueError("no previous variant to roll back to")
    if target not in cfg["variants"]:
        raise ValueError(f"unknown variant {target!r}")
    if target == before:
        raise ValueError(f"{target} is already active")
    cfg["active"], cfg["previous"] = target, before
    _write_config(config_path, cfg)
    return {"action": action, "from": before, "to": target}


def restart() -> str:
    """Restart the unit; ``ok`` or why it failed."""
    try:
        subprocess.run(["systemctl", "--user", "restart", UNIT], check=True, capture_output=True, text=True)
        return "ok"
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"failed: {getattr(exc, 'stderr', '') or exc}".strip()


def status(config_path: Path) -> dict:
    import urllib.request
    cfg = load_config(config_path)
    try:
        with urllib.request.urlopen(f"http://{cfg['host']}:{cfg['port']}/health", timeout=2) as r:
            live = json.loads(r.read())
    except OSError as exc:
        live = {"ok": False, "error": str(exc)}
    return {"active": cfg["active"], "previous": cfg.get("previous"), "live": live}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="contextmd-cue")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").add_argument("config", type=Path)
    d = sub.add_parser("deploy")
    d.add_argument("config", type=Path)
    d.add_argument("variant")
    r = sub.add_parser("rollback")
    r.add_argument("config", type=Path)
    for p in (d, r):
        p.add_argument("--no-restart", action="store_true", help="only rewrite the config and log it")
    sub.add_parser("status").add_argument("config", type=Path)
    ns = ap.parse_args(argv)
    if ns.cmd == "serve":
        return serve(ns.config)
    if ns.cmd == "status":
        print(json.dumps(status(ns.config)))
        return 0
    try:
        rec = switch(ns.config, ns.cmd, getattr(ns, "variant", None))
    except ValueError as exc:
        print(f"contextmd-cue {ns.cmd}: {exc}", file=sys.stderr)
        return 1
    rec["restart"] = "skipped" if ns.no_restart else restart()
    print(json.dumps(record(load_config(ns.config), rec)))
    return 0 if rec["restart"] in ("ok", "skipped") else 1
