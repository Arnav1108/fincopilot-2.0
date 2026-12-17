"""Voyage AI rerank over HTTPS (spec reqs 14, 16). No vendor SDK.

Checked 2026-12-13 against docs.voyageai.com/reference/reranker-api and
docs.voyageai.com/docs/reranker (docs only, no API call):
- POST https://api.voyageai.com/v1/rerank, ``Authorization: Bearer``; version in the path.
- Body: query, documents (at most 1,000), model, top_k, truncation (default true),
  return_documents (default false).
- Response: ``data: [{index, relevance_score}]`` sorted by descending score, ``usage``.
- Models: rerank-3 and rerank-3-lite (current), rerank-2.5 and rerank-2.5-lite (older).
  Instructions are documented only for rerank-2.5 and rerank-2.5-lite.
- Limits (rerank-3 family): query 8,000 tokens, query + one document 32,000, 600K tokens
  per request; 50 x 800-token candidates stay well inside, so all are sent.
"""
from __future__ import annotations

from typing import Any

from app.services.rerankers._hosted import HostedReranker

VOYAGE_RERANK_URL = "https://api.voyageai.com/v1/rerank"
VOYAGE_INSTRUCTION_MODELS = frozenset({"rerank-2.5", "rerank-2.5-lite"})
VOYAGE_MAX_DOCS = 1000


class VoyageReranker(HostedReranker):
    name = "voyage"
    url = VOYAGE_RERANK_URL
    result_key = "data"
    instruction_models = VOYAGE_INSTRUCTION_MODELS
    max_docs = VOYAGE_MAX_DOCS

    def _body(self, query: str, documents: list[str], top_n: int) -> dict[str, Any]:
        return {
            "query": query,
            "documents": documents,
            "model": self.model,
            "top_k": top_n,
            "truncation": True,
            "return_documents": False,
        }
