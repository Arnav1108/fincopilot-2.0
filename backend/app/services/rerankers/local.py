"""Local cross-encoder reranker, test and offline comparison only (spec req 17).

``sentence_transformers`` is imported lazily: it is the optional ``rerank-local`` extra,
and ``validate_rerank_config`` refuses this provider without it or in production.
"""
from __future__ import annotations

import asyncio
import math
from typing import Any

from app.services.rerankers.base import RerankDoc, RerankResult

LOCAL_DEFAULT_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"


def sigmoid(logit: float) -> float:
    """Logistic map of a cross-encoder logit into (0, 1), the hosted providers' scale."""
    if logit >= 0:
        return 1.0 / (1.0 + math.exp(-logit))
    z = math.exp(logit)
    return z / (1.0 + z)


class LocalReranker:
    name = "local"
    supports_instruction = False

    def __init__(self, model: str = LOCAL_DEFAULT_MODEL) -> None:
        self.model = model or LOCAL_DEFAULT_MODEL
        self._encoder: Any = None

    def _load(self) -> Any:
        if self._encoder is None:
            from sentence_transformers import CrossEncoder  # type: ignore[import-untyped]

            self._encoder = CrossEncoder(self.model)
        return self._encoder

    def _predict(self, pairs: list[tuple[str, str]]) -> list[float]:
        return [float(x) for x in self._load().predict(pairs)]

    async def rerank(self, query: str, instruction: str, docs: list[RerankDoc], top_n: int) -> list[RerankResult]:
        if not docs:
            return []
        logits = await asyncio.to_thread(self._predict, [(query, d.text) for d in docs])
        results = [RerankResult(d.chunk_id, sigmoid(x)) for d, x in zip(docs, logits)]
        results.sort(key=lambda r: (-r.score, r.chunk_id))
        return results[:top_n]
