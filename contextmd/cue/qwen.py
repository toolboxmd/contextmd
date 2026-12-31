"""Cue's scorer: Qwen3-Reranker with a LoRA adapter, scored the way the adapter was trained and measured.

Vendored from the intent pilot's ``loop/student/lib.py`` (``Qwen``: the packed serving layout) and
``loop/int8/bench.py`` (LoRA merged, TorchAO W8A8 on the decoder layers' Linear modules, ``torch.compile`` with
dynamic shapes), the variant measured in INT8-REPORT.md (2026-10-12). Every entry is scored exactly as if it were
alone after the window: one sequence holds the window prefix and several entry suffixes, and a 4D mask lets each
suffix see the prefix and itself only. score = logit("yes") - logit("no") at the suffix's last token; an entry
fires at or above the variant's own held-out val threshold. Needs torch, transformers, peft and (for w8a8) torchao.
"""

from __future__ import annotations

import ctypes
import importlib.util
import inspect
import sys
import threading
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

CUDA_DEVICE_SCHEDULE_BLOCKING_SYNC = 4
MAX_DOC_CACHE = 2048
_CUDA_BLOCKING_SYNC_SET = False


def _cudart_candidates() -> list[str | None]:
    """Candidate libcudart paths/sonames, checking venv wheel libs before system defaults."""
    candidates: list[str | None] = []
    for pkg in ("nvidia.cuda_runtime", "torch"):
        try:
            spec = importlib.util.find_spec(pkg)
        except (ImportError, ValueError):
            spec = None
        if not spec:
            continue
        roots = list(spec.submodule_search_locations or [])
        if spec.origin:
            roots.append(str(Path(spec.origin).parent))
        for root in roots:
            lib_dir = Path(root) / "lib"
            if lib_dir.is_dir():
                for path in sorted(lib_dir.glob("libcudart.so*")):
                    s = str(path)
                    if s not in candidates:
                        candidates.append(s)
    for name in ("libcudart.so", "libcudart.so.13", "libcudart.so.12", "libcudart.so.11", None):
        if name not in candidates:
            candidates.append(name)
    return candidates


def configure_cuda_blocking_sync(platform: str | None = None, loader=ctypes.CDLL,
                                 candidates: list[str | None] | None = None) -> bool:
    """Set ``cudaDeviceScheduleBlockingSync`` before CUDA context creation to prevent CPU spin-wait."""
    plat = sys.platform if platform is None else platform
    if not plat.startswith("linux"):
        return False
    for target in (_cudart_candidates() if candidates is None else candidates):
        try:
            lib = loader(target)
            fn = getattr(lib, "cudaSetDeviceFlags", None)
            if fn is None:
                continue
            if hasattr(fn, "argtypes"):
                fn.argtypes = [ctypes.c_uint]
                fn.restype = ctypes.c_int
            if fn(CUDA_DEVICE_SCHEDULE_BLOCKING_SYNC) == 0:
                return True
        except OSError:
            continue
    return False


# Must run before importing/initializing CUDA so the primary context uses blocking sync.
_CUDA_BLOCKING_SYNC_SET = configure_cuda_blocking_sync()

try:
    import torch
except ImportError:  # pragma: no cover - allows CPU-only hosts/tests to import helpers
    torch = None  # type: ignore[assignment]

MODELS = {"qwen3-4b": ("Qwen/Qwen3-Reranker-4B", "22e683669bc0f0bd69640a1354a6d0aebcfeede5"),
          # opt-in: a cascade gate_variant or a solo pilot variant (#111); same tokenizer and layout as 4B
          "qwen3-0.6b": ("Qwen/Qwen3-Reranker-0.6B", "e61197ed45024b0ed8a2d74b80b4d909f1255473")}
MAX_WINDOW_TOKENS = 6144  # newest window tokens kept; the current message is last
MAX_TOKENS = 12288  # one packed sequence
PRE = ("<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and "
       "the Instruct provided. Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n"
       "<|im_start|>user\n")
DOCUMENT = "\n<Document>: "
ASSISTANT = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"


class _DocCache:
    """Bounded LRU cache mapping Cue doc strings to encoded token lists."""

    def __init__(self, max_size: int = MAX_DOC_CACHE):
        self.max_size = max(1, int(max_size))
        self._items: OrderedDict[str, list[int]] = OrderedDict()

    def get_or_encode(self, text: str, encode) -> list[int]:
        toks = self._items.get(text)
        if toks is not None:
            self._items.move_to_end(text)
            return toks
        toks = encode(text)
        self._items[text] = toks
        if len(self._items) > self.max_size:
            self._items.popitem(last=False)
        return toks

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, key: str) -> bool:
        return key in self._items


def _logit_difference(hidden, weights):
    # Casting after projection leaves each logit rounded to the bf16 grid.
    logits = torch.nn.functional.linear(hidden.float(), weights.float())
    return logits[:, 0] - logits[:, 1]


BLOCK = 128


def _kv_rows(prefix, ends):
    """KV indices for each query block, ordered, as (partial, full).

    ends are inclusive. A query block touches a contiguous group of suffixes.
    Union of visibility = prefix plus first touched suffix through the final
    query. Intersection = complete earlier prefix blocks, plus complete earlier
    blocks of the same suffix iff the query block lies within a single suffix.
    Never mark a padded query block full. Work is bounded by the block grid.
    """
    from bisect import bisect_left
    n = ends[-1] + 1
    if not (0 < prefix <= ends[0] and all(x < y for x, y in zip(ends, ends[1:]))):
        raise ValueError("invalid packed suffix spans")
    prefix_blocks = (prefix + BLOCK - 1) // BLOCK
    for b, lo in enumerate(range(0, n, BLOCK)):
        hi = min(n, lo + BLOCK)
        # Blocks through b-1 are causal for every query; b is always partial.
        if lo < prefix:
            first = prefix
            single = False
        else:
            i = bisect_left(ends, lo)
            first = prefix if i == 0 else ends[i-1] + 1
            single = hi <= ends[i] + 1
        left = min(prefix_blocks, b + 1)
        right = max(left, first // BLOCK)
        if hi - lo < BLOCK:
            yield list(range(left)) + list(range(right, b + 1)), []
            continue
        full_prefix = min(prefix // BLOCK, b)
        full = list(range(full_prefix))
        partial = list(range(full_prefix, left))
        if single:
            if first == prefix and prefix % BLOCK:
                # One block can straddle the prefix/first-suffix boundary.
                full.append(partial.pop())
            full_start = max(right, (first + BLOCK - 1) // BLOCK)
            partial.extend(range(right, min(full_start, b)))
            full.extend(range(full_start, b))
            partial.append(b)
        else:
            partial.extend(range(right, b + 1))
        yield partial, full


def _kv_metadata(prefix, ends):
    """Two counts vectors and two indices grids, in one contiguous int32 buffer."""
    from array import array
    count = (ends[-1] + BLOCK) // BLOCK
    stride = count * count + count
    buf = array('i', [0]) * (2 * stride)
    for i, pair in enumerate(_kv_rows(prefix, ends)):
        for base, cols in zip((0, stride), pair):
            buf[base + i] = len(cols)
            off = base + count + i * count
            buf[off:off+len(cols)] = array('i', cols)
    return count, buf


def _visibility(owner):
    # Only a tensor is captured, never a request-specific Python length.
    def mask_mod(batch, head, q, k):
        oq, ok = owner[q], owner[k]
        return (q >= k) & (oq != -2) & ((ok == -1) | (oq == ok))
    return mask_mod


@lru_cache(maxsize=1)
def _block_options(cls):
    # Older versions infer padded extents. Newer inference paths can omit
    # transposing KV metadata into Q metadata for a backward pass.
    params = inspect.signature(cls.from_kv_blocks).parameters
    return 'seq_lengths' in params, 'compute_q_blocks' in params


def _make_flex(owners, prefix, ends, device="cuda"):
    from torch.nn.attention.flex_attention import BlockMask
    count, buf = _kv_metadata(prefix, ends)
    n = len(owners)
    owner = torch.tensor(owners + [-2] * (count * BLOCK - n), device=device, dtype=torch.int32)
    grids = torch.frombuffer(buf, dtype=torch.int32).reshape(2, -1).to(device)
    def part(i):
        return (grids[i, :count].view(1, 1, count),
                grids[i, count:].view(1, 1, count, count))
    # Pin logical lengths (including unaligned final blocks) on modern PyTorch.
    logical, skip_backward = _block_options(BlockMask)
    kwargs = {'seq_lengths': (n, n)} if logical else {}
    if skip_backward:
        kwargs['compute_q_blocks'] = False
    return BlockMask.from_kv_blocks(*part(0), *part(1), BLOCK_SIZE=BLOCK,
                                    mask_mod=_visibility(owner), **kwargs)


def _compile_flex(decoder):
    # A graph break could otherwise leave attention eager even if the outer
    # frame compiled. Also reject a disabled compiler or Dynamo cache fallback.
    def forward(input_ids, position_ids, attention_mask, use_cache):
        if not torch.compiler.is_compiling():
            raise RuntimeError("compiled FlexAttention decoder fell back to eager")
        return decoder(input_ids=input_ids, position_ids=position_ids,
                       attention_mask=attention_mask, use_cache=use_cache)

    return torch.compile(forward, dynamic=True, fullgraph=True)


class Scorer:
    def __init__(self, model: str, instruction: str, adapter: str | None, quant: str = "none",
                 compile: bool = False, max_doc_cache: int = MAX_DOC_CACHE, attention: str = "sdpa"):
        if attention not in ("sdpa", "flex"):
            raise ValueError("attention must be sdpa or flex")
        if attention == "flex" and compile is not True:
            raise ValueError("attention='flex' requires compile=True")
        self.attention = attention
        global _CUDA_BLOCKING_SYNC_SET
        if torch is None:
            raise ImportError("torch is required to run Scorer")
        if not _CUDA_BLOCKING_SYNC_SET and not torch.cuda.is_initialized():
            _CUDA_BLOCKING_SYNC_SET = configure_cuda_blocking_sync()
        from transformers import AutoModelForCausalLM, AutoTokenizer
        mid, rev = MODELS[model]
        self.tok = AutoTokenizer.from_pretrained(mid, revision=rev)
        m = AutoModelForCausalLM.from_pretrained(mid, revision=rev, dtype=torch.bfloat16,
                                                 attn_implementation="sdpa").to("cuda")
        m.config.use_cache = False
        if adapter:
            from peft import PeftModel
            m = PeftModel.from_pretrained(m, adapter).merge_and_unload()
        if quant == "w8a8":
            from torchao.quantization import Int8DynamicActivationInt8WeightConfig, quantize_
            quantize_(m, Int8DynamicActivationInt8WeightConfig(),
                      filter_fn=lambda mod, fqn: isinstance(mod, torch.nn.Linear) and fqn.startswith("model.layers"))
        elif quant != "none":
            raise ValueError(f"unknown quant {quant!r}")
        m.eval()
        if attention == "flex":
            m.set_attn_implementation("flex_attention")
            self._decoder = _compile_flex(m.model)
        else:
            self._decoder = torch.compile(m.model, dynamic=True) if compile else m.model
        self.causal = m
        self._init_text(lambda s: self.tok.encode(s, add_special_tokens=False), instruction, max_doc_cache)
        self.yes, self.no = self.tok.convert_tokens_to_ids("yes"), self.tok.convert_tokens_to_ids("no")
        self._yes_no_w = m.lm_head.weight[[self.yes, self.no]].detach().float()

    @classmethod
    def text_only(cls, enc, instruction: str, max_doc_cache: int = MAX_DOC_CACHE) -> "Scorer":
        """A tokenizer-only scorer for offline sizing and tests: prefix, doc and count work; score does not."""
        self = cls.__new__(cls)
        self._init_text(enc, instruction, max_doc_cache)
        return self

    def _init_text(self, enc, instruction: str, max_doc_cache: int) -> None:
        # Single-threaded initialization. Afterwards the only self.enc call is _enc_raw, and its only callers
        # are the three single-acquisition critical sections below: count, prefix and doc.
        self._tok_lock = threading.Lock()
        self.enc = enc
        self.instruction = instruction
        self.pre = enc(PRE)
        self.head = enc(f"<Instruct>: {instruction}\n<Query>: ")
        self.suf = enc(ASSISTANT)
        self._docs = _DocCache(max_doc_cache)

    def _enc_raw(self, text):
        """Unlocked encode. Callers hold _tok_lock; no locked method calls another."""
        return self.enc(text)

    def count(self, text) -> int:
        """Raw token count of text. Never reads or writes the doc cache."""
        with self._tok_lock:
            return len(self._enc_raw(text))

    def doc(self, text):
        with self._tok_lock:
            return self._docs.get_or_encode(text, lambda t: self._enc_raw(DOCUMENT + t) + self.suf)

    def prefix(self, window):
        """The prefix tokens and whether the window was cut from its oldest end."""
        with self._tok_lock:
            w = self._enc_raw(window)
        cut = len(w) > MAX_WINDOW_TOKENS
        if cut:
            w = w[-MAX_WINDOW_TOKENS:]
        return self.pre + self.head + w, cut

    def packed(self, pre, docs, sufs=None):
        """Scores of docs packed after pre. ``sufs`` are their encoded suffixes when already built."""
        if sufs is None:
            sufs = [self.doc(d) for d in docs]
        P = len(pre)
        flat_ids = list(pre)
        flat_pos = list(range(P))
        flat_blk = [-1] * P
        last_idx = []
        offset = P
        for k, s in enumerate(sufs):
            n = len(s)
            flat_ids.extend(s)
            flat_pos.extend(range(P, P + n))
            flat_blk.extend([k] * n)
            offset += n
            last_idx.append(offset - 1)
        ids = torch.tensor(flat_ids, dtype=torch.long, device="cuda").unsqueeze(0)
        T = ids.shape[1]
        pos = torch.tensor(flat_pos, dtype=torch.long, device="cuda").unsqueeze(0)
        if self.attention == "flex":
            mask = _make_flex(flat_blk, P, last_idx)
        else:
            blk = torch.tensor(flat_blk, dtype=torch.int32, device="cuda")
            q = torch.arange(T, device="cuda")
            allow = q.unsqueeze(0) <= q.unsqueeze(1)
            same = blk.unsqueeze(0) == blk.unsqueeze(1)
            same |= blk.unsqueeze(0) == -1
            allow &= same
            del same, blk, q
            dt = torch.bfloat16
            mask = torch.full((1, 1, T, T), torch.finfo(dt).min, dtype=dt, device="cuda")
            mask.masked_fill_(allow, 0)
            del allow
        last = torch.tensor(last_idx, dtype=torch.long, device="cuda")
        h = self._decoder(input_ids=ids, position_ids=pos, attention_mask=mask, use_cache=False).last_hidden_state
        w = getattr(self, "_yes_no_w", None)
        if w is None:
            w = self.causal.lm_head.weight[[self.yes, self.no]]
        return _logit_difference(h[0, last], w)

    def score(self, window: str, docs: list[str], pre=None, doc_tokens=None) -> tuple[list[float], dict]:
        """One score per doc, plus the input sizes for the log. ``pre`` is ``prefix(window)`` if already built.

        ``doc_tokens`` are the encoded suffixes ``doc(d)`` of ``docs`` when the caller already holds them
        (``routing.Plan.doc_tokens``): exactly those lists are packed, without reading the doc cache.
        """
        if doc_tokens is not None and len(doc_tokens) != len(docs):
            raise ValueError("doc_tokens must hold one token list per doc")
        with torch.inference_mode():
            pre, cut = self.prefix(window) if pre is None else pre
            room = MAX_TOKENS - len(pre)
            chunks, cur, n = [], [], 0
            for j, d in enumerate(docs):
                s = len(self.doc(d) if doc_tokens is None else doc_tokens[j])
                if s > room:
                    raise ValueError(f"entry {j} of {s} tokens does not fit after a {len(pre)}-token prefix")
                if cur and n + s > room:
                    chunks.append(cur)
                    cur, n = [], 0
                cur.append(j)
                n += s
            if cur:
                chunks.append(cur)
            out: list[float] = [0.0] * len(docs)
            for c in chunks:
                part = [docs[j] for j in c]
                scores = self.packed(pre, part) if doc_tokens is None else \
                    self.packed(pre, part, sufs=[doc_tokens[j] for j in c])
                for j, s in zip(c, scores.tolist()):
                    out[j] = s
            return out, {"window_tokens": len(pre) - len(self.pre) - len(self.head), "window_cut": cut,
                         "sequences": len(chunks)}
