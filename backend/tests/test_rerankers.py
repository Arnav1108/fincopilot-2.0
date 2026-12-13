"""Reranker package (plan S5; spec reqs 9-24, 91c). No network: providers use injected transports."""
import asyncio
import hashlib
import uuid

import pytest

from app.services.rerankers import (
    RERANK_INSTRUCTION,
    RerankDoc,
    Reranker,
    RerankHTTPError,
    RerankResult,
)
from app.services.rerankers import base
from app.services.rerankers.passthrough import PassthroughReranker


# ── contract (reqs 9, 11, 12, 13) ──────────────────────────────────────────────

def test_instruction_constant_and_sha():
    assert RERANK_INSTRUCTION == (
        "Given a question about a company's SEC filings, rank passages by whether they contain "
        "the facts needed to answer it."
    )
    assert base.RERANK_INSTRUCTION_SHA256 == hashlib.sha256(RERANK_INSTRUCTION.encode()).hexdigest()


def test_http_error_carries_status():
    err = RerankHTTPError(503)
    assert err.status == 503 and "503" in str(err)
    assert issubclass(RerankHTTPError, base.RerankError)


def test_passthrough_satisfies_the_protocol_and_keeps_order():
    reranker = PassthroughReranker()
    assert isinstance(reranker, Reranker)
    assert (reranker.name, reranker.supports_instruction) == ("passthrough", False)
    docs = [RerankDoc(uuid.uuid4(), f"doc {i}") for i in range(4)]
    out = asyncio.run(reranker.rerank("q", RERANK_INSTRUCTION, docs, top_n=3))
    assert [r.chunk_id for r in out] == [d.chunk_id for d in docs[:3]]
    assert all(isinstance(r, RerankResult) for r in out)
    assert [r.score for r in out] == sorted((r.score for r in out), reverse=True)
