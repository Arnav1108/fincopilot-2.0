"""Resilience wrapper around a reranker (spec reqs 19-23, 99, 110; edge cases 145-149).

One deadline covers the whole step (attempts and jitter). At most one retry, after
100-300 ms of jitter, for a connection error, HTTP 429 or 5xx, and only when at least
``RETRY_MIN_REMAINING_S`` of the deadline would remain. A per-process, per-(provider,
model) circuit breaker counts each failed logical call once. The wrapper never raises:
it returns an outcome that retrieval turns into ``rerank_mode`` and ``rerank_error``.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections import deque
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
BREAKER_THRESHOLD = 5
BREAKER_WINDOW_S = 60.0
BREAKER_OPEN_S = 60.0

Clock = Callable[[], float]
RerankErrorCode = Literal["timeout", "http_429", "http_5xx", "http_4xx", "connection", "invalid_response"]

_wait_for = asyncio.wait_for  # module-level so tests can spy on the per-attempt budget


@dataclass(frozen=True)
class RerankOutcome:
    mode: Literal["applied", "fallback", "circuit_open"]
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


class CircuitBreaker:
    """Opens after ``BREAKER_THRESHOLD`` failures within ``BREAKER_WINDOW_S``; stays open
    ``BREAKER_OPEN_S``; then lets one trial call through (req 22)."""

    def __init__(self, provider: str, model: str, clock: Clock = time.monotonic) -> None:
        self.provider, self.model, self._clock = provider, model, clock
        self.state: Literal["closed", "open", "half_open"] = "closed"
        self._failures: deque[float] = deque()
        self._opened_at = 0.0
        self._trial_in_flight = False

    def _log(self, level: str, event: str) -> None:
        getattr(logger, level)(event, provider=self.provider, model=self.model)

    def allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open" and self._clock() - self._opened_at >= BREAKER_OPEN_S:
            self.state, self._trial_in_flight = "half_open", False
            self._log("info", "rerank_circuit_half_open")
        if self.state == "half_open" and not self._trial_in_flight:
            self._trial_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        if self.state != "closed":  # the trial succeeded: close and clear the window
            self.state = "closed"
            self._failures.clear()
            self._log("info", "rerank_circuit_closed")
        self._trial_in_flight = False

    def record_failure(self) -> None:
        now = self._clock()
        if self.state == "half_open":
            self._open(now)
            return
        self._failures.append(now)
        while self._failures and now - self._failures[0] > BREAKER_WINDOW_S:
            self._failures.popleft()
        if len(self._failures) >= BREAKER_THRESHOLD:
            self._open(now)

    def _open(self, now: float) -> None:
        self.state, self._opened_at, self._trial_in_flight = "open", now, False
        self._failures.clear()
        self._log("warning", "rerank_circuit_opened")


_breakers: dict[tuple[str, str], CircuitBreaker] = {}


def get_breaker(provider: str, model: str, clock: Clock = time.monotonic) -> CircuitBreaker:
    key = (provider, model)
    if key not in _breakers:
        _breakers[key] = CircuitBreaker(provider, model, clock)
    return _breakers[key]


def reset_breakers() -> None:
    _breakers.clear()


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
    breaker: CircuitBreaker | None = None,
    clock: Clock = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
) -> RerankOutcome:
    deadline = clock() + timeout_s
    breaker = breaker or get_breaker(reranker.name, reranker.model)
    if not breaker.allow():
        return RerankOutcome("circuit_open", None, attempts=0)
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
        breaker.record_failure()  # req 21: one failure per logical call
        return RerankOutcome("fallback", None, attempts, error_code(exc))
    breaker.record_success()
    return RerankOutcome("applied", results, attempts)
