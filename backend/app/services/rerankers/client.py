"""Resilience wrapper around a reranker (spec reqs 19-23, 99, 110; edge cases 145-149).

One deadline covers the whole step (attempts and jitter). At most one retry, after
100-300 ms of jitter, for a connection error, HTTP 429 or 5xx, and only when at least
``RETRY_MIN_REMAINING_S`` of the deadline would remain. The wrapper never raises:
it returns an outcome that retrieval turns into ``rerank_mode`` and ``rerank_error``.
"""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

import structlog

from app.services.rerankers.base import (
    RerankConnectionError,
    RerankDoc,
    Reranker,
    RerankError,
    RerankHTTPError,
    RerankInvalidResponse,
    RerankResult,
    RerankTimeout,
)

logger = structlog.get_logger(__name__)

RETRY_MIN_REMAINING_S = 0.2
JITTER_S = (0.1, 0.3)

Clock = Callable[[], float]
RerankErrorCode = Literal["timeout", "http_429", "http_5xx", "http_4xx", "connection", "invalid_response"]

_wait_for = asyncio.wait_for  # module-level so tests can spy on the per-attempt budget


@dataclass(frozen=True)
class RerankOutcome:
    mode: Literal["applied", "fallback"]
    results: list[RerankResult] | None
    attempts: int
    error: RerankErrorCode | None = None


def error_code(exc: RerankError) -> RerankErrorCode:
    if isinstance(exc, RerankTimeout):
        return "timeout"
    if isinstance(exc, RerankConnectionError):
        return "connection"
    if isinstance(exc, RerankHTTPError):
        if exc.status == 429:
            return "http_429"
        return "http_5xx" if exc.status >= 500 else "http_4xx"
    return "invalid_response"


def _retryable(exc: RerankError) -> bool:
    if isinstance(exc, RerankConnectionError):
        return True
    return isinstance(exc, RerankHTTPError) and (exc.status == 429 or exc.status >= 500)


async def _attempt(reranker: Reranker, query: str, instruction: str, docs: list[RerankDoc],
                   top_n: int, remaining: float) -> list[RerankResult]:
    if remaining <= 0:
        raise RerankTimeout("rerank deadline reached")
    try:
        return await _wait_for(reranker.rerank(query, instruction, docs, top_n), remaining)
    except asyncio.TimeoutError:
        raise RerankTimeout("rerank deadline reached") from None
    except RerankError:
        raise
    except Exception as exc:  # req 11: anything else is an invalid response; no message text
        raise RerankInvalidResponse(f"unexpected {type(exc).__name__}") from None


async def rerank_with_resilience(
    reranker: Reranker,
    query: str,
    instruction: str,
    docs: list[RerankDoc],
    top_n: int,
    *,
    timeout_s: float,
    clock: Clock = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
) -> RerankOutcome:
    deadline = clock() + timeout_s
    attempts = 0
    try:
        try:
            attempts += 1
            results = await _attempt(reranker, query, instruction, docs, top_n, deadline - clock())
        except RerankError as first:
            pause = jitter(*JITTER_S)
            if not _retryable(first) or deadline - clock() - pause < RETRY_MIN_REMAINING_S:
                raise
            await sleep(pause)
            attempts += 1
            results = await _attempt(reranker, query, instruction, docs, top_n, deadline - clock())
    except RerankError as exc:
        return RerankOutcome("fallback", None, attempts, error_code(exc))
    return RerankOutcome("applied", results, attempts)
