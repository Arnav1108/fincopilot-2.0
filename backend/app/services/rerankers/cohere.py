"""Cohere rerank (v2) over HTTPS (spec reqs 15, 16). No vendor SDK.

Checked 2026-12-13 against docs.cohere.com/reference/rerank, /docs/rerank-overview and
/docs/models (docs only, no API call):
- POST https://api.cohere.com/v2/rerank, ``Authorization: Bearer``; version in the path.
- Body: model, query, documents (1,000 at most recommended), top_n; max_tokens_per_doc
  defaults to 4096 and truncates.
- Response: ``results: [{index, relevance_score}]`` most to least relevant, ``meta``.
- Models: rerank-v5.0-pro, rerank-v5.0-fast ("Rerank 5 Fast"), rerank-v4.0-pro/-fast,
  rerank-v3.5. No model documents a natural-language instruction, so it is never sent.
"""
from __future__ import annotations

from typing import Any

from app.services.rerankers._hosted import HostedReranker

COHERE_RERANK_URL = "https://api.cohere.com/v2/rerank"
COHERE_INSTRUCTION_MODELS: frozenset[str] = frozenset()
COHERE_MAX_DOCS = 1000


class CohereReranker(HostedReranker):
    name = "cohere"
    url = COHERE_RERANK_URL
    result_key = "results"
    instruction_models = COHERE_INSTRUCTION_MODELS
    max_docs = COHERE_MAX_DOCS

    def _body(self, query: str, documents: list[str], top_n: int) -> dict[str, Any]:
        return {"model": self.model, "query": query, "documents": documents, "top_n": top_n}
