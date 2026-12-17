"""Reranker contract: documents, results, the protocol and its errors (spec reqs 9, 11, 12)."""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

# Req 12. Its SHA-256 is recorded in the eval config snapshot.
RERANK_INSTRUCTION = (
    "Given a question about a company's SEC filings, rank passages by whether they contain "
    "the facts needed to answer it."
)
RERANK_INSTRUCTION_SHA256 = hashlib.sha256(RERANK_INSTRUCTION.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RerankDoc:
    chunk_id: uuid.UUID
    text: str


@dataclass(frozen=True)
class RerankResult:
    chunk_id: uuid.UUID
    score: float


@runtime_checkable
class Reranker(Protocol):
    name: str
    model: str
    supports_instruction: bool

    async def rerank(
        self, query: str, instruction: str, docs: list[RerankDoc], top_n: int
    ) -> list[RerankResult]: ...


class RerankError(Exception):
    """Base of the errors a provider may raise (req 11). Messages never carry the API
    key or the response body."""


class RerankTimeout(RerankError):
    pass


class RerankHTTPError(RerankError):
    def __init__(self, status: int, message: str = ""):
        self.status = status
        super().__init__(message or f"rerank HTTP error {status}")


class RerankConnectionError(RerankError):
    pass


class RerankInvalidResponse(RerankError):
    pass


class RerankConfigError(ValueError):
    """Invalid reranker settings (req 24); stops startup (req 25)."""
