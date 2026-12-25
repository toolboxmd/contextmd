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

Knowledge cascade (#111): a variant may name an opt-in ``cascade`` {``gate_variant``, ``gate_min``, ``top_m``,
``max_knowledge_cards``} in ``service.json``. It acts only on the admitted knowledge cards of card-bearing
requests; pinned entries are never gated, narrowed or capped, and requests without cards are answered exactly as
without it. With ``gate_variant`` (another variant without a cascade of its own; ``gate_min`` and ``top_m``
required), that model scores the admitted knowledge cards first, in the same GPU slot: if their maximum is below
``gate_min`` the primary model scores only the pinned entries (none means no forward pass), otherwise it scores the
pinned entries and the ``top_m`` best cards in one pass. Without one (``gate_min`` or ``max_knowledge_cards``
required, ``top_m`` refused), one forward pass runs as usual and ``gate_min`` applies to its own knowledge maximum.
Then ``max_knowledge_cards`` keeps only the best remaining cards. Every rank breaks ties by received order. A card
the cascade drops is absent from ``scored_ids`` and gets the pruned score, so ``entries_scored`` stays
``len(scored_ids)``. The card reply adds ``cascade_gate_open``, ``cascade_gate_max``, ``cascade_gate_ms`` (also part
of ``ms``), ``cascade_promoted`` and ``cascade_capped_out``. Each model plans its own cards before the GPU gate and
the primary pass reuses its planned token lists; a gate model failure or a non-finite score is HTTP 500
``{"error": ..., "stage": "gate" | "primary"}``.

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
from dataclasses import dataclass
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
        raw_max = spec.get("max_scored")
        if raw_max is None:
            self.max_scored: int | None = None
        elif isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 0:
            raise ValueError("max_scored must be a non-negative integer or null")
        else:
            self.max_scored = None if raw_max == 0 else raw_max
        self.stage2_contract, self.policies = _stage2(vid, spec)
        self.cascade = _cascade(vid, spec)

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


CASCADE_KEYS = ("gate_variant", "gate_min", "top_m", "max_knowledge_cards")


@dataclass(frozen=True)
class Cascade:
    """A variant's opt-in knowledge cascade (#111). Only knowledge cards are gated, narrowed or capped.

    ``gate_variant`` set: that variant scores the admitted knowledge cards first; the knowledge gate opens when
    their maximum is at least ``gate_min``, and then only the ``top_m`` best of them reach this variant's scorer.
    ``gate_variant`` None: one forward pass on this variant's scorer, and ``gate_min`` (if set) is applied to the
    maximum of its own knowledge scores. Either way ``max_knowledge_cards`` (if set) keeps at most that many of
    the best remaining knowledge cards. Ties always go to the card received first.
    """

    gate_variant: str | None = None
    gate_min: float | None = None
    top_m: int | None = None
    max_knowledge_cards: int | None = None


def _positive_int(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _cascade(vid: str, spec: dict) -> Cascade | None:
    """The variant's ``Cascade``, or None when it has no ``cascade`` key. Raises ValueError.

    Contradictions are refused rather than ignored: ``top_m`` needs a ``gate_variant``, a ``gate_variant`` needs
    both ``gate_min`` and ``top_m``, and a single-model cascade needs ``gate_min`` or ``max_knowledge_cards``.
    That ``gate_variant`` names a variant without a cascade of its own is checked by ``load_config``.
    """
    if "cascade" not in spec:
        return None
    raw = spec["cascade"]
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{vid}: cascade must be a non-empty object")
    unknown = sorted(str(k) for k in raw if k not in CASCADE_KEYS)
    if unknown:
        raise ValueError(f"{vid}: cascade has unknown keys {unknown} (allowed: {', '.join(CASCADE_KEYS)})")
    gate_variant = raw.get("gate_variant")
    gate_min = raw.get("gate_min")
    top_m = raw.get("top_m")
    cap = raw.get("max_knowledge_cards")
    if gate_variant is not None:
        if not _clean_name(gate_variant):
            raise ValueError(f"{vid}: cascade.gate_variant must be non-empty text without control characters or "
                             "surrounding whitespace, or null")
        if gate_variant == vid:
            raise ValueError(f"{vid}: cascade.gate_variant must name another variant (null means single-model)")
    if gate_min is not None and not _finite(gate_min):
        raise ValueError(f"{vid}: cascade.gate_min must be a finite number or null")
    if top_m is not None and not _positive_int(top_m):
        raise ValueError(f"{vid}: cascade.top_m must be a positive integer or null")
    if cap is not None and not _positive_int(cap):
        raise ValueError(f"{vid}: cascade.max_knowledge_cards must be a positive integer or null")
    if gate_variant is not None:
        if gate_min is None or top_m is None:
            raise ValueError(f"{vid}: cascade with a gate_variant needs both gate_min and top_m")
    else:
        if top_m is not None:
            raise ValueError(f"{vid}: cascade.top_m needs a gate_variant")
        if gate_min is None and cap is None:
            raise ValueError(f"{vid}: cascade without a gate_variant needs gate_min or max_knowledge_cards")
    return Cascade(gate_variant, None if gate_min is None else float(gate_min), top_m, cap)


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
    variants = {vid: Variant(vid, spec) for vid, spec in cfg["variants"].items()}
    for vid, v in variants.items():  # a gate is one plain variant: it exists and has no cascade of its own
        gid = None if v.cascade is None else v.cascade.gate_variant
        if gid is None:
            continue
        if gid not in variants:
            raise ValueError(f"{path}: {vid}: cascade.gate_variant {gid!r} is not in variants")
        if variants[gid].cascade is not None:
            raise ValueError(f"{path}: {vid}: cascade.gate_variant {gid!r} has a cascade itself")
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
    if "max_scored" not in req:
        req_max_scored = None
    else:
        raw_max = req["max_scored"]
        if raw_max is None:
            req_max_scored = 0
        elif isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 0:
            raise ValueError("max_scored must be a non-negative integer or null")
        else:
            req_max_scored = raw_max
    return {"items": pairs, "entries": entries, "moment": moment, "deadline_ms": float(deadline),
            "prefilter_top_k": req_top_k, "max_scored": req_max_scored}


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


class CascadeFailure(Exception):
    """A cascade step whose result cannot be trusted: HTTP 500 with this body, and nothing is scored."""

    def __init__(self, error: str, stage: str):
        self.body = {"error": error, "stage": stage}
        super().__init__(f"{stage}: {error}")


def _no_docs_info(scorer, pre) -> dict:
    """What ``qwen.Scorer.score`` returns as info for no docs, without calling it: no sequence is run."""
    prefix_ids, cut = pre
    return {"window_tokens": len(prefix_ids) - len(scorer.pre) - len(scorer.head), "window_cut": cut,
            "sequences": 0}


def run_cascade(cascade: Cascade, entries: list[dict], text: str, plan, gate_plan, score, gate_scorer,
                scorer):
    """Score one admitted card request through ``cascade``, inside the GPU gate. Nothing is encoded here.

    ``plan`` is ``routing.plan(entries, text, scorer)``; ``gate_plan`` is ``routing.plan`` of the admitted
    knowledge cards alone on ``gate_scorer`` (None when there is no gate scorer or no admitted knowledge card).
    ``score`` is the bound ``scorer.score``; with nothing to score it is not called at all.
    Pinned entries are always scored and kept. Returns ``(selected_idx, scores, info, fields)``: the kept
    entries in received order, their primary scores, the primary ``score`` info and the additive reply keys.
    Raises ``CascadeFailure`` (HTTP 500); a ``score`` failure propagates as in the single-stage path.
    """
    pos = {i: k for k, i in enumerate(plan.selected)}
    pinned = [i for i in plan.selected if "card" not in entries[i]]
    knowledge = [i for i in plan.selected if "card" in entries[i]]
    gate_ms = 0.0
    if cascade.gate_variant is None:  # one forward pass, exactly as without a cascade
        primary_idx = plan.selected
        if primary_idx:
            scores, info = score(text, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
        else:
            scores, info = [], _no_docs_info(scorer, plan.pre)
    else:
        gate_max, kept = None, []
        gate_admitted = [] if gate_plan is None else [knowledge[j] for j in gate_plan.selected]
        if gate_admitted:
            t = time.monotonic()
            try:
                gate_scores, _ = gate_scorer.score(text, gate_plan.docs, pre=gate_plan.pre,
                                                   doc_tokens=gate_plan.doc_tokens)
            except Exception as exc:  # out of memory on the gate model answers 500, never a silent fallback
                raise CascadeFailure(type(exc).__name__, "gate") from exc
            gate_ms = (time.monotonic() - t) * 1000
            gate_scores = list(gate_scores)
            if len(gate_scores) != len(gate_admitted):
                raise CascadeFailure("score_count", "gate")
            if not all(_finite(s) for s in gate_scores):
                raise CascadeFailure("non_finite_score", "gate")
            gate_max = max(gate_scores)
            if gate_max >= cascade.gate_min:  # the top_m best by gate score; ties go to the earlier card
                ranked = sorted(zip(gate_scores, gate_admitted), key=lambda p: (-p[0], p[1]))
                kept = sorted(i for _, i in ranked[:cascade.top_m])
        # A subset of the planned pack: the already-encoded token lists, in received order, one sequence.
        primary_idx = sorted(pinned + kept)
        if primary_idx:
            scores, info = score(text, [plan.docs[pos[i]] for i in primary_idx], pre=plan.pre,
                                 doc_tokens=[plan.doc_tokens[pos[i]] for i in primary_idx])
        else:  # gate closed and nothing pinned: no primary call, no forward pass
            scores, info = [], _no_docs_info(scorer, plan.pre)
    scores = list(scores)
    if len(scores) != len(primary_idx):
        raise CascadeFailure("score_count", "primary")
    if not all(_finite(s) for s in scores):  # pinned and knowledge alike: every reply score is a real number
        raise CascadeFailure("non_finite_score", "primary")
    primary = dict(zip(primary_idx, scores))
    if cascade.gate_variant is None:
        gate_max = max((primary[i] for i in knowledge), default=None)
        gate_open = gate_max is not None and (cascade.gate_min is None or gate_max >= cascade.gate_min)
        kept = knowledge if gate_open else []
    else:
        gate_open = gate_max is not None and gate_max >= cascade.gate_min
    promoted = len(kept)
    capped_out = 0
    cap = cascade.max_knowledge_cards
    if gate_open and cap is not None and len(kept) > cap:  # the best by primary score; ties to the earlier card
        best = sorted(kept, key=lambda i: (-primary[i], i))[:cap]
        capped_out = len(kept) - len(best)
        kept = sorted(best)
    selected = sorted(pinned + kept)
    fields = {"cascade_gate_open": gate_open, "cascade_gate_max": gate_max, "cascade_gate_ms": round(gate_ms, 1),
              "cascade_promoted": promoted, "cascade_capped_out": capped_out}
    return selected, [primary[i] for i in selected], info, fields


def make_server(host: str, port: int, variant: Variant, scorer,
                prefilter_top_k: int | None = None, gate_scorer=None,
                max_scored: int | None = None) -> ThreadingHTTPServer:
    """A server for one variant.

    ``scorer`` is a ``qwen.Scorer``: ``scorer.score(window, docs, pre=None, doc_tokens=None) -> (scores,
    info)`` runs on the GPU, one call at a time, and its tokenizer methods size cards before the gate (card
    requests pass the plan's ``pre`` and ``doc_tokens``, so nothing is encoded in the gate). A bare
    ``score(window, docs)`` callable still serves requests without cards; it answers card-bearing requests
    with 501.

    ``gate_scorer`` is the loaded ``gate_variant`` of ``variant.cascade`` (#111) and is required exactly when
    one is configured: a missing or unexpected one is ValueError here, at startup, never a silent fallback.
    """
    cascade = variant.cascade
    gated = cascade is not None and cascade.gate_variant is not None
    if gated and gate_scorer is None:
        raise ValueError(f"{variant.id}: cascade.gate_variant {cascade.gate_variant!r} needs a gate_scorer")
    if not gated and gate_scorer is not None:
        raise ValueError(f"{variant.id}: a gate_scorer was given but the variant has no cascade.gate_variant")
    if cascade is not None and not (_card_scorer(scorer) and hasattr(scorer, "pre") and hasattr(scorer, "head")):
        raise ValueError(f"{variant.id}: a cascade needs a card scorer (score, prefix, doc, count, suf, pre and head)")
    if gated and not _card_scorer(gate_scorer):
        raise ValueError(f"{variant.id}: the gate_scorer needs score, prefix, doc, count and suf")
    score = scorer.score if callable(getattr(scorer, "score", None)) else scorer
    cards_supported = _card_scorer(scorer)
    gate = _PriorityGate()
    selector = prefilter.Prefilter()
    top_k = variant.prefilter_top_k if prefilter_top_k is None else max(0, int(prefilter_top_k))
    default_max_scored = (variant.max_scored if max_scored is None
                          else (None if int(max_scored) <= 0 else int(max_scored)))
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
            plan = gate_plan = None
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
                knowledge_idx = [i for i in plan.selected if "card" in entries[i]]
                if gated and knowledge_idx:  # the gate model's own cards and prefix, sized before the GPU gate
                    try:
                        gate_plan = routing.plan([entries[i] for i in knowledge_idx], text, gate_scorer)
                    except routing.Rejected as exc:  # its index is into the knowledge slice: name the entry
                        body = dict(exc.body)
                        j = body.get("index")
                        if not isinstance(j, bool) and isinstance(j, int) and 0 <= j < len(knowledge_idx):
                            body["index"] = knowledge_idx[j]
                        return self.reply(400, body)
                    except Exception as exc:
                        return self.reply(500, {"error": type(exc).__name__})
            else:
                all_docs = [e["doc"] for e in entries]
                effective_top_k = top_k if req["prefilter_top_k"] is None else req["prefilter_top_k"]
                effective_max_scored = (default_max_scored if req["max_scored"] is None
                                        else (None if req["max_scored"] == 0 else req["max_scored"]))
                pinned = {i for i, e in enumerate(entries) if e.get("pinned")}
                selected_idx = selector.select(text, all_docs, top_k=effective_top_k, pinned=pinned,
                                               max_scored=effective_max_scored)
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
                cascade_fields = {}
                try:
                    if plan is None:
                        sel_scores, info = score(text, selected_docs)
                    elif cascade is None:
                        sel_scores, info = score(text, selected_docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
                    else:
                        selected_idx, sel_scores, info, cascade_fields = run_cascade(
                            cascade, entries, text, plan, gate_plan, score, gate_scorer, scorer)
                except CascadeFailure as exc:
                    self.reply(500, exc.body)
                    return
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
                out.update(cascade_fields)  # empty unless the variant has a cascade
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


def _shutdown_compile_workers() -> None:
    """Release TorchInductor compile worker processes after warmup so they do not stay resident."""
    try:
        from .qwen import torch
        if torch is None:
            return
        inductor = getattr(torch, "_inductor", None)
        async_compile = getattr(inductor, "async_compile", None)
        shutdown = getattr(async_compile, "shutdown_compile_workers", None)
        if callable(shutdown):
            shutdown()
    except Exception:
        pass


def serve(config_path: Path) -> int:
    cfg = load_config(config_path)
    variant = Variant(cfg["active"], cfg["variants"][cfg["active"]])
    # Inductor reads these at import time. Unit environment takes precedence.
    for key in ("TORCHINDUCTOR_CACHE_DIR", "TORCHINDUCTOR_FX_GRAPH_CACHE", "TORCHINDUCTOR_COMPILE_THREADS"):
        if key in cfg:
            val = str(cfg[key])
            os.environ.setdefault(key, os.path.expanduser(val) if key == "TORCHINDUCTOR_CACHE_DIR" else val)
    os.environ.setdefault("TORCHINDUCTOR_COMPILE_THREADS", "4")
    from .qwen import Scorer

    def load(v):
        s = v.spec
        return Scorer(s["model"], s["instruction"], s.get("adapter"), s.get("quant", "none"), bool(s.get("compile")),
                      attention=v.attention)
    # A cascade's gate_variant (#111) is loaded and warmed beside the active variant before the process binds.
    gid = None if variant.cascade is None else variant.cascade.gate_variant
    gate_variant = None if gid is None else Variant(gid, cfg["variants"][gid])
    t0 = time.time()
    scorer = load(variant)
    gate_scorer = None if gate_variant is None else load(gate_variant)
    loaded = time.time() - t0
    _warmup(scorer, variant)
    if gate_scorer is not None:
        _warmup(gate_scorer, gate_variant)
    _shutdown_compile_workers()
    server = make_server(cfg["host"], int(cfg["port"]), variant, scorer, gate_scorer=gate_scorer)
    started = {"serving": variant.id, "attention": variant.attention, "threshold": variant.threshold,
               "host": cfg["host"], "port": cfg["port"], "load_s": round(loaded, 1),
               "warmup_s": round(time.time() - t0 - loaded, 1)}
    if gid is not None:
        started["gate_variant"] = gid
    print(json.dumps(started), flush=True)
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
