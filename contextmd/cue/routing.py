"""V2 routing cards: the single card renderer and stateless admission for Stage A.3 (#106).

This runs only for /score requests in which at least one entry carries ``card``. Requests without one take
the legacy path in ``service.py`` untouched. For card-bearing requests, in order, all before ``gate.acquire``:

1. Wire validation, before any tokenization (``validate``, called from ``service.parse_request`` in place of
   the legacy entry checks). ``prefilter_top_k`` must be the literal integer 0 (absent, ``null``, ``false``
   and any other number are refused). A violation rejects the whole request with HTTP 400 naming the entry
   by ``id`` and ``index`` (``entry`` is null when the entry has no text id). These ceilings bound DoS cost;
   they are not the card bounds.
2. Flatten each text field with Python whitespace: ``" ".join(s.split())``.
3. Redact ``title``, ``scope``, ``applies``, ``matched`` and the fallback ``doc`` with the overlap-complete
   fixpoint over the branches of ``SECRET`` (``redact``). The raw fallback ``doc`` is never logged or scored.
4. B.3 slices ``TITLE[:140]``, ``APPLIES[:360]``, ``MATCHED[:240]``, ``TYPE = type``, plus the Stage A.3
   wire-bounding extension ``SCOPE[:120]`` (B.3 itself leaves SCOPE unsliced).
5. Render ``<card>`` with one ``KEY: value`` line per field, then ``</card>``.
6. Shrink while the wrapped length ``count("\\n<Document>: " + card) + len(suf)`` exceeds 90: cut the
   variable field with the most tokens (first on ties) to 78% of its code points. An empty pick is HTTP 400
   ``card_envelope``. ``count`` never touches the doc cache; pinned entries are never touched.
7. Encode only the final card: ``scorer.doc(card)`` once. Its token list travels in the plan.

Admission is stateless per request. ``fixed = len(prefix) + sum(len(doc(pinned)))`` is computed first and
``fixed > 12,288`` is HTTP 400 ``fixed_pack_oversize`` before any card is built or cached. Otherwise knowledge
cards are admitted in received order while the pack stays within 12,288 tokens; admission stops at the first
card that does not fit (no later card skips ahead), so every admitted request scores in one sequence. The
plan carries the token list of every scored entry, and ``scorer.score(..., doc_tokens=plan.doc_tokens)``
packs exactly those lists: in-gate scoring never encodes again and never reads the doc cache, so cache
eviction between planning and scoring cannot change what is scored.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

MAX_CARDS = 64
MAX_FIELD_CHARS = 2000
MAX_DOC_CHARS = 4000  # the four card text fields together, and each doc (as in service.MAX_DOC_CHARS)
MAX_PACK_TOKENS = 12288  # qwen.MAX_TOKENS: one packed sequence
WRAPPED_CAP = 90  # complete wrapped suffix, assistant tail included (B.3 V2 cap)
SHRINK = 0.78
TYPES = ("library", "runbook")
CARD_KEYS = frozenset(("type", "title", "scope", "applies", "matched"))
# (card label, wire key, B.3 slice; SCOPE's 120 is the A.3 extension)
TEXT_FIELDS = (("TITLE", "title", 140), ("SCOPE", "scope", 120), ("APPLIES", "applies", 360),
               ("MATCHED", "matched", 240))
VARIABLE = tuple(label for label, _, _ in TEXT_FIELDS)
DOCUMENT = "\n<Document>: "  # qwen.DOCUMENT
REDACTED = "[redacted]"

# The branches of SECRET (w4_observer_search/biencoder_sweep_dev/export_dev_texts.py:31-37), verbatim.
SECRET_BRANCHES = (
    r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----',
    r'(?:gh[pousr]_|github_pat_|\bsk-(?:proj-)?|xox[baprs]-|hf_|AIza)[\w-]{20,}',
    r'AKIA[A-Z0-9]{16}',
    r'eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}',
    r'://[^\s/:@]{2,}:[^\s/@]{5,}@',
    r'(?i:(?:api[_-]?key|password|passwd|secret|token|bearer)\b["\x27]?'
    r'(?:\s*[:=]\s*|(?<=bearer)\s+)["\x27]?[\w+/=-]{12,})',
)
SECRET = re.compile("|".join(SECRET_BRANCHES))
# A zero-width lookahead tries its branch at every code-point start on the unchanged string, so the left
# context stays visible to \b and lookbehind, a hit never advances the scan and no alternative hides another.
_EVERY_START = tuple(re.compile("(?=(" + b + "))") for b in SECRET_BRANCHES)

# Category Cc other than \t \n \r, category Cs (lone surrogates json.loads admits from escapes), U+2028, U+2029.
_DISALLOWED = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]")


class Rejected(Exception):
    """The whole request is refused with HTTP 400 and this body; nothing is scored."""

    def __init__(self, error: str, entry: str | None = None, index: int | None = None, **detail):
        self.body = {"error": error, "entry": entry, "index": index, **detail}
        super().__init__(error)


def flatten(s: str) -> str:
    return " ".join(s.split())


def secret_spans(s: str) -> list[tuple[int, int]]:
    """Every half-open match interval of every SECRET branch at every start of ``s``."""
    return [m.span(1) for p in _EVERY_START for m in p.finditer(s)]


def _mask_once(s: str) -> str:
    merged: list[list[int]] = []
    for a, b in sorted(secret_spans(s)):
        if merged and a < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, last = [], 0
    for a, b in merged:
        out += [s[last:a], REDACTED]
        last = b
    out.append(s[last:])
    return "".join(out)


def redact(s: str) -> str:
    """Mask the connected union of all SECRET matches with ``[redacted]``, repeated until nothing changes.

    Every branch consumes at least 11 code points and the marker is 10, so each pass that changes the string
    shortens it; the fixpoint has no match.
    """
    while True:
        t = _mask_once(s)
        if t == s:
            return s
        s = t


def disallowed_at(s: str) -> int | None:
    m = _DISALLOWED.search(s)
    return None if m is None else m.start()


def carries_card(entries) -> bool:
    return any(isinstance(e, dict) and "card" in e for e in entries)


OMITTED = object()  # prefilter_top_k absent from the request


def check_entries(entries: list) -> None:
    """The legacy entry shape rules (``service.parse_request``), naming the entry by id and index."""
    for i, e in enumerate(entries):
        eid = e.get("id") if isinstance(e, dict) else None
        name = eid if isinstance(eid, str) else None

        def reject(reason, **detail):
            raise Rejected("card_invalid", name, i, reason=reason, **detail)
        if not isinstance(e, dict):
            reject("entry is not an object")
        if name is None:
            reject("entry needs a text id", field="id")
        doc = e.get("doc")
        if not isinstance(doc, str) or not doc:
            reject("entry needs a non-empty text doc", field="doc")
        if len(doc) > MAX_DOC_CHARS:
            reject(f"doc exceeds {MAX_DOC_CHARS} code points", field="doc")
        if not isinstance(e.get("pinned", False), bool):
            reject("pinned must be a boolean", field="pinned")


def validate(entries: list, prefilter_top_k=OMITTED) -> None:
    """Whole wire validation of a card-bearing request, before any tokenization. Raises Rejected."""
    def reject(reason, i=None, **detail):
        raise Rejected("card_invalid", None if i is None else entries[i]["id"], i, reason=reason, **detail)

    # bool is an int subclass and False == 0: only the literal integer 0 passes.
    if isinstance(prefilter_top_k, bool) or type(prefilter_top_k) is not int or prefilter_top_k != 0:
        reject("prefilter_top_k must be the integer 0 when entries carry cards")
    check_entries(entries)
    cards = [i for i, e in enumerate(entries) if "card" in e]
    if len(cards) > MAX_CARDS:
        reject(f"at most {MAX_CARDS} card entries", cards[MAX_CARDS])
    seen: set[str] = set()
    for i, e in enumerate(entries):
        if e["id"] in seen:
            raise Rejected("duplicate_id", e["id"], i, reason="entry ids must be unique")
        seen.add(e["id"])
    for i, e in enumerate(entries):
        pinned = e.get("pinned", False)
        if pinned and "card" in e:
            reject("pinned entries carry no card", i)
        if not pinned and "card" not in e:
            reject("every non-pinned entry carries a card", i)
        at = disallowed_at(e["doc"])
        if at is not None:
            reject("disallowed code point", i, field="doc", offset=at)
        if pinned:
            continue
        card = e["card"]
        if not isinstance(card, dict) or set(card) != CARD_KEYS:
            reject("card has exactly the keys " + ", ".join(sorted(CARD_KEYS)), i)
        for key in sorted(CARD_KEYS):
            if not isinstance(card[key], str):
                reject("card fields are text", i, field=key)
            if len(card[key]) > MAX_FIELD_CHARS:
                reject(f"card field exceeds {MAX_FIELD_CHARS} code points", i, field=key)
            at = disallowed_at(card[key])
            if at is not None:
                reject("disallowed code point", i, field=key, offset=at)
        if card["type"] not in TYPES:
            reject("card type is library or runbook", i, field="type")
        if sum(len(card[k]) for _, k, _ in TEXT_FIELDS) > MAX_DOC_CHARS:
            reject(f"card text fields exceed {MAX_DOC_CHARS} code points together", i)


def fields(card: dict) -> dict[str, str]:
    """Steps 2 to 4: flatten, redact the full value, then slice. Ordered TYPE, TITLE, SCOPE, APPLIES, MATCHED."""
    out = {"TYPE": card["type"]}
    for label, key, n in TEXT_FIELDS:
        out[label] = redact(flatten(card[key]))[:n]
    return out


def render(f: dict[str, str]) -> str:
    return "<card>\n" + "".join(k + ": " + v + "\n" for k, v in f.items()) + "</card>\n"


def shrink(f: dict[str, str], count, suf_len: int, entry: str | None = None,
           index: int | None = None) -> tuple[str, bool]:
    """Step 6: the final card text and whether it had to be shortened. Intermediate strings are discarded."""
    f = dict(f)
    sizes = {k: count(f[k]) for k in VARIABLE}
    capped = False
    while True:
        card = render(f)
        if count(DOCUMENT + card) + suf_len <= WRAPPED_CAP:
            return card, capped
        k = max(VARIABLE, key=lambda k: sizes[k])
        if not f[k]:
            raise Rejected("card_envelope", entry, index,
                           reason=f"card labels alone exceed {WRAPPED_CAP} wrapped tokens")
        f[k] = f[k][: int(SHRINK * len(f[k]))]
        sizes[k] = count(f[k])
        capped = True


@dataclass
class Card:
    index: int
    id: str
    text: str
    wrapped_tokens: int
    capped: bool
    doc: str  # the flattened, redacted fallback; never scored when the card renders
    tokens: list = field(default_factory=list, repr=False)  # scorer.doc(text): what the packer reads

    @property
    def card_hash(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


@dataclass
class Plan:
    pre: tuple  # scorer.prefix(window), reused inside scorer.score
    fixed: int
    pack_tokens: int
    selected: list[int]  # pinned entries and admitted cards, in received order
    docs: list[str]  # what the scorer reads for each selected entry
    cards: list[Card]  # every knowledge card of the request, admitted or not (card_meta)
    admitted: list[Card] = field(default_factory=list)
    doc_tokens: list = field(default_factory=list, repr=False)  # the encoded suffix of each selected entry

    def reply_fields(self, instruction: str | None) -> dict:
        """``card_meta`` covers every card; ``cards_capped`` counts admitted cards that were shortened."""
        return {
            "card_v1": True,
            "pack_tokens": self.pack_tokens,
            "cards_admitted": len(self.admitted),
            "cards_capped": sum(c.capped for c in self.admitted),
            "instruction_sha": None if instruction is None else hashlib.sha256(instruction.encode()).hexdigest(),
            "card_meta": {c.id: {"card_hash": c.card_hash, "wrapped_tokens": c.wrapped_tokens}
                          for c in self.cards},
        }


def build_card(i: int, e: dict, scorer) -> Card:
    text, capped = shrink(fields(e["card"]), scorer.count, len(scorer.suf), e["id"], i)
    toks = scorer.doc(text)  # the one encode and cache insert for this card
    return Card(i, e["id"], text, len(toks), capped, redact(flatten(e["doc"])), toks)


def plan(entries: list[dict], window: str, scorer) -> Plan:
    """Steps 2 to 7 and admission for a validated card-bearing request. Raises Rejected."""
    pre = scorer.prefix(window)
    pinned = [i for i, e in enumerate(entries) if e.get("pinned", False)]
    pinned_toks = [scorer.doc(entries[i]["doc"]) for i in pinned]
    prefix_tokens = len(pre[0])
    pinned_tokens = sum(len(t) for t in pinned_toks)
    fixed = prefix_tokens + pinned_tokens
    if fixed > MAX_PACK_TOKENS:  # before any knowledge card is built, shrunk or cached
        raise Rejected("fixed_pack_oversize", prefix_tokens=prefix_tokens, pinned_tokens=pinned_tokens,
                       max_tokens=MAX_PACK_TOKENS)
    cards = [build_card(i, e, scorer) for i, e in enumerate(entries) if not e.get("pinned", False)]
    total, admitted = fixed, []
    for c in cards:
        if total + c.wrapped_tokens > MAX_PACK_TOKENS:
            break  # received order: a later, smaller card never skips ahead
        total += c.wrapped_tokens
        admitted.append(c)
    chosen = dict(zip(pinned, zip((entries[i]["doc"] for i in pinned), pinned_toks)))
    chosen.update((c.index, (c.text, c.tokens)) for c in admitted)
    selected = sorted(chosen)
    return Plan(pre, fixed, total, selected, [chosen[i][0] for i in selected], cards, admitted,
                [chosen[i][1] for i in selected])
