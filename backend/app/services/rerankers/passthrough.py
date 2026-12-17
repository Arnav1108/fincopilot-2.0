"""The control provider (req 13): retrieval never calls it (req 34); it exists so that
``RERANK_PROVIDER=passthrough`` resolves to a provider object."""
from __future__ import annotations

from app.services.rerankers.base import RerankDoc, RerankResult


class PassthroughReranker:
    name = "passthrough"
    supports_instruction = False

    def __init__(self, model: str = "") -> None:
        self.model = model

    async def rerank(
        self, query: str, instruction: str, docs: list[RerankDoc], top_n: int
    ) -> list[RerankResult]:
        """Input order, scores descending from 1.0; for completeness only."""
        n = max(len(docs), 1)
        return [RerankResult(d.chunk_id, 1.0 - i / n) for i, d in enumerate(docs[:top_n])]
