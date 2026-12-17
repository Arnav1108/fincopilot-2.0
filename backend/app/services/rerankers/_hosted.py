"""Shared HTTPS client and response checks for the hosted rerank APIs (reqs 14-16, 98, 102).

Error messages carry only a status or an exception type: never the key or a body.
"""
from __future__ import annotations

import math
from typing import Any

import httpx

from app.services.rerankers.base import (
    RerankConnectionError,
    RerankDoc,
    RerankHTTPError,
    RerankInvalidResponse,
    RerankResult,
    RerankTimeout,
)


def parse_ranked(items: Any, sent: list[RerankDoc], top_n: int) -> list[RerankResult]:
    """``[{index, relevance_score}, ...]`` -> results sorted by score, ties by chunk id.
    Unknown, duplicate or out-of-range index, a non-numeric score, or a count other than
    ``top_n`` (more, req 16; fewer would break req 30's result count, A35) raise
    ``RerankInvalidResponse``."""
    if not isinstance(items, list) or len(items) != top_n:
        raise RerankInvalidResponse("rerank response: missing result list or not top_n items")
    seen: set[int] = set()
    results = []
    for item in items:
        index = item.get("index") if isinstance(item, dict) else None
        score = item.get("relevance_score") if isinstance(item, dict) else None
        if type(index) is not int or not 0 <= index < len(sent) or index in seen:
            raise RerankInvalidResponse("rerank response: unknown, duplicate or out-of-range index")
        if type(score) not in (int, float) or not math.isfinite(score):
            raise RerankInvalidResponse("rerank response: non-numeric score")
        seen.add(index)
        results.append(RerankResult(sent[index].chunk_id, float(score)))
    results.sort(key=lambda r: (-r.score, r.chunk_id))
    return results


class HostedReranker:
    """One vendor's rerank endpoint. Subclasses set the constants and the body shape."""

    name = ""
    url = ""
    result_key = ""
    instruction_models: frozenset[str] = frozenset()
    max_docs = 1000

    def __init__(self, model: str, api_key: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.model = model
        self.supports_instruction = model in self.instruction_models
        self._api_key = api_key
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def __repr__(self) -> str:  # never show the key
        return f"{type(self).__name__}(model={self.model!r})"

    def _body(self, query: str, documents: list[str], top_n: int) -> dict[str, Any]:
        raise NotImplementedError

    def docs_sent(self, n: int) -> int:
        """How many of ``n`` candidates one request carries (req 16: ``rerank_docs_sent``)."""
        return min(n, self.max_docs)

    async def rerank(self, query: str, instruction: str, docs: list[RerankDoc], top_n: int) -> list[RerankResult]:
        sent = docs[: self.docs_sent(len(docs))]
        top_n = min(top_n, len(sent))
        if self.supports_instruction and instruction:
            query = f"{instruction}\n\n{query}"
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self._transport, timeout=httpx.Timeout(10.0))
        try:
            response = await self._client.post(
                self.url,
                json=self._body(query, [d.text for d in sent], top_n),
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        except httpx.TimeoutException as exc:
            raise RerankTimeout(f"rerank request timed out ({type(exc).__name__})") from None
        except httpx.HTTPError as exc:
            raise RerankConnectionError(f"rerank connection failed ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise RerankHTTPError(response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise RerankInvalidResponse("rerank response is not JSON") from None
        items = payload.get(self.result_key) if isinstance(payload, dict) else None
        return parse_ranked(items, sent, top_n)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
