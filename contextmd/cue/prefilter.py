"""Fast deterministic lexical/BM25 pre-filter for Cue entries.

When a request carries more Cue entries than the GPU scoring budget (default 16),
this selects the top-K candidates in memory before acquiring the GPU lock.
Pruned entries stay in the response with a below-threshold score so the HTTP
contract and calibration semantics remain intact while sequence length drops ~3x
and quadratic attention FLOPs/VRAM drop 6-9x.
"""

from __future__ import annotations

import math
import re
import threading
import unicodedata
from collections import OrderedDict

DEFAULT_TOP_K = 16
MAX_DOC_CACHE = 2048

_BM25_K1 = 1.5
_BM25_B = 0.75
_NAME_BOOST = 2.5
_CURRENT_SECTION_WEIGHT = 2.0
_CONTEXT_SECTION_WEIGHT = 1.0

_NOT_CLAUSE = re.compile(r"(?:^|[.\n;]\s*)Not:\s", re.IGNORECASE)
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[^\W_]{2,}")
_SECTION_RE = re.compile(r"^## ([^\n]+)$", re.MULTILINE)

_CURRENT_SECTIONS = frozenset({
    "USER MESSAGE (current turn)",
    "AGENT'S NEXT TOOL CALL",
    "TOOL CALL THAT FAILED",
    "AGENT'S WORK THIS TURN (latest last)",
})

_STOP_WORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "are", "was", "were",
    "been", "have", "has", "had", "not", "but", "you", "your", "our", "its",
    "they", "their", "them", "can", "will", "would", "should", "could", "may",
    "might", "must", "into", "onto", "over", "under", "about", "when", "where",
    "what", "which", "who", "how", "why", "then", "than", "also", "only", "just",
    "more", "most", "some", "any", "all", "each", "other", "such", "does", "did",
    "doing", "done", "being", "here", "there", "these", "those", "very", "too",
    "none",
})


def _stem(tok: str) -> str:
    """Light suffix normalization for English inflections without mangling short identifiers."""
    n = len(tok)
    if n >= 5 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if n >= 5 and tok.endswith(("sses", "xes", "zes", "ches", "shes")):
        return tok[:-2]
    if n >= 6 and tok.endswith("ing"):
        base = tok[:-3]
        if len(base) >= 4 and base[-1] == base[-2] and base[-1].isalpha():
            base = base[:-1]
        return base
    if n >= 5 and tok.endswith("ed"):
        base = tok[:-2]
        if len(base) >= 4 and base[-1] == base[-2] and base[-1].isalpha():
            base = base[:-1]
        return base
    if n >= 4 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def tokenize(text: str) -> list[str]:
    """Extract normalized lexical terms from prose or code identifiers."""
    split = _CAMEL_BOUNDARY.sub(r"\1 \2", unicodedata.normalize("NFC", text)).casefold()
    out = []
    for raw in _TOKEN_RE.findall(split):
        if raw in _STOP_WORDS:
            continue
        stemmed = _stem(raw)
        if stemmed and stemmed not in _STOP_WORDS:
            out.append(stemmed)
    return out


def _positive_doc(doc: str) -> str:
    """Strip trailing ``Not: ...`` exclusion clauses so counter-examples do not dilute BM25."""
    head = _NOT_CLAUSE.split(doc, maxsplit=1)[0].strip()
    return head if head else doc


def _doc_terms(doc: str) -> tuple[dict[str, float], float]:
    """Weighted term frequencies and length for one ``<name>: <applies>`` Cue doc."""
    pos = _positive_doc(doc)
    name, sep, body = pos.partition(":")
    tf: dict[str, float] = {}
    if sep:
        for tok in tokenize(name):
            tf[tok] = tf.get(tok, 0.0) + _NAME_BOOST
        for tok in tokenize(body):
            tf[tok] = tf.get(tok, 0.0) + 1.0
    else:
        for tok in tokenize(pos):
            tf[tok] = tf.get(tok, 0.0) + 1.0
    return tf, sum(tf.values())


def _query_terms(window: str) -> dict[str, float]:
    """Sublinear section-weighted query terms extracted from a rendered Cue window."""
    matches = list(_SECTION_RE.finditer(window))
    if not matches:
        raw: dict[str, float] = {}
        for tok in tokenize(window):
            raw[tok] = raw.get(tok, 0.0) + 1.0
        return {t: 1.0 + math.log(c) for t, c in raw.items()}

    raw = {}
    if matches[0].start() > 0:
        for tok in tokenize(window[:matches[0].start()]):
            raw[tok] = raw.get(tok, 0.0) + _CONTEXT_SECTION_WEIGHT
    for idx, match in enumerate(matches):
        header = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(window)
        weight = _CURRENT_SECTION_WEIGHT if header in _CURRENT_SECTIONS else _CONTEXT_SECTION_WEIGHT
        for tok in tokenize(window[start:end]):
            raw[tok] = raw.get(tok, 0.0) + weight
    return {t: 1.0 + math.log(c) for t, c in raw.items()}


class Prefilter:
    """Bounded-cache deterministic BM25 pre-filter over Cue entry docs."""

    def __init__(self, max_doc_cache: int = MAX_DOC_CACHE):
        self._max_doc_cache = max(1, int(max_doc_cache))
        self._docs: OrderedDict[str, tuple[dict[str, float], float]] = OrderedDict()
        self._lock = threading.Lock()

    def _get_doc(self, doc: str) -> tuple[dict[str, float], float]:
        with self._lock:
            cached = self._docs.get(doc)
            if cached is not None:
                self._docs.move_to_end(doc)
                return cached
        parsed = _doc_terms(doc)
        with self._lock:
            self._docs[doc] = parsed
            self._docs.move_to_end(doc)
            while len(self._docs) > self._max_doc_cache:
                self._docs.popitem(last=False)
        return parsed

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._docs)

    def select(self, window: str, docs: list[str], top_k: int = DEFAULT_TOP_K, *,
               pinned: set[int] | None = None, max_scored: int | None = None) -> list[int]:
        """Keep pins plus up to top_k other docs, optionally capping total scored entries at max_scored."""
        cap = max_scored if (max_scored is not None and max_scored > 0) else None
        if not pinned:
            effective_k = top_k
            if cap is not None:
                effective_k = min(top_k, cap) if top_k > 0 else cap
            return self._rank(window, docs, effective_k)
        if top_k <= 0:
            if cap is None:
                return list(range(len(docs)))
            budget = max(0, cap - len(pinned))
        else:
            budget = top_k if cap is None else min(top_k, max(0, cap - len(pinned)))
        if budget == 0:
            return sorted(pinned)
        others = [i for i in range(len(docs)) if i not in pinned]
        selected = self._rank(window, [docs[i] for i in others], budget)
        return sorted(pinned.union(others[i] for i in selected))

    def _rank(self, window: str, docs: list[str], top_k: int) -> list[int]:
        n = len(docs)
        if top_k <= 0 or n <= top_k:
            return list(range(n))

        q_terms = _query_terms(window)
        if not q_terms:
            return list(range(top_k))

        parsed = [self._get_doc(d) for d in docs]
        avgdl = (sum(dl for _, dl in parsed) / n) or 1.0

        # Document frequency only for terms present in the query.
        df: dict[str, int] = {}
        for term in q_terms:
            count = 0
            for tf_map, _ in parsed:
                if term in tf_map:
                    count += 1
            if count:
                df[term] = count

        if not df:
            return list(range(top_k))

        idf = {t: math.log((n - c + 0.5) / (c + 0.5) + 1.0) for t, c in df.items()}
        k1_plus_1 = _BM25_K1 + 1.0
        one_minus_b = 1.0 - _BM25_B

        ranked: list[tuple[float, int]] = []
        for idx, (tf_map, dl) in enumerate(parsed):
            score = 0.0
            if dl > 0.0:
                norm = _BM25_K1 * (one_minus_b + _BM25_B * (dl / avgdl))
                for term, term_idf in idf.items():
                    tf = tf_map.get(term)
                    if tf is not None:
                        score += q_terms[term] * term_idf * (tf * k1_plus_1) / (tf + norm)
            ranked.append((-score, idx))

        ranked.sort()
        return sorted(idx for _, idx in ranked[:top_k])


_DEFAULT = Prefilter()


def select(window: str, docs: list[str], top_k: int = DEFAULT_TOP_K, *,
           pinned: set[int] | None = None, max_scored: int | None = None) -> list[int]:
    """Select the top-K candidate doc indices using the shared bounded-cache pre-filter."""
    return _DEFAULT.select(window, docs, top_k=top_k, pinned=pinned, max_scored=max_scored)
