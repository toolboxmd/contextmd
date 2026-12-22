"""Stage-2 calibration and flex-vs-bf16 verification for Cue (#108, Stage A.3 PR 4).

    contextmd-calibrate score --config SERVICE.json --flex-variant ID --ref-variant ID --dataset D.json
                              --log-start-ts T --out-flex F.json --out-ref R.json        (GPU host)
    contextmd-calibrate calibrate --dataset D.json --flex F.json --ref R.json --log-start-ts T
                                  --policy-id ID [--gate-profile release|pilot] [--out-policy P.json]
                                  [--report REPORT.json] [--assign-halves]              (any host, stdlib only)

Two layers:

* ``score_pair`` (GPU): scores identical live windows and V2 card requests through the deployed ``flex_w8a8``
  scorer and the ``sdpa_bf16`` reference with ``routing.plan`` and ``scorer.score``, exactly as ``/score``
  does. Compiled runs sit inside ``torch.compiler.set_stance("fail_on_recompile")``, so a recompile raises;
  every window must score in one sequence. The score files pin the digests of both scorers.
* ``calibrate_and_verify`` (pure, deterministic): checks provenance and parity, replays production delivery
  state (``LABEL_CONTRACT.md:200-225``) on the calibration half, searches the joint four-threshold grid, then
  verifies the frozen tuple on the family-disjoint verification half against both scorers
  (``LABEL_CONTRACT.md:227-245``). The ``knowledge.json`` ``policy`` block is returned only when every gate of
  the active profile passes.

Fail-closed rules: a W4 marker (``w4``, ``w4_dev``, ``fromW4_dev``, ``w-4_holdout``, fullwidth forms, any case;
not ``w40``) in any provenance or identity field, score-file metadata or input path (as given or resolved), a
window received before ``log_start_ts``, a timestamp that is not epoch seconds, a missing decision, an id under
two entry types, a family in both halves or any flex/reference digest, card or ``log_start_ts`` mismatch is an
``InputError``; nothing is calibrated. Insufficient data or eligible support, no feasible tuple, a search counter
the exact replay does not reproduce, flips over 1% at any boundary of either half, a recompile, a second sequence
or any replay violation is a gate failure. Both mean no policy.

Dataset (``contextmd-calibrate-dataset/1``, private, never committed; ``request`` holds transcript text)::

    {"schema": "contextmd-calibrate-dataset/1", "dataset": NAME, "source": NAME,  # received_at: epoch seconds
     "split": ..., "origin": ..., "tags": [...],                       # optional provenance, W4-checked
     "windows": [{"window_id", "family_id", "session_id", "epoch", "run_id", "seq", "received_at",
                  "half": "calibration" | "verification",            # absent everywhere with --assign-halves
                  "input_sha": sha256 of the canonical request JSON,
                  "request": {/score card request},                    # needed to score; optional to calibrate
                  "reads": [{"key", "full"}],                          # reads since the previous hook
                  "blocked_keys": [...], "hook_bytes_used": 0,         # exact-key state at this hook
                  "candidates": [{"id", "type", "grade", "key", "version",
                                  "text" (procedure) | "pointer", "pointer_text", "inline_text" (library)}]}]}

``key`` is the entry's ``target ?? self``; ``grade`` is the adjudicated 0 to 3 grade. Pointer delivery is
``pointer_text`` (default ``Read <pointer> in full.``); a Library inline that does not fit is downgraded to
exactly ``Read <pointer> in full.`` at its rank.
"""

from __future__ import annotations

import bisect
import copy
import errno
import hashlib
import json
import math
import os
import re
import reprlib
import sys
import unicodedata
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

SCHEMA_DATASET = "contextmd-calibrate-dataset/1"
SCHEMA_SCORES = "contextmd-calibrate-scores/1"
SCHEMA_REPORT = "contextmd-calibrate-report/1"
FLEX, REF = "flex_w8a8", "sdpa_bf16"
ROLES = (FLEX, REF)
GRID = tuple(-6.0 + 0.5 * i for i in range(25))  # LABEL_CONTRACT.md:221: -6 to 6 inclusive, step 0.5
HOOK_BYTES, RUN_BYTES = 2000, 8000
MIN_WINDOWS, MIN_HALF = 180, 90
MAX_FLIP_RATE = Fraction(1, 100)
CP_ALPHA, CP_MAX = 0.05, 0.05
RELEASE_MIN_FAMILIES = 100
BOUNDARIES = ("procedure", "library_pointer", "library_inline", "runbook")
# (precision, recall) minima of the release profile, LABEL_CONTRACT.md:229-235
RELEASE_MINIMA = {"procedure": (Fraction(9, 10), Fraction(9, 10)),
                  "library_pointer": (Fraction(9, 10), Fraction(9, 10)),
                  "library_inline": (Fraction(19, 20), Fraction(7, 10)),
                  "runbook": (Fraction(9, 10), Fraction(9, 10))}
HALVES = ("calibration", "verification")
PROFILES = ("release", "pilot")
TYPES = ("procedure", "library", "runbook")
PROVENANCE = ("dataset", "source", "split", "origin", "tags")
IDENTITY = ("window_id", "family_id", "session_id", "run_id", "epoch")  # W4-checked like provenance
MAX_EPOCH_SECONDS = 1e11  # later than year 5138: a larger timestamp is milliseconds, not seconds
POLICY_KEYS = ("policy_id", "adapter", "backend", "instruction_sha", "procedure_min", "library_min",
               "library_inline_min", "runbook_min")
# A W4 marker, matched after NFKC and casefolding: a standalone ``w4`` (``w-4``, ``w_4``, ...), or ``w4`` with a
# split word anywhere inside a name (``fromW4_dev``, ``B3W4_holdout``). ``w40`` and ``aw4`` are not markers.
_W4 = re.compile(r"(?<![a-z0-9])w[-_. ]?4(?![0-9])|w[-_. ]?4[-_. ]?(?:dev|hold[-_. ]?out|splits?|test|eval)",
                 re.ASCII)
_PILOT = re.compile(r"(?:^|[-_.])pilot(?:$|[-_.])", re.ASCII | re.IGNORECASE)
_SHA256 = re.compile(r"[0-9a-f]{64}")

PROCEDURE, LIBRARY, RUNBOOK = 0, 1, 2
TEXT, POINTER, INLINE, DOWNGRADE = "text", "pointer", "inline", "downgrade"
# Counter layout: (tp, fp, fn) for each boundary in BOUNDARIES order, delivered bytes, failed control families,
# byte violations (hooks over 2,000 bytes or runs over 8,000, exact-key bytes included), then per boundary the
# families with an eligible positive pair (eligible support). The search packs each field 64 bits wide into one
# Python integer.
N_FIELDS = 19
BYTES_F, CONTROL_F, VIOLATION_F, SUPPORT_F = 12, 13, 14, 15
FIELDS = tuple(f"{b}_{m}" for b in BOUNDARIES for m in ("tp", "fp", "fn")) + (
    "delivered_bytes", "failed_controls", "byte_violations", *(f"{b}_eligible_families" for b in BOUNDARIES))
_WIDTH = 64
_MASK = (1 << _WIDTH) - 1

_WINDOW_KEYS = frozenset(("window_id", "family_id", "session_id", "epoch", "run_id", "seq", "received_at",
                          "half", "input_sha", "request", "reads", "blocked_keys", "hook_bytes_used",
                          "candidates", "source", "split", "origin", "tags"))
_DATASET_KEYS = frozenset(("schema", "windows", *PROVENANCE))
_CANDIDATE_KEYS = {"procedure": frozenset(("id", "type", "grade", "key", "version", "text")),
                   "library": frozenset(("id", "type", "grade", "key", "version", "pointer", "pointer_text",
                                         "inline_text")),
                   "runbook": frozenset(("id", "type", "grade", "key", "version", "pointer", "pointer_text"))}


class InputError(ValueError):
    """The inputs cannot be used (provenance, freshness, integrity or parity); nothing is calibrated."""


class CalibrationError(RuntimeError):
    """The GPU runner could not produce a valid paired scoring (recompile, second sequence, missing score)."""


# ---- small validators -------------------------------------------------------------------------------------

def _text(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and not any(
        ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or 0xD800 <= ord(c) <= 0xDFFF or c in "\u2028\u2029" for c in v)


def _number(v) -> bool:
    """A finite non-boolean number; an integer too large for a float is not one (never OverflowError)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(float(v))
    except OverflowError:
        return False


def _seconds(v) -> bool:
    """Finite positive epoch seconds; milliseconds (above ``MAX_EPOCH_SECONDS``) are refused by the callers."""
    return _number(v) and v > 0


def _count(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, int) and v >= 0


def _sha(v) -> bool:
    return isinstance(v, str) and _SHA256.fullmatch(v) is not None


def _utf8(s: str, where: str) -> int:
    try:
        return len(s.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise InputError(f"{where}: not encodable as UTF-8") from exc


def canonical_sha(obj) -> str:
    """SHA-256 of sorted-key, compact, ASCII JSON: the input digest both scorers must agree on. A non-finite
    number or anything JSON cannot encode is an InputError."""
    try:
        raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise InputError(f"not canonical JSON ({exc})") from exc
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def instruction_sha(instruction: str) -> str:
    return hashlib.sha256(instruction.encode()).hexdigest()


def _fold(s: str) -> str:
    """NFKC, casefolded, without format characters: fullwidth ``\uff57\uff14`` and ``w\u200b4`` read as ``w4``."""
    s = unicodedata.normalize("NFKC", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Cf")
    return unicodedata.normalize("NFKC", s.casefold())


def names_w4(value) -> bool:
    """True when a value names W4 (``w4``, ``W4-dev``, ``w4_holdout``, ``w4_splits.json``, ``fromW4_dev``,
    ``w-4_holdout``, fullwidth forms, ...). Iterative, so nesting of any depth is scanned."""
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if _W4.search(_fold(v)) is not None:
                return True
        elif isinstance(v, (list, tuple)):
            stack.extend(v)
        elif isinstance(v, dict):
            for k, x in v.items():
                stack.append(k)
                stack.append(x)
    return False


_SHORT = reprlib.Repr(maxlevel=4, maxstring=120, maxother=120)  # a bounded repr for deep or large values


def _refuse_w4(value, where: str) -> None:
    if names_w4(value):
        raise InputError(f"{where} names W4 ({_SHORT.repr(value)}); W4 dev and holdout are never calibration data")


def _guard_identity(obj: dict, where: str) -> None:
    for key in IDENTITY:
        if key in obj:
            _refuse_w4(obj[key], f"{where}: {key}")


def _guard_provenance(obj: dict, where: str, required=()) -> None:
    for key in PROVENANCE:
        if key not in obj:
            if key in required:
                raise InputError(f"{where}: missing provenance {key!r}")
            continue
        v = obj[key]
        if key == "tags":
            if not isinstance(v, list) or not all(_text(t) for t in v):
                raise InputError(f"{where}: tags must be a list of names")
        elif not _text(v):
            raise InputError(f"{where}: {key} must be a non-empty name")
        _refuse_w4(v, f"{where}: {key}")


_ALLOW_MISSING = getattr(os.path, "ALLOW_MISSING", None)  # 3.14, and 3.11 to 3.13 patch releases from mid 2025


def _resolve(path) -> Path:
    """``Path.resolve``, with a symlink loop, direct or in a parent directory, as an InputError on every Python.

    ``Path.resolve`` raises RuntimeError on a loop before 3.13 and nothing from 3.13 on, so where
    ``os.path.ALLOW_MISSING`` exists ``realpath`` raises ELOOP instead; elsewhere ``os.stat`` probes for it."""
    try:
        if _ALLOW_MISSING is not None:
            return Path(os.path.realpath(path, strict=_ALLOW_MISSING))
        resolved = Path(path).resolve(strict=False)
        try:
            os.stat(path)  # ELOOP for a looping parent directory too
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise
        return resolved
    except (OSError, RuntimeError) as exc:
        raise InputError(f"{path}: cannot resolve the path ({exc})") from exc


def guard_path(path) -> None:
    """Refuse an input path that names W4, as given or resolved (relative paths inside a W4 directory and symlinks
    into one), before anything opens it."""
    resolved = str(_resolve(path))
    for form in (str(path), resolved):
        if names_w4(form):
            raise InputError(f"{path}: the path names W4 ({form}); W4 dev and holdout are never calibration data")


def check_seconds(value, what: str) -> float:
    """Finite positive epoch seconds, or InputError; a millisecond timestamp is named as such."""
    if not _seconds(value):
        raise InputError(f"{what} must be finite positive epoch seconds")
    if value > MAX_EPOCH_SECONDS:
        raise InputError(f"{what} {value} is above {MAX_EPOCH_SECONDS:.0e}: expected epoch seconds, not "
                         "milliseconds")
    return float(value)


def check_log_start(log_start_ts) -> float:
    return check_seconds(log_start_ts, "log_start_ts")


# ---- the dataset ------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Candidate:
    id: str
    kind: int  # PROCEDURE, LIBRARY or RUNBOOK
    grade: int
    key: str  # target ?? self
    served_key: tuple  # (id, version): delivered once per context epoch
    text_bytes: int  # procedure text, or pointer delivery for Library and Runbook
    inline_bytes: int | None  # Library inline delivery when inline is eligible
    downgrade_bytes: int  # "Read <pointer> in full."; 0 for procedures


@dataclass(frozen=True)
class Window:
    id: str
    family: str
    session: str
    epoch: object
    run: str
    seq: int
    received_at: float
    half: str | None
    input_sha: str
    reads: tuple  # ((key, full), ...)
    blocked: frozenset
    hook_used: int
    candidates: tuple  # Candidate, in dataset order
    entries: tuple  # ((id, type name), ...) in dataset order


def _candidate(c, where: str) -> tuple[Candidate, str]:
    if not isinstance(c, dict):
        raise InputError(f"{where}: candidate is not an object")
    t = c.get("type")
    if t not in TYPES:
        raise InputError(f"{where}: candidate type must be procedure, library or runbook")
    extra = set(c) - _CANDIDATE_KEYS[t]
    if extra:
        what = "runbook is pointer only" if t == "runbook" and "inline_text" in extra else "unknown keys"
        raise InputError(f"{where}: {what}: {sorted(extra)}")
    if not _text(c.get("id")):
        raise InputError(f"{where}: candidate id must be a non-empty name")
    where = f"{where} {c['id']!r}"
    g = c.get("grade")
    if g is None:
        raise InputError(f"{where}: missing decision (no adjudicated grade)")
    if isinstance(g, bool) or not isinstance(g, int) or not 0 <= g <= 3:
        raise InputError(f"{where}: grade must be an integer 0 to 3")
    if not _text(c.get("key")):
        raise InputError(f"{where}: key (target ?? self) must be a non-empty path")
    version = c.get("version", "")
    if not isinstance(version, str):
        raise InputError(f"{where}: version must be text")
    kind = TYPES.index(t)
    if kind == PROCEDURE:
        if not isinstance(c.get("text"), str) or not c["text"]:
            raise InputError(f"{where}: procedure needs its delivered text")
        return Candidate(c["id"], kind, g, c["key"], (c["id"], version), _utf8(c["text"], where), None, 0), t
    if not _text(c.get("pointer")):
        raise InputError(f"{where}: pointer must be a non-empty path")
    downgrade = f"Read {c['pointer']} in full."
    pointer_text = c.get("pointer_text", downgrade)
    if not isinstance(pointer_text, str) or not pointer_text:
        raise InputError(f"{where}: pointer_text must be non-empty text")
    inline = c.get("inline_text")
    if inline is not None and (not isinstance(inline, str) or not inline):
        raise InputError(f"{where}: inline_text must be non-empty text or null")
    return Candidate(c["id"], kind, g, c["key"], (c["id"], version), _utf8(pointer_text, where),
                     None if inline is None else _utf8(inline, where), _utf8(downgrade, where)), t


def request_entries(request) -> tuple:
    """((id, type), ...) of a V2 card request: pinned entries are procedures, card entries their card type."""
    out = []
    entries = request.get("entries", []) if isinstance(request, dict) else []
    if not isinstance(entries, list):
        raise InputError("request entries must be a list")
    for e in entries:
        if not isinstance(e, dict):
            raise InputError("request entries must be objects")
        card = e.get("card")
        out.append((e.get("id"), "procedure" if e.get("pinned") else
                    card.get("type") if isinstance(card, dict) else None))
    return tuple(out)


def parse_dataset(dataset, log_start_ts, *, require_halves: bool = True, assign: bool = False) -> list[Window]:
    """Validated windows. Provenance and freshness are checked first. Raises InputError."""
    log_start_ts = check_log_start(log_start_ts)
    if not isinstance(dataset, dict):
        raise InputError("dataset is not an object")
    if dataset.get("schema") != SCHEMA_DATASET:
        raise InputError(f"dataset schema must be {SCHEMA_DATASET!r}")
    extra = set(dataset) - _DATASET_KEYS
    if extra:
        raise InputError(f"dataset: unknown keys {sorted(extra)}")
    _guard_provenance(dataset, "dataset", required=("dataset", "source"))
    raw = dataset.get("windows")
    if not isinstance(raw, list) or not raw:
        raise InputError("dataset: windows must be a non-empty list")
    windows, ids, kinds = [], set(), {}
    for i, w in enumerate(raw):
        where = f"window {i}"
        if not isinstance(w, dict):
            raise InputError(f"{where}: not an object")
        if _text(w.get("window_id")):
            where = f"window {w['window_id']!r}"
        _guard_provenance(w, where)
        _guard_identity(w, where)
        extra = set(w) - _WINDOW_KEYS
        if extra:
            raise InputError(f"{where}: unknown keys {sorted(extra)}")
        ts = check_seconds(w.get("received_at"), f"{where}: received_at")
        if ts < log_start_ts:
            raise InputError(f"{where}: received_at {ts} precedes log_start_ts {log_start_ts}; only fresh "
                             "live windows calibrate")
        for key in ("window_id", "family_id", "session_id", "run_id"):
            if not _text(w.get(key)):
                raise InputError(f"{where}: {key} must be a non-empty name")
        if w["window_id"] in ids:
            raise InputError(f"{where}: duplicate window_id")
        ids.add(w["window_id"])
        epoch = w.get("epoch")
        if not (_text(epoch) or _count(epoch)):
            raise InputError(f"{where}: epoch must be a name or a non-negative integer")
        if not _count(w.get("seq")):
            raise InputError(f"{where}: seq must be a non-negative integer")
        half = w.get("half")
        if assign:
            if half is not None:
                raise InputError(f"{where}: --assign-halves needs windows without half")
        elif half is not None or require_halves:
            if half not in HALVES:
                raise InputError(f"{where}: half must be calibration or verification")
        if not _sha(w.get("input_sha")):
            raise InputError(f"{where}: input_sha must be 64 lowercase hex digits")
        reads = w.get("reads", [])
        if not isinstance(reads, list) or not all(
                isinstance(r, dict) and set(r) == {"key", "full"} and _text(r["key"]) and isinstance(r["full"], bool)
                for r in reads):
            raise InputError(f"{where}: reads must be a list of {{key, full}}")
        blocked = w.get("blocked_keys", [])
        if not isinstance(blocked, list) or not all(_text(k) for k in blocked):
            raise InputError(f"{where}: blocked_keys must be a list of paths")
        used = w.get("hook_bytes_used", 0)
        if not _count(used) or used > HOOK_BYTES:
            raise InputError(f"{where}: hook_bytes_used must be an integer 0 to {HOOK_BYTES}")
        cands = w.get("candidates")
        if not isinstance(cands, list) or not cands:
            raise InputError(f"{where}: candidates must be a non-empty list")
        parsed, entries, seen = [], [], set()
        for c in cands:
            cand, t = _candidate(c, where)
            if cand.id in seen:
                raise InputError(f"{where}: duplicate candidate {cand.id!r}")
            seen.add(cand.id)
            # One id is one entry everywhere: served state is keyed by (id, version), and the search splits the
            # three types apart, so an id under two types would couple them.
            if kinds.setdefault(cand.id, t) != t:
                raise InputError(f"{where}: candidate {cand.id!r} is a {t} here and a {kinds[cand.id]} in "
                                 "another window; an id names one entry type")
            parsed.append(cand)
            entries.append((cand.id, t))
        if "request" in w:
            if canonical_sha(w["request"]) != w["input_sha"]:
                raise InputError(f"{where}: input_sha is not the digest of its request")
            try:
                listed = request_entries(w["request"])
            except InputError as exc:
                raise InputError(f"{where}: {exc}") from exc
            if sorted(listed, key=repr) != sorted(entries, key=repr):
                raise InputError(f"{where}: candidates are not exactly the request's entries")
        windows.append(Window(w["window_id"], w["family_id"], w["session_id"], epoch, w["run_id"], w["seq"],
                              float(ts), half, w["input_sha"], tuple((r["key"], r["full"]) for r in reads),
                              frozenset(blocked), used, tuple(parsed), tuple(entries)))
    if assign:
        windows = assign_halves(windows)
    _check_structure(windows)
    return windows


def assign_halves(windows: list[Window]) -> list[Window]:
    """Whole families alternate between the halves in SHA-256 order of ``cue-b32:`` + family id."""
    fams = sorted({w.family for w in windows}, key=lambda f: hashlib.sha256(f"cue-b32:{f}".encode()).hexdigest())
    half = {f: HALVES[i % 2] for i, f in enumerate(fams)}
    return [Window(**{**{k: getattr(w, k) for k in Window.__dataclass_fields__}, "half": half[w.family]})
            for w in windows]


def _check_structure(windows: list[Window]) -> None:
    session_family, family_half = {}, {}
    for w in windows:
        if session_family.setdefault(w.session, w.family) != w.family:
            raise InputError(f"session {w.session!r} spans families {session_family[w.session]!r} and "
                             f"{w.family!r}; delivery state must stay inside one family")
        if w.half is not None and family_half.setdefault(w.family, w.half) != w.half:
            raise InputError(f"family {w.family!r} is in both halves; halves must be family-disjoint")
    for session in _sessions(windows).values():
        seqs = [w.seq for w in session]
        if len(set(seqs)) != len(seqs):
            raise InputError(f"session {session[0].session!r}: duplicate seq")
        runs: dict = {}
        for w in session:
            runs[w.run] = runs.get(w.run, 0) + w.hook_used
            if runs[w.run] > RUN_BYTES:
                raise InputError(f"session {w.session!r} run {w.run!r}: hook_bytes_used exceed {RUN_BYTES} bytes")
        for attr in ("epoch", "run"):
            done, last = set(), object()
            for w in session:
                v = getattr(w, attr)
                if v != last:
                    if v in done:
                        raise InputError(f"session {w.session!r}: {attr} {v!r} recurs after another; each "
                                         f"{attr} is one contiguous span")
                    done.add(v)
                    last = v


def _sessions(windows) -> dict:
    out = {}
    for w in windows:
        out.setdefault(w.session, []).append(w)
    for s in out.values():
        s.sort(key=lambda w: w.seq)
    return out


# ---- score files ------------------------------------------------------------------------------------------

def _check_digests(d, role: str) -> dict:
    if not isinstance(d, dict):
        raise InputError(f"{role}: digests must be an object")
    for key in ("variant", "model", "adapter", "quant", "attention", "backend"):
        if not _text(d.get(key)):
            raise InputError(f"{role}: digests.{key} must be a non-empty name")
    if not _sha(d.get("instruction_sha")):
        raise InputError(f"{role}: digests.instruction_sha must be 64 lowercase hex digits")
    if not isinstance(d.get("compile"), bool):
        raise InputError(f"{role}: digests.compile must be a boolean")
    if "recompiles" not in d:
        raise InputError(f"{role}: digests.recompiles is missing (a non-negative integer, or null when unproven)")
    if d["recompiles"] is not None and not _count(d["recompiles"]):
        raise InputError(f"{role}: digests.recompiles must be a non-negative integer or null")
    if not _count(d.get("sequences_max")):
        raise InputError(f"{role}: digests.sequences_max must be a non-negative integer")
    if d["backend"] != d["attention"]:
        raise InputError(f"{role}: digests.backend and attention differ")
    want = {FLEX: ("flex", "w8a8"), REF: ("sdpa", "none")}[role]
    if (d["backend"], d["quant"]) != want:
        raise InputError(f"{role}: needs backend {want[0]!r} and quant {want[1]!r}, got {d['backend']!r} and "
                         f"{d['quant']!r}")
    if role == FLEX and d["compile"] is not True:
        raise InputError(f"{FLEX}: flex attention is compiled")
    return d


def parse_scores(doc, role: str, windows: list[Window], dataset_name: str, log_start_ts=None) -> dict:
    """``{"digests", "log_start_ts", "scores": {window: {id: score}}, "entries": {window: [(id, type,
    card_hash)]}, "sequences": {window: n}}`` of one validated score file. Raises InputError.

    The file's ``log_start_ts`` (the scoring run's cut-off) is required and, when ``log_start_ts`` is given, must
    be exactly it. Library and Runbook entries carry their 64-hex ``card_hash``; procedures carry none."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_SCORES:
        raise InputError(f"{role}: score file schema must be {SCHEMA_SCORES!r}")
    if doc.get("role") != role:
        raise InputError(f"{role}: score file role is {doc.get('role')!r}")
    _guard_provenance({k: doc[k] for k in PROVENANCE if k in doc}, f"{role} score file", required=("dataset",))
    if doc["dataset"] != dataset_name:
        raise InputError(f"{role}: scored dataset {doc['dataset']!r} is not {dataset_name!r}")
    if "log_start_ts" not in doc:
        raise InputError(f"{role}: score file has no log_start_ts provenance")
    scored_from = check_seconds(doc["log_start_ts"], f"{role}: score file log_start_ts")
    if log_start_ts is not None and scored_from != check_log_start(log_start_ts):
        raise InputError(f"{role}: scored with log_start_ts {scored_from}, not this calibration's "
                         f"{float(log_start_ts)}")
    _refuse_w4({k: v for k, v in doc.items() if k not in ("records", *PROVENANCE)}, f"{role} score file metadata")
    digests = _check_digests(doc.get("digests"), role)
    records = doc.get("records")
    if not isinstance(records, list):
        raise InputError(f"{role}: records must be a list")
    by_id = {w.id: w for w in windows}
    scores, entries, sequences = {}, {}, {}
    for r in records:
        if not isinstance(r, dict) or not isinstance(r.get("window_id"), str):
            raise InputError(f"{role}: every record names its window_id")
        wid = r["window_id"]
        where = f"{role} record {wid!r}"
        if wid in scores:
            raise InputError(f"{where}: duplicate record")
        if wid not in by_id:
            raise InputError(f"{where}: no such window in the dataset")
        w = by_id[wid]
        _refuse_w4({k: v for k, v in r.items() if k != "entries"}, f"{where}: metadata")
        if r.get("input_sha") != w.input_sha:
            raise InputError(f"{where}: input_sha differs from the dataset window")
        if r.get("backend") != digests["backend"] or r.get("variant") != digests["variant"]:
            raise InputError(f"{where}: backend or variant differs from the file digests")
        if r.get("instruction_sha") != digests["instruction_sha"]:
            raise InputError(f"{where}: instruction_sha differs from the file digests")
        if not _count(r.get("sequences")):
            raise InputError(f"{where}: sequences must be a non-negative integer")
        es = r.get("entries")
        if not isinstance(es, list):
            raise InputError(f"{where}: entries must be a list")
        got, listed = {}, []
        for e in es:
            if not isinstance(e, dict) or not isinstance(e.get("id"), str) or e.get("type") not in TYPES:
                raise InputError(f"{where}: each entry needs an id and a type")
            _refuse_w4(e, f"{where}: entry {e['id']!r}")
            if not _number(e.get("score")):
                raise InputError(f"{where}: entry {e['id']!r} has no finite score (missing decision)")
            card_hash = e.get("card_hash")
            if e["type"] == "procedure":
                if card_hash is not None:
                    raise InputError(f"{where}: procedure {e['id']!r} has a card_hash; pinned entries have no card")
            elif not _sha(card_hash):
                raise InputError(f"{where}: {e['type']} {e['id']!r} card_hash must be 64 lowercase hex digits")
            if e["id"] in got:
                raise InputError(f"{where}: duplicate entry {e['id']!r}")
            got[e["id"]] = float(e["score"])
            listed.append((e["id"], e["type"], card_hash))
        if sorted((i, t) for i, t, _ in listed) != sorted(w.entries):
            raise InputError(f"{where}: scored entries are not exactly the window's candidates (missing decision "
                             "or type mismatch)")
        scores[wid], entries[wid], sequences[wid] = got, listed, r["sequences"]
    missing = sorted(set(by_id) - set(scores))
    if missing:
        raise InputError(f"{role}: no record for windows {missing[:5]} (missing decisions)")
    if digests["sequences_max"] != max(sequences.values()):
        raise InputError(f"{role}: digests.sequences_max is not the records' maximum")
    return {"digests": digests, "log_start_ts": scored_from, "scores": scores, "entries": entries,
            "sequences": sequences}


def check_parity(flex: dict, ref: dict) -> None:
    """Identical inputs: model, adapter, instruction and, per window, entries, types and card digests."""
    for key in ("model", "adapter", "instruction_sha"):
        if flex["digests"][key] != ref["digests"][key]:
            raise InputError(f"{FLEX} and {REF} differ in {key}: identical inputs are required")
    if flex["log_start_ts"] != ref["log_start_ts"]:
        raise InputError(f"{FLEX} and {REF} were scored with different log_start_ts ({flex['log_start_ts']} and "
                         f"{ref['log_start_ts']})")
    for wid, listed in flex["entries"].items():
        if ref["entries"][wid] != listed:
            raise InputError(f"window {wid!r}: {FLEX} and {REF} scored different entries or cards")


# ---- production replay ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Hook:
    window: str
    run: str
    epoch: object  # delivered entries are suppressed until the epoch changes
    hook_used: int
    cands: tuple  # ((score, Candidate), ...): input-eligible only, delivery order
    fast: tuple = ()  # the same candidates flattened for replay (see _flat)


def _flat(cands) -> tuple:
    """``(score, kind, served_key, pointer or text bytes, inline bytes or -1, downgrade bytes, counter base,
    grade >= 2, inline-eligible, grade == 3, candidate)`` per candidate, in delivery order."""
    return tuple((score, c.kind, c.served_key, c.text_bytes, -1 if c.inline_bytes is None else c.inline_bytes,
                  c.downgrade_bytes, (0, 3, 9)[c.kind], c.grade >= 2,
                  c.kind == LIBRARY and c.inline_bytes is not None, c.grade == 3, c) for score, c in cands)


@dataclass(frozen=True)
class Family:
    id: str
    sessions: tuple  # (tuple of Hook, ...) per session
    control: bool  # every candidate grade <= 1: a control fails if anything is served on any hook


_NO_EPOCH = object()


def _order(item):
    score, cand = item
    return (cand.kind != PROCEDURE, -score, cand.id)


def prepare(windows: list[Window], scores: dict) -> list[Family]:
    """Families of hooks with input state applied: candidates whose key was fully read earlier in the epoch
    (partial reads never suppress) or is blocked at the hook are dropped; the rest are ordered procedures first,
    then by score descending, ties by id."""
    fams: dict[str, list] = {}
    for session in _sessions(windows).values():
        hooks, epoch, read = [], object(), set()
        for w in session:
            if w.epoch != epoch:
                epoch, read = w.epoch, set()
            read.update(k for k, full in w.reads if full)
            s = scores[w.id]
            cands = sorted(((s[c.id], c) for c in w.candidates if c.key not in read and c.key not in w.blocked),
                           key=_order)
            hooks.append(Hook(w.id, w.run, w.epoch, w.hook_used, tuple(cands), _flat(cands)))
        fams.setdefault(session[0].family, []).append(tuple(hooks))
    control = {}
    for w in windows:
        control[w.family] = control.get(w.family, True) and all(c.grade <= 1 for c in w.candidates)
    return [Family(f, tuple(ss), control[f]) for f, ss in sorted(fams.items())]


def replay(family: Family, t, events=None, rooms=None, used_out=None):
    """Production delivery for thresholds ``t = (procedure_min, library_min, library_inline_min, runbook_min)``.

    Returns ``(counts, bytes, delivered, over)``: ``over`` counts hooks whose bytes, or whose run's bytes so far,
    exceed a cap once every hook's recorded exact-key bytes are added (an earlier delivery can leave a later hook's
    exact-key bytes over the run cap). ``counts`` holds (tp, fp, fn) per boundary over eligible pairs after
    state suppression and before budget cuts (a budget miss is a miss). A score at the threshold fires. Library
    pointer counts either tier, a downgrade is a pointer success only, and the inline boundary covers
    inline-eligible Library entries with grade 3 as positive. ``events`` collects
    ``(window, candidate, score, wanted, got, bytes)`` per eligible pair.

    ``rooms`` replaces each hook's starting room (in hook order) and ``used_out`` collects each hook's delivered
    bytes; ``tabulate`` uses them only where the run budget cannot bind."""
    pm, lm, im, rm = t
    k = -1
    c = [0] * 12
    total = over = 0
    delivered = False
    for session in family.sessions:
        served: set = set()
        run_used: dict = {}
        epoch = _NO_EPOCH
        for hook in session:
            if hook.epoch != epoch:
                served, epoch = set(), hook.epoch
            hu = hook.hook_used
            prior = run_used.get(hook.run, 0)
            room = min(HOOK_BYTES - hu, RUN_BYTES - prior - hu)  # both remainders shrink by the same bytes
            k += 1
            if rooms is not None:
                room = rooms[k]
            used = 0
            for score, kind, sk, tb, ib, db, base, pos, ie, p3, cand in hook.fast:
                if sk in served:
                    continue
                if kind == PROCEDURE:
                    want = TEXT if score >= pm else None
                elif kind == RUNBOOK:
                    want = POINTER if score >= rm else None
                elif ie and score >= im:
                    want = INLINE
                else:
                    want = POINTER if score >= lm else None
                got = None
                nb = 0
                if want is not None:
                    nb = ib if want is INLINE else tb
                    if nb <= room:
                        got = want
                    elif want is INLINE and db <= room:
                        got, nb = DOWNGRADE, db
                    if got is None:
                        nb = 0
                    else:
                        room -= nb
                        used += nb
                        served.add(sk)
                        delivered = True
                if got is not None:
                    c[base if pos else base + 1] += 1
                elif pos:
                    c[base + 2] += 1
                if ie:
                    if got is INLINE:
                        c[6 if p3 else 7] += 1
                    elif p3:
                        c[8] += 1
                if events is not None:
                    events.append((hook.window, cand, score, want, got, nb))
            total += used
            run_used[hook.run] = prior + hu + used
            over += (hu + used > HOOK_BYTES) + (prior + hu + used > RUN_BYTES)
            if used_out is not None:
                used_out.append(used)
    return c, total, delivered, over


def audit(windows: list[Window], scores: dict, t, events) -> dict:
    """Independent check of one replay's deliveries against the raw windows: byte caps, state and eligibility.

    Returns violation counts ``{"byte", "state", "eligibility"}``; all must be zero."""
    pm, lm, im, rm = t
    out = {"byte": 0, "state": 0, "eligibility": 0}
    by_window: dict = {}
    for wid, cand, score, want, got, nb in events:
        if got is not None:
            by_window.setdefault(wid, []).append((cand, score, got, nb))
    for session in _sessions(windows).values():
        epoch, read, served, run_bytes = object(), set(), set(), {}
        for w in session:
            if w.epoch != epoch:
                epoch, read, served = w.epoch, set(), set()
            read.update(k for k, full in w.reads if full)
            hook = w.hook_used
            run_bytes[w.run] = run_bytes.get(w.run, 0) + w.hook_used
            last = None
            for cand, score, got, nb in by_window.get(w.id, []):
                hook += nb
                run_bytes[w.run] += nb
                if cand.key in read or cand.key in w.blocked or cand.served_key in served:
                    out["state"] += 1
                served.add(cand.served_key)
                if scores[w.id][cand.id] != score:
                    out["eligibility"] += 1
                rank = (cand.kind != PROCEDURE, -score, cand.id)
                if last is not None and rank < last:
                    out["eligibility"] += 1
                last = rank
                legal = {PROCEDURE: got == TEXT and score >= pm and nb == cand.text_bytes,
                         RUNBOOK: got == POINTER and score >= rm and nb == cand.text_bytes}.get(cand.kind)
                if cand.kind == LIBRARY:
                    eligible = cand.inline_bytes is not None
                    if got == INLINE:
                        legal = eligible and score >= im and nb == cand.inline_bytes
                    elif got == DOWNGRADE:
                        legal = eligible and score >= im and nb == cand.downgrade_bytes
                    else:
                        legal = got == POINTER and score >= lm and not (eligible and score >= im) \
                            and nb == cand.text_bytes
                if not legal:
                    out["eligibility"] += 1
            if hook > HOOK_BYTES:
                out["byte"] += 1
            if run_bytes[w.run] > RUN_BYTES:
                out["byte"] += 1
    return out


# ---- the joint grid search --------------------------------------------------------------------------------

def valid_indices(n: int):
    """Grid index tuples (procedure, library, library inline, runbook) with library strictly below inline, in
    the order both tabulations yield them."""
    for jp in range(n):
        for jl in range(n):
            for ji in range(jl + 1, n):
                for jr in range(n):
                    yield jp, jl, ji, jr


def _pack(values, offset=0) -> int:
    v = 0
    for i, x in enumerate(values):
        if x:
            v += x << (_WIDTH * (offset + i))
    return v


def _unpack(v: int) -> list[int]:
    return [(v >> (_WIDTH * i)) & _MASK for i in range(N_FIELDS)]


def _supported(c) -> list[int]:
    """Per boundary, 1 when these counts hold an eligible positive pair (tp + fn > 0)."""
    return [int(c[3 * b] + c[3 * b + 2] > 0) for b in range(4)]


def _family_counts(family: Family, t) -> list[int]:
    c, nb, delivered, over = replay(family, t)
    return c + [nb, int(family.control and delivered), over] + _supported(c)


def tabulate_brute(families: list[Family], grid=GRID):
    """Reference tabulation: a full replay of every family at every valid tuple. Yields (indices, counts)."""
    for idx in valid_indices(len(grid)):
        t = tuple(grid[j] for j in idx)
        acc = [0] * N_FIELDS
        for f in families:
            for i, x in enumerate(_family_counts(f, t)):
                acc[i] += x
        yield idx, acc


def _level(score: float, grid) -> int:
    """The largest grid index whose value the score reaches (it fires there and below); -1 if none."""
    return bisect.bisect_right(grid, score) - 1


def _intervals(levels, n: int) -> list[tuple[int, int]]:
    """Index intervals on one axis inside which the fired set of these levels is constant."""
    cuts = sorted({0, n} | {lv + 1 for lv in levels if lv + 1 < n})
    return list(zip(cuts, cuts[1:]))


def _max_bytes(cand: Candidate) -> int:
    if cand.kind == LIBRARY and cand.inline_bytes is not None:
        return max(cand.inline_bytes, cand.text_bytes)
    return cand.text_bytes


def _fit_bytes(cand: Candidate) -> int:
    """The most a fired candidate needs to be delivered in some form (an inline may downgrade)."""
    if cand.kind == LIBRARY and cand.inline_bytes is not None:
        return max(cand.text_bytes, cand.downgrade_bytes)
    return cand.text_bytes


def budget_free(family: Family) -> bool:
    """True when even every eligible candidate at its largest delivery fits every hook and run budget.

    Then no budget ever cuts, deliveries of the three types are independent and the counts are the sum of one
    replay per type."""
    for session in family.sessions:
        runs: dict = {}
        for hook in session:
            need = hook.hook_used + sum(_max_bytes(c) for _, c in hook.cands)
            runs[hook.run] = runs.get(hook.run, 0) + need
            if need > HOOK_BYTES or runs[hook.run] > RUN_BYTES:
                return False
    return True


def single_fit(family: Family) -> bool:
    """True when any one fired candidate fits its hook while nothing else was delivered in its run.

    Then the first fired candidate is always delivered, so a control family fails exactly when anything
    fires."""
    for session in family.sessions:
        runs: dict = {}
        for hook in session:
            runs[hook.run] = runs.get(hook.run, 0) + hook.hook_used
            room = min(HOOK_BYTES - hook.hook_used, RUN_BYTES - runs[hook.run])
            if any(_fit_bytes(c) > room for _, c in hook.cands):
                return False
    return True


def components(family: Family) -> list[Family]:
    """Independent parts of a family: hooks joined by a shared run (byte budget) or by an entry eligible in both
    within one epoch (delivered once per epoch). Counts of a family are the sums over its parts; the control
    failure is not, and is computed per family."""
    out = []
    for session in family.sessions:
        parent = list(range(len(session)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        first: dict = {}
        for i, hook in enumerate(session):
            for key in [("run", hook.run)] + [("entry", hook.epoch, c.served_key) for _, c in hook.cands]:
                j = first.setdefault(key, i)
                parent[find(i)] = find(j)
        groups: dict = {}
        for i, hook in enumerate(session):
            groups.setdefault(find(i), []).append(hook)
        out.extend(Family(family.id, (tuple(g),), False) for g in groups.values())
    return out


def _axis_levels(family: Family, grid) -> tuple:
    levels = ([], [], [], [])  # procedure, library pointer, library inline, runbook
    for session in family.sessions:
        for hook in session:
            for score, cand in hook.cands:
                lv = _level(score, grid)
                if cand.kind == PROCEDURE:
                    levels[0].append(lv)
                elif cand.kind == RUNBOOK:
                    levels[3].append(lv)
                else:
                    levels[1].append(lv)
                    if cand.inline_bytes is not None:
                        levels[2].append(lv)
    return levels


def _add_joint(cells: list, n: int, family: Family, cuts, grid, value) -> None:
    """Add ``value(replay at each box)`` over the family's box grid to a 4D difference array.

    The family's own table is differenced along each axis, so each box adds once at its lower corner and the
    final prefix sum restores the table at every grid tuple."""
    table = []
    for bp in cuts[0]:
        for bl in cuts[1]:
            for bi in cuts[2]:
                for br in cuts[3]:
                    table.append(value(replay(family, (grid[bp[0]], grid[bl[0]], grid[bi[0]], grid[br[0]]))))
    _difference_into(cells, n, cuts, table)


def run_cap_slack(family: Family) -> bool:
    """True when no run has more than four hooks: four full hooks are 8,000 bytes, so the run cap never binds (and
    no run can go over it) and each hook starts with its own 2,000 bytes less exact-key bytes."""
    for session in family.sessions:
        runs: dict = {}
        for hook in session:
            runs[hook.run] = runs.get(hook.run, 0) + HOOK_BYTES
            if runs[hook.run] > RUN_BYTES:
                return False
    return True


def _knowledge_need(family: Family, lm: float, im: float, rm: float) -> tuple:
    """Per hook, the most bytes the knowledge that fires at these thresholds could take (served state ignored)."""
    out = []
    for session in family.sessions:
        for hook in session:
            need = 0
            for score, kind, _, tb, ib, _, _, _, ie, _, _ in hook.fast:
                if kind == RUNBOOK:
                    if score >= rm:
                        need += tb
                elif kind == LIBRARY:
                    if ie and score >= im:
                        need += ib if ib > tb else tb
                    elif score >= lm:
                        need += tb
            out.append(need)
    return tuple(out)


def _difference_into(cells: list, n: int, cuts, table: list) -> None:
    """Difference a part's box table along each axis and add each box once at its lower corner."""
    dims = [len(c) for c in cuts]
    stride = 1
    for axis in (3, 2, 1, 0):
        block = stride * dims[axis]
        for start in range(0, len(table), block):
            for i in range(start + block - 1, start + stride - 1, -1):
                table[i] -= table[i - stride]
        stride = block
    i = 0
    for bp in cuts[0]:
        for bl in cuts[1]:
            for bi in cuts[2]:
                base = ((bp[0] * n + bl[0]) * n + bi[0]) * n
                for br in cuts[3]:
                    if table[i]:
                        cells[base + br[0]] += table[i]
                    i += 1


def _only(part: Family, procedures: bool) -> Family:
    """The part with only its procedure candidates, or only its knowledge candidates, at every hook."""
    def keep(hook):
        fast = tuple(x for x in hook.fast if (x[1] == PROCEDURE) == procedures)
        return Hook(hook.window, hook.run, hook.epoch, hook.hook_used, (), fast)
    return Family(part.id, tuple(tuple(keep(h) for h in session) for session in part.sessions), part.control)


def _add_split(cells: list, n: int, part: Family, cuts, grid) -> None:
    """A part whose run cap cannot bind, split exactly at the procedure-first order.

    Procedures run first at every hook, so their deliveries (and served state) depend on procedure_min alone.
    Knowledge then depends on it only through the room procedures leave at each hook, and not at all once that
    room covers everything that could fire, so knowledge replays are shared through the clipped room vector."""
    inf = math.inf
    base_room = [HOOK_BYTES - h.hook_used for session in part.sessions for h in session]
    ppart, kpart = _only(part, True), _only(part, False)
    procs = []
    for a, _ in cuts[0]:
        used: list = []
        c, nb, _, _ = replay(ppart, (grid[a], inf, inf, inf), used_out=used)
        procs.append((_pack(c[0:3]) + _pack([nb], BYTES_F), tuple(r - u for r, u in zip(base_room, used))))
    nk = len(cuts[1]) * len(cuts[2]) * len(cuts[3])
    table = [0] * (len(cuts[0]) * nk)
    k = 0
    for bl in cuts[1]:
        for bi in cuts[2]:
            for br in cuts[3]:
                t = (inf, grid[bl[0]], grid[bi[0]], grid[br[0]])
                need = _knowledge_need(kpart, t[1], t[2], t[3])
                memo: dict = {}
                for ip, (pv, rho) in enumerate(procs):
                    eff = tuple(r if r < q else q for r, q in zip(rho, need))
                    v = memo.get(eff)
                    if v is None:
                        c, nb, _, _ = replay(kpart, t, rooms=eff)
                        v = memo[eff] = _pack(c[3:12], 3) + _pack([nb], BYTES_F)
                    table[ip * nk + k] = pv + v
                k += 1
    _difference_into(cells, n, cuts, table)


def _counts_value(result) -> int:
    c, nb, _, over = result
    return _pack(c) + _pack([nb, 0, over], BYTES_F)


def _control_value(result) -> int:
    return _pack([int(result[2])], CONTROL_F)


def _prefix4(cells: list, n: int) -> None:
    size = n ** 4
    for stride in (n ** 3, n ** 2, n, 1):
        block = stride * n
        for start in range(0, size, block):
            for i in range(start + stride, start + block):
                cells[i] += cells[i - stride]


def _positive(x) -> tuple:
    """Boundaries at which one flattened candidate is a positive pair."""
    kind, pos, ie, p3 = x[1], x[7], x[8], x[9]
    out = ((0, 1, 3)[kind],) if pos else ()
    return out + (2,) if ie and p3 else out


def support_split(family: Family) -> tuple:
    """``(static, dynamic)`` boundary sets of a family's eligible support.

    The first occurrence of an entry in an epoch is always eligible (nothing served it before), so a positive
    first occurrence supports its boundary at every tuple (static). A boundary positive only at later occurrences
    is supported exactly when an earlier occurrence was not delivered, which depends on the tuple (dynamic)."""
    static, later = set(), set()
    for session in family.sessions:
        epoch, seen = _NO_EPOCH, set()
        for hook in session:
            if hook.epoch != epoch:
                epoch, seen = hook.epoch, set()
            for x in hook.fast:
                (later if x[2] in seen else static).update(_positive(x))
                seen.add(x[2])
    return static, later - static


def _add_support(cells: list, proc: list, lib: list, rb: list, n: int, family: Family, grid) -> None:
    """Add one family's eligible-support indicators (``SUPPORT_F`` fields).

    Static boundaries add 1 everywhere. Dynamic ones depend only on the components holding their positives; when
    those are budget-free each type replays alone (ids never span types), otherwise they replay jointly."""
    inf = math.inf
    static, dynamic = support_split(family)
    if static:
        cells[0] += _pack([int(b in static) for b in range(4)], SUPPORT_F)
    if not dynamic:
        return
    parts = [p for p in components(family)
             if any(set(_positive(x)) & dynamic for session in p.sessions for h in session for x in h.fast)]
    merged = Family(family.id, tuple(p.sessions[0] for p in parts), False)
    cuts = [_intervals(lv, n) for lv in _axis_levels(merged, grid)]

    def bits(c, owned) -> int:
        # Only the boundaries this replay owns: a type held at inf here delivers nothing, so its later
        # occurrences look eligible and its own replay already adds them.
        return _pack([int(b in owned and c[3 * b] + c[3 * b + 2] > 0) for b in range(4)], SUPPORT_F)
    if not all(budget_free(p) for p in parts):
        _add_joint(cells, n, merged, cuts, grid, lambda r: bits(r[0], dynamic))
        return
    for b, axis, table, t in ((0, 0, proc, lambda v: (v, inf, inf, inf)), (3, 3, rb, lambda v: (inf, inf, inf, v))):
        if b in dynamic:
            for a, z in cuts[axis]:
                v = bits(replay(merged, t(grid[a]))[0], {b})
                for j in range(a, z):
                    table[j] += v
    if dynamic & {1, 2}:
        for a, z in cuts[1]:
            for a2, z2 in cuts[2]:
                v = bits(replay(merged, (inf, grid[a], grid[a2], inf))[0], dynamic & {1, 2})
                for jl in range(a, z):
                    for ji in range(a2, z2):
                        lib[jl * n + ji] += v


def _accumulate(families: list[Family], grid) -> tuple:
    """Difference cells, procedure, Library and Runbook tables of these families (see ``tabulate``)."""
    n = len(grid)
    inf = math.inf
    cells = [0] * n ** 4
    proc, rb = [0] * n, [0] * n
    lib = [0] * (n * n)
    one = _pack([1], CONTROL_F)
    for f in families:
        _add_support(cells, proc, lib, rb, n, f, grid)
        if f.control:
            levels = _axis_levels(f, grid)
            if single_fit(f):  # fails unless nothing fires; with library below inline, pointer covers inline
                cells[0] += one
                lo = (max(levels[0], default=-1) + 1, max(levels[1], default=-1) + 1, 0,
                      max(levels[3], default=-1) + 1)
                if all(x < n for x in lo):
                    cells[((lo[0] * n + lo[1]) * n + lo[2]) * n + lo[3]] -= one
            else:
                _add_joint(cells, n, f, [_intervals(lv, n) for lv in levels], grid, _control_value)
        for part in components(f):
            levels = _axis_levels(part, grid)
            cuts = [_intervals(lv, n) for lv in levels]
            if not budget_free(part):
                if run_cap_slack(part):
                    _add_split(cells, n, part, cuts, grid)
                else:
                    _add_joint(cells, n, part, cuts, grid, _counts_value)
                continue
            for a, b in cuts[0]:  # budget-free: no byte violation is possible
                c, nb, _, _ = replay(part, (grid[a], inf, inf, inf))
                v = _pack(c[0:3]) + _pack([nb], BYTES_F)
                for j in range(a, b):
                    proc[j] += v
            for a, b in cuts[3]:
                c, nb, _, _ = replay(part, (inf, inf, inf, grid[a]))
                v = _pack(c[9:12], 9) + _pack([nb], BYTES_F)
                for j in range(a, b):
                    rb[j] += v
            for a, b in cuts[1]:
                for a2, b2 in cuts[2]:
                    c, nb, _, _ = replay(part, (inf, grid[a], grid[a2], inf))
                    v = _pack(c[3:9], 3) + _pack([nb], BYTES_F)
                    for jl in range(a, b):
                        for ji in range(a2, b2):
                            lib[jl * n + ji] += v
    return cells, proc, lib, rb


def _accumulate_sparse(args) -> tuple:
    cells, proc, lib, rb = _accumulate(*args)
    return {i: v for i, v in enumerate(cells) if v}, proc, lib, rb


def tabulate(families: list[Family], grid=GRID, workers: int = 1):
    """Exact fast tabulation, equal to ``tabulate_brute`` at every valid tuple (unit-tested). Yields
    ``(indices, counts)`` in ``valid_indices`` order.

    Each axis is cut into intervals where a part's fired set is constant, so one replay per box of intervals
    covers every tuple in it. Families split into independent ``components``. A budget-free component is one
    replay per type (procedure, Library pointer x inline, Runbook) and per interval. A component whose run cap
    cannot bind is split at the procedure-first order (``_add_split``); any other is replayed jointly per 4D box.
    Byte violations need a binding run cap, so only joint components count them. A control family fails exactly
    when anything fires if ``single_fit`` holds (one corner of the difference array), otherwise per family box.
    Eligible support is per family (``_add_support``). Counters for the ``N_FIELDS`` fields travel packed in one
    integer per cell.
    ``workers > 1`` spreads families over processes; the integer sums are identical."""
    n = len(grid)
    if workers > 1 and len(families) > 1:
        from concurrent.futures import ProcessPoolExecutor
        chunks = [families[i::workers] for i in range(workers) if families[i::workers]]
        cells, proc, lib, rb = [0] * n ** 4, [0] * n, [0] * (n * n), [0] * n
        with ProcessPoolExecutor(max_workers=len(chunks)) as pool:
            for sparse, p, lb, r in pool.map(_accumulate_sparse, [(c, tuple(grid)) for c in chunks]):
                for i, v in sparse.items():
                    cells[i] += v
                for acc, part in ((proc, p), (lib, lb), (rb, r)):
                    for i, v in enumerate(part):
                        acc[i] += v
    else:
        cells, proc, lib, rb = _accumulate(families, grid)
    _prefix4(cells, n)
    for idx in valid_indices(n):
        jp, jl, ji, jr = idx
        yield idx, _unpack(cells[((jp * n + jl) * n + ji) * n + jr] + proc[jp] + lib[jl * n + ji] + rb[jr])


# ---- statistics -------------------------------------------------------------------------------------------

def _binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p), summed in log space."""
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    lp, lq = math.log(p), math.log1p(-p)
    terms = [math.log(math.comb(n, i)) + i * lp + (n - i) * lq for i in range(k + 1)]
    m = max(terms)
    return min(1.0, math.exp(m) * math.fsum(math.exp(x - m) for x in terms))


def cp_upper(k: int, n: int, alpha: float = CP_ALPHA) -> float:
    """One-sided ``1 - alpha`` Clopper-Pearson upper bound for k failures in n independent trials.

    The p with ``P(X <= k | n, p) = alpha`` (the ``1 - alpha`` quantile of Beta(k + 1, n - k)); closed forms at
    k = 0 (``1 - alpha ** (1 / n)``) and k = n (1), bisection otherwise."""
    if isinstance(k, bool) or isinstance(n, bool) or not isinstance(k, int) or not isinstance(n, int) \
            or n < 1 or not 0 <= k <= n:
        raise ValueError("cp_upper needs integers 0 <= k <= n, n >= 1")
    if k == n:
        return 1.0
    if k == 0:
        return -math.expm1(math.log(alpha) / n)
    lo, hi = k / n, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if mid in (lo, hi):
            break
        if _binom_cdf(k, n, mid) > alpha:
            lo = mid
        else:
            hi = mid
    return hi


def max_control_failures(n: int) -> int:
    """The most failed control families out of n for which the CP95 upper bound stays <= 5%; -1 if none."""
    if n < 1:
        return -1
    k = -1
    while k + 1 <= n and cp_upper(k + 1, n) <= CP_MAX:
        k += 1
    return k


def _min_controls() -> int:
    """The fewest control families whose CP95 bound with zero failures is <= 5% (59)."""
    n = 1
    while max_control_failures(n) < 0:
        n += 1
    return n


def _ratio(num: int, den: int):
    return None if den == 0 else num / den


def boundary_metrics(counts) -> dict:
    out = {}
    for i, b in enumerate(BOUNDARIES):
        tp, fp, fn = counts[3 * i: 3 * i + 3]
        out[b] = {"tp": tp, "fp": fp, "fn": fn, "precision": _ratio(tp, tp + fp), "recall": _ratio(tp, tp + fn),
                  "f1": _ratio(2 * tp, 2 * tp + fp + fn)}
    return out


def tuple_failures(counts, kmax: int, profile: str):
    """Why a tuple's calibration counters are infeasible, lazily, one message per failed gate.

    The one feasibility rule: the search uses it on its tabulated counters and the exact re-check on the exact
    replay. Control failures within the CP95 <= 5% allowance ``kmax``, no byte violation and, in the release
    profile, every boundary's defined precision and recall minima and ``RELEASE_MIN_FAMILIES`` families with an
    eligible positive pair."""
    if kmax < 0:
        yield f"too few control families for a CP95 bound <= {CP_MAX} (at least {_min_controls()} needed)"
    elif counts[CONTROL_F] > kmax:
        yield f"{counts[CONTROL_F]} failed control families, CP95 <= {CP_MAX} allows {kmax}"
    if counts[VIOLATION_F]:
        yield f"{counts[VIOLATION_F]} byte violations"
    if profile != "release":
        return
    for i, b in enumerate(BOUNDARIES):
        tp, fp, fn = counts[3 * i: 3 * i + 3]
        pmin, rmin = RELEASE_MINIMA[b]
        if tp + fp == 0 or tp + fn == 0:
            yield f"{b}: undefined ratio (tp {tp}, fp {fp}, fn {fn})"
        elif tp * pmin.denominator < pmin.numerator * (tp + fp) or tp * rmin.denominator < rmin.numerator * (tp + fn):
            yield f"{b}: precision {tp}/{tp + fp} or recall {tp}/{tp + fn} below {float(pmin)} / {float(rmin)}"
        if counts[SUPPORT_F + i] < RELEASE_MIN_FAMILIES:
            yield f"{b}: {counts[SUPPORT_F + i]} eligible positive families < {RELEASE_MIN_FAMILIES}"


def _f1_sum(counts) -> Fraction:
    total = Fraction(0)
    for i in range(4):
        tp, fp, fn = counts[3 * i: 3 * i + 3]
        if 2 * tp + fp + fn:
            total += Fraction(2 * tp, 2 * tp + fp + fn)
    return total


def choose(table, n_controls: int, profile: str):
    """The best feasible tuple: ``(indices, counts, feasible)``, indices None when nothing is feasible.

    Feasible means ``tuple_failures`` yields nothing. Maximizes the mean of the four F1s (an undefined F1,
    possible only in the pilot profile, counts 0); ties go to fewer failed control families, fewer delivered
    bytes, then the lexicographically largest (procedure, library, library inline, runbook) tuple."""
    kmax = max_control_failures(n_controls)
    best, feasible = None, 0
    for idx, counts in table:
        if next(tuple_failures(counts, kmax, profile), None) is not None:
            continue
        feasible += 1
        key = (_f1_sum(counts), -counts[CONTROL_F], -counts[BYTES_F], idx)
        if best is None or key > best[0]:
            best = (key, idx, counts)
    return (None, None, 0) if best is None else (best[1], best[2], feasible)


# ---- verification -----------------------------------------------------------------------------------------

def _boundaries_of(cand: Candidate, t):
    """The boundaries a candidate is judged at: the inline boundary covers inline-eligible Library entries only."""
    pm, lm, im, rm = t
    if cand.kind == PROCEDURE:
        return (("procedure", pm),)
    if cand.kind == RUNBOOK:
        return (("runbook", rm),)
    if cand.inline_bytes is None:
        return (("library_pointer", lm),)
    return (("library_pointer", lm), ("library_inline", im))


def flips(windows: list[Window], flex: dict, ref: dict, t) -> dict:
    """Fire flips per boundary between the two scorers on every scored pair, at the same thresholds."""
    out = {b: {"flips": 0, "pairs": 0} for b in BOUNDARIES}
    for w in windows:
        fs, rs = flex[w.id], ref[w.id]
        for cand in w.candidates:
            for b, thr in _boundaries_of(cand, t):
                out[b]["pairs"] += 1
                out[b]["flips"] += (fs[cand.id] >= thr) != (rs[cand.id] >= thr)
    for v in out.values():
        v["rate"] = _ratio(v["flips"], v["pairs"])
    return out


def flip_failures(where: str, result: dict) -> list[str]:
    """The flip gate on one half: every boundary needs pairs, and at most 1% of them may flip."""
    out = []
    for b, v in result.items():
        if v["pairs"] == 0:
            out.append(f"{where} {b}: no pairs, flip rate undefined")
        elif Fraction(v["flips"], v["pairs"]) > MAX_FLIP_RATE:
            out.append(f"{where} {b}: {v['flips']}/{v['pairs']} fire flips > 1%")
    return out


def drift(windows: list[Window], flex: dict, ref: dict) -> dict:
    """Score drift, flex minus bf16, over every scored pair, overall and per entry type."""
    groups: dict = {"all": []}
    for w in windows:
        for cand in w.candidates:
            d = flex[w.id][cand.id] - ref[w.id][cand.id]
            groups["all"].append(d)
            groups.setdefault(TYPES[cand.kind], []).append(d)

    def summary(ds):
        if not ds:
            return {"count": 0, "mean_signed": None, "mean_abs": None, "p95_abs": None, "max_abs": None}
        a = sorted(abs(x) for x in ds)
        return {"count": len(ds), "mean_signed": math.fsum(ds) / len(ds), "mean_abs": math.fsum(a) / len(a),
                "p95_abs": a[math.ceil(0.95 * len(a)) - 1], "max_abs": a[-1]}
    return {k: summary(v) for k, v in groups.items()}


def _per_procedure(events) -> dict:
    out: dict = {}
    for _, cand, _, _, got, _ in events:
        if cand.kind != PROCEDURE:
            continue
        m = out.setdefault(cand.id, {"tp": 0, "fp": 0, "fn": 0})
        if got is not None:
            m["tp" if cand.grade >= 2 else "fp"] += 1
        elif cand.grade >= 2:
            m["fn"] += 1
    for m in out.values():
        m.update(precision=_ratio(m["tp"], m["tp"] + m["fp"]), recall=_ratio(m["tp"], m["tp"] + m["fn"]),
                 f1=_ratio(2 * m["tp"], 2 * m["tp"] + m["fp"] + m["fn"]))
    return dict(sorted(out.items()))


def eligible_support(windows: list[Window], events) -> dict:
    """Distinct families with an eligible positive pair per boundary, from the replay's eligible events (after
    full-read, blocked-key and once-per-epoch suppression)."""
    family = {w.id: w.family for w in windows}
    out = {b: set() for b in BOUNDARIES}
    for wid, cand, *_ in events:
        if cand.grade >= 2:
            out[("procedure", "library_pointer", "runbook")[cand.kind]].add(family[wid])
        if cand.kind == LIBRARY and cand.inline_bytes is not None and cand.grade == 3:
            out["library_inline"].add(family[wid])
    return {b: len(v) for b, v in out.items()}


def _evaluate(windows, families, scores, t) -> dict:
    """Delivery metrics, controls, eligible support and audit of one scorer's exact replay at a tuple.

    ``counters`` are the same ``FIELDS`` the search tabulates, here from one full replay per family."""
    events: list = []
    counts = [0] * N_FIELDS
    for f in families:
        c, nb, delivered, over = replay(f, t, events)
        for i, x in enumerate(c + [nb, int(f.control and delivered), over] + _supported(c)):
            counts[i] += x
    n = sum(f.control for f in families)
    failed = counts[CONTROL_F]
    return {"metrics": boundary_metrics(counts), "delivered_bytes": counts[BYTES_F],
            "controls": {"families": n, "failed": failed, "cp95_upper": cp_upper(failed, n) if n else None},
            "eligible_support": eligible_support(windows, events), "counters": dict(zip(FIELDS, counts)),
            "violations": audit(windows, scores, t, events), "per_procedure": _per_procedure(events)}


def positive_families(windows: list[Window]) -> dict:
    """Distinct families with an input-eligible positive pair at each boundary, and control families. Before
    delivery suppression, so an upper bound of the eligible support at any tuple."""
    out = {b: set() for b in BOUNDARIES}
    fams = prepare(windows, {w.id: {c.id: 0.0 for c in w.candidates} for w in windows})
    for f in fams:
        for session in f.sessions:
            for hook in session:
                for _, c in hook.cands:
                    if c.grade >= 2:
                        out[("procedure", "library_pointer", "runbook")[c.kind]].add(f.id)
                    if c.kind == LIBRARY and c.inline_bytes is not None and c.grade == 3:
                        out["library_inline"].add(f.id)
    counts = {b: len(v) for b, v in out.items()}
    counts["controls"] = sum(f.control for f in fams)
    return counts


def _check_policy_id(policy_id, profile: str) -> None:
    """A pilot policy_id carries ``pilot`` as an ASCII-delimited token (``flex-pilot-1``); a release one never
    does. ``copilot`` and the dotless ``p\u0131lot`` are not the token."""
    if not _text(policy_id) or policy_id != policy_id.strip():
        raise InputError("policy_id must be a non-empty name without surrounding whitespace")
    tagged = _PILOT.search(policy_id) is not None
    if profile == "pilot" and not tagged:
        raise InputError("a pilot policy_id must contain the token 'pilot' (delimited by -, _ or .), so the block "
                         "never passes for a release")
    if profile == "release" and tagged:
        raise InputError("a release policy_id must not contain the token 'pilot'")


def _agreement(fast, exact: dict) -> list[str]:
    """Counters on which the search's tabulation and the exact replay disagree; also the exact replay against its
    own events (eligible support) and its independent audit (byte violations)."""
    out = [f"{name} {a} != {exact['counters'][name]}" for name, a in zip(FIELDS, fast)
           if a != exact["counters"][name]]
    for i, b in enumerate(BOUNDARIES):
        if exact["counters"][FIELDS[SUPPORT_F + i]] != exact["eligible_support"][b]:
            out.append(f"{b} eligible families: counters {exact['counters'][FIELDS[SUPPORT_F + i]]} != events "
                       f"{exact['eligible_support'][b]}")
    if exact["counters"]["byte_violations"] != exact["violations"]["byte"]:
        out.append(f"byte violations: replay {exact['counters']['byte_violations']} != audit "
                   f"{exact['violations']['byte']}")
    return out


def calibrate_and_verify(dataset, flex_doc, ref_doc, *, log_start_ts, policy_id: str,
                         gate_profile: str = "release", assign: bool = False, grid=GRID,
                         workers: int = 1) -> dict:
    """The full audit report; ``report["policy"]`` is the ``knowledge.json`` block only when every gate passes.

    Raises InputError when the inputs cannot be used. ``grid`` exists for tests; the contract grid is the
    default and the only one the CLI uses. ``workers`` only spreads the search over processes.

    The chosen tuple is replayed exactly on the calibration half and must reproduce every counter of the search
    and pass the same feasibility rule there; both halves then pass the flip gate, and the verification half the
    delivery gates."""
    if gate_profile not in PROFILES:
        raise InputError(f"gate profile must be one of {PROFILES}")
    _check_policy_id(policy_id, gate_profile)
    windows = parse_dataset(dataset, log_start_ts, assign=assign)
    name = dataset["dataset"]
    flex = parse_scores(flex_doc, FLEX, windows, name, log_start_ts)
    ref = parse_scores(ref_doc, REF, windows, name, log_start_ts)
    check_parity(flex, ref)
    halves = {h: [w for w in windows if w.half == h] for h in HALVES}
    fam = {h: {w.family for w in ws} for h, ws in halves.items()}
    if fam["calibration"] & fam["verification"]:  # parse_dataset already refuses this; kept as a second lock
        raise InputError("halves share families")

    failures: list[str] = []
    profile_release = gate_profile == "release"
    if len(windows) < MIN_WINDOWS:
        failures.append(f"windows: {len(windows)} < {MIN_WINDOWS}")
    for h in HALVES:
        if len(halves[h]) < MIN_HALF:
            failures.append(f"{h} windows: {len(halves[h])} < {MIN_HALF}")
    support = {h: positive_families(ws) if ws else {**{b: 0 for b in BOUNDARIES}, "controls": 0}
               for h, ws in halves.items()}
    for h in HALVES:
        if support[h]["controls"] == 0:
            failures.append(f"{h}: no all-negative control families")
        if profile_release:
            for b in BOUNDARIES:  # input support bounds eligible support from above
                if support[h][b] < RELEASE_MIN_FAMILIES:
                    failures.append(f"{h} {b}: {support[h][b]} positive families < {RELEASE_MIN_FAMILIES}")
            if support[h]["controls"] < RELEASE_MIN_FAMILIES:
                failures.append(f"{h}: {support[h]['controls']} control families < {RELEASE_MIN_FAMILIES}")
    for role, doc in ((FLEX, flex), (REF, ref)):
        rec = doc["digests"]["recompiles"]
        if rec != 0:
            failures.append(f"{role}: recompiles {rec!r}, must be proven 0")
        bad = sorted(wid for wid, s in doc["sequences"].items() if s != 1)
        if bad:
            failures.append(f"{role}: {len(bad)} windows not scored in exactly one sequence ({bad[:3]})")

    cal_fams = prepare(halves["calibration"], flex["scores"])
    n_controls = sum(f.control for f in cal_fams)
    idx, cal_counts, feasible = choose(tabulate(cal_fams, grid, workers), n_controls, gate_profile)
    report = {
        "schema": SCHEMA_REPORT, "gate_profile": gate_profile, "passed": False, "release_gate_passed": False,
        "failures": failures,
        "inputs": {"dataset": name, "log_start_ts": float(log_start_ts), "windows": len(windows),
                   **{f"{h}_windows": len(halves[h]) for h in HALVES},
                   **{f"{h}_families": len(fam[h]) for h in HALVES}, "support": support},
        "digests": {FLEX: copy.deepcopy(flex["digests"]), REF: copy.deepcopy(ref["digests"])},
        "grid": {"min": grid[0], "max": grid[-1], "values": len(grid),
                 "tuples": sum(1 for _ in valid_indices(len(grid))), "feasible": feasible},
        "chosen": None, "calibration": None, "verification": None, "policy": None,
    }
    if idx is None:
        failures.append("calibration: no feasible threshold tuple")
        return report
    t = tuple(grid[j] for j in idx)
    report["chosen"] = dict(zip(POLICY_KEYS[4:], t))
    cal = _evaluate(halves["calibration"], cal_fams, flex["scores"], t)
    exact = list(cal["counters"].values())
    cal["objective_mean_f1"] = float(_f1_sum(exact) / 4)
    cal["flips"] = flips(halves["calibration"], flex["scores"], ref["scores"], t)
    cal["drift"] = drift(halves["calibration"], flex["scores"], ref["scores"])
    report["calibration"] = cal
    ver = {role: _evaluate(halves["verification"], prepare(halves["verification"], doc["scores"]), doc["scores"], t)
           for role, doc in ((FLEX, flex), (REF, ref))}
    ver["flips"] = flips(halves["verification"], flex["scores"], ref["scores"], t)
    ver["drift"] = drift(halves["verification"], flex["scores"], ref["scores"])
    report["verification"] = ver

    # The exact re-check: the search's counters must be the exact replay's, and the exact replay must pass the
    # same feasibility rule. Either failing means the search cannot be trusted, so no policy.
    disagree = _agreement(cal_counts, cal)
    if disagree:
        failures.append(f"calibration: fast search and exact replay disagree ({'; '.join(disagree)})")
    kmax = max_control_failures(n_controls)
    failures.extend(f"calibration: {msg}" for msg in tuple_failures(exact, kmax, gate_profile))
    for where, res in (("calibration", cal), ("verification", ver)):
        failures.extend(flip_failures(where, res["flips"]))
    for where, res in (("calibration", cal), (f"verification {FLEX}", ver[FLEX]), (f"verification {REF}", ver[REF])):
        if any(res["violations"].values()):
            failures.append(f"{where}: violations {res['violations']}")
    ctl = ver[FLEX]["controls"]
    if ctl["families"] == 0:
        failures.append("verification: control CP95 undefined without control families")
    elif ctl["cp95_upper"] > CP_MAX:
        failures.append(f"verification: control CP95 {ctl['cp95_upper']:.4f} > {CP_MAX}")
    if profile_release:
        for b, m in ver[FLEX]["metrics"].items():
            pmin, rmin = RELEASE_MINIMA[b]
            if m["precision"] is None or m["recall"] is None or m["f1"] is None:
                failures.append(f"verification {b}: undefined ratio")
            elif Fraction(m["tp"], m["tp"] + m["fp"]) < pmin or Fraction(m["tp"], m["tp"] + m["fn"]) < rmin:
                failures.append(f"verification {b}: precision {m['precision']:.4f} / recall {m['recall']:.4f} "
                                f"below {float(pmin)} / {float(rmin)}")
            k = ver[FLEX]["eligible_support"][b]
            if k < RELEASE_MIN_FAMILIES:
                failures.append(f"verification {b}: {k} eligible positive families < {RELEASE_MIN_FAMILIES}")
    if failures:
        return report
    policy = {"policy_id": policy_id, "adapter": flex["digests"]["variant"], "backend": flex["digests"]["backend"],
              "instruction_sha": flex["digests"]["instruction_sha"], **report["chosen"]}
    from .service import validate_policy
    validate_policy(policy)
    report.update(passed=True, release_gate_passed=profile_release, policy=policy)
    return report


# ---- the GPU runner ---------------------------------------------------------------------------------------

_DEFAULT = object()


def _meta(meta, role: str) -> dict:
    keys = ("variant", "model", "adapter", "quant", "attention", "compile")
    if not isinstance(meta, dict) or set(meta) != set(keys):
        raise CalibrationError(f"{role}: meta needs exactly {', '.join(keys)}")
    try:
        _check_digests({**meta, "backend": meta["attention"], "instruction_sha": "0" * 64, "recompiles": 0,
                        "sequences_max": 0}, role)
    except InputError as exc:
        raise CalibrationError(str(exc)) from exc
    return dict(meta)


def _pair_metas(flex_meta, ref_meta) -> dict:
    metas = {FLEX: _meta(flex_meta, FLEX), REF: _meta(ref_meta, REF)}
    for key in ("model", "adapter"):
        if metas[FLEX][key] != metas[REF][key]:
            raise CalibrationError(f"{FLEX} and {REF} differ in {key}")
    return metas


def _requests(dataset, windows: list[Window]) -> list:
    """``(window, entries, window text)`` per window, built as ``/score`` builds them. Any request that cannot be
    scored (rejected, not a V2 card request, no user message) is a CalibrationError, before any model loads."""
    from . import routing, service, window as W
    raw = {w["window_id"]: w for w in dataset["windows"]}
    out = []
    for w in windows:
        req = raw[w.id].get("request")
        if req is None:
            raise CalibrationError(f"window {w.id!r}: no request to score")
        try:
            parsed = service.parse_request(json.dumps(req).encode())
            if not routing.carries_card(parsed["entries"]):
                raise CalibrationError(f"window {w.id!r}: not a V2 card request")
            m = parsed["moment"]
            text = W.window(parsed["items"], m.get("kind") or "user_message", m.get("call"), m.get("output"))
        except routing.Rejected as exc:
            raise CalibrationError(f"window {w.id!r}: request rejected {exc.body}") from exc
        except OverflowError as exc:
            raise InputError(f"window {w.id!r}: number out of range in the request ({exc})") from exc
        except (ValueError, TypeError, KeyError, AttributeError) as exc:  # window.NoMessage is a ValueError
            raise CalibrationError(f"window {w.id!r}: {type(exc).__name__}: {exc}") from exc
        out.append((w, parsed["entries"], text))
    return out


def _stance(torch_module, meta: dict, role: str):
    """``torch.compiler.set_stance`` for a compiled run, None for an eager one. Checked before any warm-up or
    scoring: without it a compiled run cannot prove zero recompiles, so it never starts."""
    if not meta["compile"]:
        return None
    set_stance = getattr(getattr(torch_module, "compiler", None), "set_stance", None)
    if not callable(set_stance):
        raise CalibrationError(f"{role}: torch.compiler.set_stance is unavailable, so a compiled run cannot prove "
                               "zero recompiles; nothing was scored")
    return set_stance


def _score_file(scorer, role: str, meta: dict, sha: str, requests: list, set_stance, dataset_name: str,
                log_start_ts) -> dict:
    """One role's score file: every window scored, under ``fail_on_recompile`` when compiled."""
    from . import routing
    try:
        if set_stance is not None:
            with set_stance("fail_on_recompile"):
                records = [_score_window(scorer, role, meta, sha, *r, routing) for r in requests]
        else:
            records = [_score_window(scorer, role, meta, sha, *r, routing) for r in requests]
    except CalibrationError:
        raise
    except Exception as exc:  # a recompile under fail_on_recompile, or the stance itself failing, lands here
        raise CalibrationError(f"{role}: scoring failed ({type(exc).__name__}: {exc})") from exc
    digests = {**meta, "backend": meta["attention"], "instruction_sha": sha, "recompiles": 0,
               "stance": "fail_on_recompile" if set_stance is not None else None,
               "sequences_max": max((r["sequences"] for r in records), default=0)}
    return {"schema": SCHEMA_SCORES, "role": role, "dataset": dataset_name, "log_start_ts": float(log_start_ts),
            "digests": digests, "records": records}


def score_pair(flex_scorer, ref_scorer, dataset, *, log_start_ts, flex_meta: dict, ref_meta: dict,
               torch_module=_DEFAULT) -> dict:
    """``{FLEX: score file, REF: score file}`` for identical live windows and V2 card requests.

    Provenance, freshness, every request and the compiled run's ``set_stance`` are checked before any scoring.
    Each window runs ``routing.plan`` and ``scorer.score`` exactly as ``/score`` does; every entry must be
    admitted and scored in one sequence. A compiled scorer runs inside
    ``torch.compiler.set_stance("fail_on_recompile")``, so ``recompiles: 0`` means the whole run completed under
    it. Scorers must already be warm."""
    if torch_module is _DEFAULT:
        from .qwen import torch as torch_module
    windows = parse_dataset(dataset, log_start_ts, require_halves=False)
    metas = _pair_metas(flex_meta, ref_meta)
    instructions = {getattr(s, "instruction", None) for s in (flex_scorer, ref_scorer)}
    if len(instructions) != 1 or not isinstance(next(iter(instructions)), str):
        raise CalibrationError("both scorers need the same text instruction")
    sha = instruction_sha(next(iter(instructions)))
    requests = _requests(dataset, windows)
    stances = {role: _stance(torch_module, metas[role], role) for role in ROLES}
    return {role: _score_file(scorer, role, metas[role], sha, requests, stances[role], dataset["dataset"],
                              log_start_ts)
            for role, scorer in ((FLEX, flex_scorer), (REF, ref_scorer))}


def _score_window(scorer, role, meta, sha, w: Window, entries, text, routing) -> dict:
    try:
        plan = routing.plan(entries, text, scorer)
    except routing.Rejected as exc:
        raise CalibrationError(f"{role} window {w.id!r}: rejected {exc.body}") from exc
    if len(plan.selected) != len(entries):
        missing = [entries[i]["id"] for i in range(len(entries)) if i not in set(plan.selected)]
        raise CalibrationError(f"{role} window {w.id!r}: entries not admitted {missing[:5]} (missing decisions)")
    scores, info = scorer.score(text, plan.docs, pre=plan.pre, doc_tokens=plan.doc_tokens)
    scores = list(scores)
    if len(scores) != len(plan.selected):
        raise CalibrationError(f"{role} window {w.id!r}: {len(scores)} scores for {len(plan.selected)} entries "
                               "(missing decisions)")
    seq = info.get("sequences")
    if not (isinstance(seq, int) and not isinstance(seq, bool) and seq == 1):
        raise CalibrationError(f"{role} window {w.id!r}: scored in {seq!r} sequences, not 1")
    hashes = {c.index: c.card_hash for c in plan.cards}
    listed = []
    for i, s in zip(plan.selected, scores):
        s = float(s)
        if not math.isfinite(s):
            raise CalibrationError(f"{role} window {w.id!r}: non-finite score for {entries[i]['id']!r}")
        e = entries[i]
        listed.append({"id": e["id"], "type": "procedure" if e.get("pinned") else e["card"]["type"], "score": s,
                       "card_hash": hashes.get(i)})
    return {"window_id": w.id, "input_sha": w.input_sha, "backend": meta["attention"], "variant": meta["variant"],
            "instruction_sha": sha, "sequences": 1, "pack_tokens": plan.pack_tokens,
            "window_tokens": info.get("window_tokens"), "entries": listed}


def _release(torch_module) -> None:
    """Free a released scorer's GPU memory before the next model loads."""
    import gc
    gc.collect()
    cuda = getattr(torch_module, "cuda", None)
    if cuda is not None and callable(getattr(cuda, "is_available", None)) and cuda.is_available():
        cuda.empty_cache()


def score_pair_from_config(config_path, flex_id: str, ref_id: str, dataset, log_start_ts, *,
                           torch_module=_DEFAULT) -> dict:
    """Score both variants of a ``service.json`` on this GPU host, one model at a time.

    Everything that can be checked without a model is checked first: the dataset, the config and both variants,
    their digests and instruction, every request and ``set_stance`` for the compiled run. Then the flex variant is
    loaded, warmed as ``serve`` warms it and scored; it is released (``gc.collect`` and the CUDA cache) before the
    reference loads, so a 24 GB GPU never holds both 4B models."""
    from . import service
    windows = parse_dataset(dataset, log_start_ts, require_halves=False)  # refuse before loading any model
    try:
        cfg = service.load_config(Path(config_path))
        variants = {}
        for role, vid in ((FLEX, flex_id), (REF, ref_id)):
            if vid not in cfg["variants"]:
                raise CalibrationError(f"unknown variant {vid!r}")
            variants[role] = service.Variant(vid, cfg["variants"][vid])
            if variants[role].cascade is not None:  # its replies are not one model's scores (#111)
                raise CalibrationError(f"{role}: variant {vid!r} has a cascade; calibration scores single-model "
                                       "variants only")
        specs = {role: v.spec for role, v in variants.items()}
        metas = _pair_metas(*({"variant": vid, "model": specs[role]["model"], "adapter": specs[role].get("adapter"),
                               "quant": specs[role].get("quant", "none"), "attention": variants[role].attention,
                               "compile": bool(specs[role].get("compile"))}
                              for role, vid in ((FLEX, flex_id), (REF, ref_id))))
        instruction = specs[FLEX]["instruction"]
    except (CalibrationError, InputError):
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise InputError(f"{config_path}: unusable service config ({type(exc).__name__}: {exc})") from exc
    if not isinstance(instruction, str) or specs[REF].get("instruction") != instruction:
        raise CalibrationError("both variants need the same text instruction")
    sha = instruction_sha(instruction)
    requests = _requests(dataset, windows)
    # Inductor reads these at import time, so they are set before torch loads. Unit environment takes precedence.
    for key in ("TORCHINDUCTOR_CACHE_DIR", "TORCHINDUCTOR_FX_GRAPH_CACHE"):
        if key in cfg:
            val = str(cfg[key])
            os.environ.setdefault(key, os.path.expanduser(val) if key == "TORCHINDUCTOR_CACHE_DIR" else val)
    if torch_module is _DEFAULT:
        from .qwen import torch as torch_module
    stances = {role: _stance(torch_module, metas[role], role) for role in ROLES}
    from . import qwen
    out = {}
    for role in ROLES:
        s, variant = specs[role], variants[role]
        try:
            scorer = qwen.Scorer(s["model"], s["instruction"], s.get("adapter"), s.get("quant", "none"),
                                 bool(s.get("compile")), attention=variant.attention)
            service._warmup(scorer, variant)
        except Exception as exc:  # a missing model, out of memory or a warm-up recompile: nothing is written
            raise CalibrationError(f"{role}: loading or warming {metas[role]['variant']!r} failed "
                                   f"({type(exc).__name__}: {exc})") from exc
        if getattr(scorer, "instruction", None) != instruction:
            raise CalibrationError(f"{role}: the loaded scorer's instruction differs from the config")
        out[role] = _score_file(scorer, role, metas[role], sha, requests, stances[role], dataset["dataset"],
                                log_start_ts)
        del scorer
        _release(torch_module)
    return out


# ---- CLI --------------------------------------------------------------------------------------------------

def _reject_constant(name):
    raise InputError(f"JSON constant {name} is not allowed")


def _finite_float(text: str) -> float:
    v = float(text)
    if not math.isfinite(v):
        raise InputError(f"JSON number {text[:40]} is not finite")
    return v


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise InputError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def load_json(path):
    """Strict JSON: no duplicate keys, no NaN, Infinity or overflowing numbers. The path is W4-checked first."""
    guard_path(path)
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_no_duplicates,
                          parse_constant=_reject_constant, parse_float=_finite_float)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:  # JSONDecodeError is a ValueError
        raise InputError(f"{path}: {exc}") from exc


def _write_new(path, obj) -> None:
    """Write JSON to a path that must not exist yet, atomically, mode 0600."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, indent=2, sort_keys=False, allow_nan=False) + "\n")
        if os.path.lexists(path):
            raise InputError(f"{path} appeared while writing")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _refuse_existing(*paths) -> None:
    """Outputs must be new and distinct, checked before any work: never overwrite, never write one file twice.

    Paths that differ only in case collide too: on a case-insensitive filesystem (the macOS and Windows defaults)
    they are one file, so they are refused everywhere."""
    given = [p for p in paths if p is not None]
    for p in given:
        if os.path.lexists(p) or os.path.lexists(str(p) + ".tmp"):  # a dangling or looping symlink exists too
            raise InputError(f"{p} already exists; outputs are never overwritten")
    resolved = [_resolve(p) for p in given]
    folded = {str(r).casefold() for r in resolved}
    if len(folded) != len(resolved):
        raise InputError(f"output paths collide ({', '.join(map(str, given))}); each output needs its own file")


def main(argv=None) -> int:
    """Exit 0 when every gate passes (the policy file is written), 1 on a gate failure, 2 on unusable input."""
    import argparse
    ap = argparse.ArgumentParser(prog="contextmd-calibrate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("score", help="score a live dataset on the flex_w8a8 and sdpa_bf16 variants (GPU)")
    s.add_argument("--config", required=True, type=Path)
    s.add_argument("--flex-variant", required=True)
    s.add_argument("--ref-variant", required=True)
    s.add_argument("--dataset", required=True, type=Path)
    s.add_argument("--log-start-ts", required=True, type=float)
    s.add_argument("--out-flex", required=True, type=Path)
    s.add_argument("--out-ref", required=True, type=Path)
    c = sub.add_parser("calibrate", help="choose and verify the four thresholds (no GPU)")
    c.add_argument("--dataset", required=True, type=Path)
    c.add_argument("--flex", required=True, type=Path)
    c.add_argument("--ref", required=True, type=Path)
    c.add_argument("--log-start-ts", required=True, type=float)
    c.add_argument("--policy-id", required=True)
    c.add_argument("--gate-profile", choices=PROFILES, default="release")
    c.add_argument("--out-policy", type=Path)
    c.add_argument("--report", type=Path)
    c.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1),
                   help="processes for the grid search (results are identical for any value)")
    c.add_argument("--assign-halves", action="store_true",
                   help="split whole families by SHA-256 order instead of reading each window's half")
    ns = ap.parse_args(argv)
    try:
        if ns.cmd == "score":
            _refuse_existing(ns.out_flex, ns.out_ref)
            for p in (ns.config, ns.dataset):
                guard_path(p)
            docs = score_pair_from_config(ns.config, ns.flex_variant, ns.ref_variant, load_json(ns.dataset),
                                          ns.log_start_ts)
            _write_new(ns.out_flex, docs[FLEX])
            _write_new(ns.out_ref, docs[REF])
            print(json.dumps({"scored": len(docs[FLEX]["records"]),
                              "digests": {r: docs[r]["digests"] for r in ROLES}}))
            return 0
        _refuse_existing(ns.out_policy, ns.report)
        report = calibrate_and_verify(load_json(ns.dataset), load_json(ns.flex), load_json(ns.ref),
                                      log_start_ts=ns.log_start_ts, policy_id=ns.policy_id,
                                      gate_profile=ns.gate_profile, assign=ns.assign_halves,
                                      workers=max(1, ns.workers))
        if ns.report is not None:
            _write_new(ns.report, report)
        print(json.dumps(report, indent=2))
        if not report["passed"]:
            print("contextmd-calibrate: gates failed: " + "; ".join(report["failures"]), file=sys.stderr)
            return 1
        if ns.out_policy is not None:
            _write_new(ns.out_policy, report["policy"])
        return 0
    except (InputError, CalibrationError, OSError, ValueError, OverflowError) as exc:
        print(f"contextmd-calibrate {ns.cmd}: {exc}", file=sys.stderr)
        return 2
