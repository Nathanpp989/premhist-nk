"""
semantic_grounding.py - rank what the plant DOES have against a word it does not.

`llm_runtime.call_ollama_embeddings` has existed all along, and `settings.ollama_embed_model` is
a configured field with a docstring explaining why it is deliberately separate from the chat model
(so a purpose-built embedder such as `nomic-embed-text` can be used, and so swapping the chat LLM
does not disturb embeddings). Nothing called either of them.

Meanwhile grounding is keyword search - one `search_points(noun)` per noun of the request - which
is why unmatched words are the leading cause of refusals. A request saying "seal flow" finds
nothing when the tag is `SIM-FIC-301.PV` described as "discharge flow", and Describe answers that
the plant has no data about seal flow.

WHAT THIS DOES, AND DELIBERATELY DOES NOT DO
--------------------------------------------
It improves the REFUSAL, not the drafting. When a request names something the plant does not have,
the suggestions offered alongside the refusal are ranked by meaning instead of by shared letters,
so a tester reads "no 'seal flow'; the closest are Discharge Flow, Suction Pressure" rather than
three unrelated names.

It does NOT feed similar-but-unmatched tags into the model's grounding. That would let a plausible
near-miss be drafted against as though it were what was asked for, turning an honest refusal into
a confident wrong answer - a worse failure than the one being fixed. Narrowing the blast radius to
the refusal text means a bad similarity score costs a poor suggestion, never a wrong calc.

OFF BY DEFAULT. Set `ORCH_SEMANTIC_GROUNDING=1` to turn it on. A new inference path should not
start running for every install because a patch landed, and the embed model may not be pulled.

Every failure is silent and total: no embedder, no model pulled, a timeout, a budget overrun, or
a corpus too large all return nothing, and the caller falls back to the word-overlap suggestions
it used before. Nothing here can refuse a draft or slow one past its budget.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ENABLED_ENV = "ORCH_SEMANTIC_GROUNDING"
BUDGET_ENV = "ORCH_SEMANTIC_BUDGET_S"

MAX_CORPUS = 300            # names embedded for one ranking; beyond this it is not worth the wait
DEFAULT_BUDGET_S = 15.0     # hard ceiling on the whole ranking, including every embedding call
MIN_SCORE = 0.55            # below this, "closest" is not close enough to be worth printing
TOP_K = 3

# Vectors live for the process, keyed by (model, text). A plant's names do not change between
# requests, so the second refusal in a session costs one embedding call (the noun) rather than
# the whole corpus again.
_VECTORS: Dict[Tuple[str, str], List[float]] = {}
_VECTOR_CACHE_MAX = 4000
_LOCK = asyncio.Lock()


def enabled() -> bool:
    raw = (os.environ.get(ENABLED_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def budget_s() -> float:
    raw = (os.environ.get(BUDGET_ENV) or "").strip()
    if not raw:
        return DEFAULT_BUDGET_S
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_BUDGET_S


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity, 0.0 for a zero vector or a length mismatch rather than an exception."""
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    dot = na = nb = 0.0
    for i in range(n):
        x, y = float(a[i]), float(b[i])
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / math.sqrt(na * nb)


def cache_stats() -> Dict[str, Any]:
    return {"vectors": len(_VECTORS), "max": _VECTOR_CACHE_MAX,
            "enabled": enabled(), "budget_s": budget_s()}


def clear_cache() -> int:
    n = len(_VECTORS)
    _VECTORS.clear()
    return n


async def _embed_one(text: str, embed: Callable[..., Any], model: str,
                     deadline: float) -> Optional[List[float]]:
    """One vector, cached. None on any failure or once the deadline has passed."""
    key = (model, text)
    hit = _VECTORS.get(key)
    if hit is not None:
        return hit
    if time.monotonic() >= deadline:
        return None
    try:
        got = embed(text)
        if asyncio.iscoroutine(got) or isinstance(got, asyncio.Future):
            got = await asyncio.wait_for(got, timeout=max(0.1, deadline - time.monotonic()))
    except Exception:                                # noqa: BLE001 - never fatal
        return None
    if not isinstance(got, (list, tuple)) or not got:
        return None
    vec = [float(v) for v in got]
    if len(_VECTORS) < _VECTOR_CACHE_MAX:
        _VECTORS[key] = vec
    return vec


async def rank(term: str, corpus: Sequence[Tuple[str, str]], *,
               embed: Optional[Callable[..., Any]] = None, model: Optional[str] = None,
               top_k: int = TOP_K, min_score: float = MIN_SCORE,
               budget: Optional[float] = None) -> List[Tuple[str, float]]:
    """The entries of `corpus` closest in meaning to `term`, best first.

    `corpus` is (label, text_to_embed) pairs - the label is what the caller will show, the text is
    what is compared, so a tag can be ranked on "SIM-FIC-301.PV discharge flow" while being shown
    as its name alone.

    Returns [] for anything that is not a clean success: disabled, no embedder, a term that will
    not embed, a corpus over MAX_CORPUS, a blown budget, or nothing scoring above `min_score`.
    The caller never has to tell those apart - [] always means "carry on as before"."""
    if not enabled() or not term or not corpus:
        return []
    if len(corpus) > MAX_CORPUS:
        return []
    if embed is None:
        try:
            from .llm_runtime import call_ollama_embeddings
            embed = call_ollama_embeddings
        except Exception:                            # noqa: BLE001
            return []
    if model is None:
        try:
            from .settings import get_settings
            model = str(get_settings().ollama_embed_model)
        except Exception:                            # noqa: BLE001
            model = "default"
    deadline = time.monotonic() + (budget if budget is not None else budget_s())

    async with _LOCK:
        q = await _embed_one(term, embed, model, deadline)
        if q is None:
            return []
        scored: List[Tuple[str, float]] = []
        for label, text in corpus:
            if time.monotonic() >= deadline:
                break                                # keep what was ranked, never raise
            v = await _embed_one(text or label, embed, model, deadline)
            if v is None:
                continue
            s = cosine(q, v)
            if s >= min_score:
                scored.append((label, s))
    scored.sort(key=lambda p: (-p[1], p[0]))
    return scored[:max(1, top_k)]


async def closest_in_plant(term: str, corpus: Sequence[Tuple[str, str]],
                           **kw: Any) -> List[str]:
    """`rank`, as labels only - what a refusal message wants."""
    return [label for label, _score in await rank(term, corpus, **kw)]


__all__ = ["enabled", "budget_s", "cosine", "rank", "closest_in_plant", "cache_stats",
           "clear_cache", "ENABLED_ENV", "BUDGET_ENV", "MAX_CORPUS", "DEFAULT_BUDGET_S",
           "MIN_SCORE", "TOP_K"]
