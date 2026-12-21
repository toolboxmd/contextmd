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
import sys
from collections import OrderedDict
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

MODELS = {"qwen3-4b": ("Qwen/Qwen3-Reranker-4B", "22e683669bc0f0bd69640a1354a6d0aebcfeede5")}
MAX_WINDOW_TOKENS = 6144  # newest window tokens kept; the current message is last
MAX_TOKENS = 12288  # one packed sequence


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


class Scorer:
    def __init__(self, model: str, instruction: str, adapter: str | None, quant: str = "none",
                 compile: bool = False, max_doc_cache: int = MAX_DOC_CACHE):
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
        if compile:
            m.model = torch.compile(m.model, dynamic=True)
        self.causal = m
        enc = lambda s: self.tok.encode(s, add_special_tokens=False)
        self.enc = enc
        self.pre = enc("<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and "
                       "the Instruct provided. Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n"
                       "<|im_start|>user\n")
        self.head = enc(f"<Instruct>: {instruction}\n<Query>: ")
        self.suf = enc("<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n")
        self.yes, self.no = self.tok.convert_tokens_to_ids("yes"), self.tok.convert_tokens_to_ids("no")
        self._docs = _DocCache(max_doc_cache)

    def doc(self, text):
        return self._docs.get_or_encode(text, lambda t: self.enc(f"\n<Document>: {t}") + self.suf)

    def prefix(self, window):
        """The prefix tokens and whether the window was cut from its oldest end."""
        w = self.enc(window)
        cut = len(w) > MAX_WINDOW_TOKENS
        if cut:
            w = w[-MAX_WINDOW_TOKENS:]
        return self.pre + self.head + w, cut

    def packed(self, pre, docs):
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
        h = self.causal.model(input_ids=ids, position_ids=pos, attention_mask=mask, use_cache=False).last_hidden_state
        w = self.causal.lm_head.weight[[self.yes, self.no]]
        return _logit_difference(h[0, last], w)

    def score(self, window: str, docs: list[str]) -> tuple[list[float], dict]:
        """One score per doc, plus the input sizes for the log."""
        with torch.inference_mode():
            pre, cut = self.prefix(window)
            room = MAX_TOKENS - len(pre)
            chunks, cur, n = [], [], 0
            for j, d in enumerate(docs):
                s = len(self.doc(d))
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
                for j, s in zip(c, self.packed(pre, [docs[j] for j in c]).tolist()):
                    out[j] = s
            return out, {"window_tokens": len(pre) - len(self.pre) - len(self.head), "window_cut": cut,
                         "sequences": len(chunks)}
