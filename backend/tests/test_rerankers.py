"""Reranker package (plan S5; spec reqs 9-24, 91c). No network: providers use injected transports."""
import asyncio
import hashlib
import time
import importlib.util
import re
import uuid

import pytest

from app.config import Settings
from app.services.rerankers import (
    RERANK_INSTRUCTION,
    RerankConfigError,
    RerankDoc,
    Reranker,
    RerankHTTPError,
    RerankResult,
    get_reranker,
    validate_rerank_config,
)
from app.services.rerankers import base, registry
from app.services.rerankers.passthrough import PassthroughReranker


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture(autouse=True)
def _fresh_cache():
    registry.clear_reranker_cache()
    yield
    registry.clear_reranker_cache()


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


# ── registry (req 18) ──────────────────────────────────────────────────────────

def test_get_reranker_is_cached_per_provider_and_model():
    s = _settings()
    first = get_reranker(s)
    assert isinstance(first, PassthroughReranker) and get_reranker(s) is first


def test_injected_transport_is_never_cached():
    s = _settings()
    assert get_reranker(s, transport=object()) is not get_reranker(s)


def test_effective_model_for_local_defaults_to_minilm():
    assert registry.effective_model(_settings(RERANK_PROVIDER="local")) == "cross-encoder/ms-marco-MiniLM-L-6-v2"
    assert registry.effective_model(_settings(RERANK_PROVIDER="local", RERANK_MODEL="m")) == "m"
    assert registry.effective_model(_settings(RERANK_PROVIDER="voyage", RERANK_MODEL="rerank-3")) == "rerank-3"


# ── validate_rerank_config (req 24) ────────────────────────────────────────────

def test_passthrough_without_keys_is_valid():
    validate_rerank_config(_settings(VOYAGE_API_KEY="", COHERE_API_KEY=""))


def test_hosted_providers_with_key_and_model_are_valid():
    validate_rerank_config(_settings(RERANK_PROVIDER="voyage", VOYAGE_API_KEY="k", RERANK_MODEL="rerank-3"))
    validate_rerank_config(_settings(RERANK_PROVIDER="cohere", COHERE_API_KEY="k", RERANK_MODEL="rerank-v5.0-fast"))


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"RERANK_PROVIDER": "voyage", "RERANK_MODEL": "rerank-3"}, "RERANK_PROVIDER=voyage needs VOYAGE_API_KEY"),
        ({"RERANK_PROVIDER": "cohere", "RERANK_MODEL": "m"}, "RERANK_PROVIDER=cohere needs COHERE_API_KEY"),
        ({"RERANK_PROVIDER": "voyage", "VOYAGE_API_KEY": "k"}, "RERANK_PROVIDER=voyage needs RERANK_MODEL"),
        ({"RERANK_PROVIDER": "cohere", "COHERE_API_KEY": "k"}, "RERANK_PROVIDER=cohere needs RERANK_MODEL"),
        ({"RERANK_MIN": 0}, "need 1 <= RERANK_MIN (0)"),
        ({"RERANK_MIN": 11}, "RERANK_MIN (11) <= RERANK_MAX (10)"),
        ({"RERANK_MAX": 60}, "RERANK_MAX (60) <= RERANK_CANDIDATES (50)"),
        ({"RERANK_CANDIDATES": 101, "RERANK_MAX": 10}, "RERANK_CANDIDATES (101) <= 100"),
        ({"RERANK_FLOOR": 1.5}, "RERANK_FLOOR=1.5 must be empty (no floor) or within [0, 1]"),
        ({"RERANK_FLOOR": -0.1}, "RERANK_FLOOR=-0.1"),
        ({"RERANK_TIMEOUT_S": 0}, "RERANK_TIMEOUT_S=0.0 must be > 0"),
    ],
)
def test_invalid_config_raises_with_its_message(overrides, message):
    with pytest.raises(RerankConfigError, match=re.escape(message)):
        validate_rerank_config(_settings(**{"VOYAGE_API_KEY": "", "COHERE_API_KEY": "", **overrides}))


def test_unknown_provider_set_at_runtime_is_rejected(monkeypatch):
    s = _settings()
    monkeypatch.setattr(s, "RERANK_PROVIDER", "openai", raising=False)
    with pytest.raises(RerankConfigError, match=re.escape("is not one of passthrough|voyage|cohere|local")):
        validate_rerank_config(s)


def test_local_without_the_extra(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None)
    with pytest.raises(RerankConfigError) as exc:
        validate_rerank_config(_settings(RERANK_PROVIDER="local"))
    assert str(exc.value) == 'RERANK_PROVIDER=local needs the optional extra: pip install ".[rerank-local]"'


def test_local_is_refused_in_production(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: object())
    validate_rerank_config(_settings(RERANK_PROVIDER="local"))
    with pytest.raises(RerankConfigError, match="not allowed when APP_ENV=production"):
        validate_rerank_config(_settings(RERANK_PROVIDER="local", APP_ENV="production"))


def test_error_messages_never_contain_the_key():
    secret = "vk-secret-123"
    with pytest.raises(RerankConfigError) as exc:
        validate_rerank_config(_settings(RERANK_PROVIDER="voyage", VOYAGE_API_KEY=secret))
    assert secret not in str(exc.value)


# ── resilience wrapper (plan S5-2; reqs 19-21) ─────────────────────────────────

from structlog.testing import capture_logs  # noqa: E402

from app.services.rerankers import client  # noqa: E402
from app.services.rerankers.base import (  # noqa: E402
    RerankConnectionError,
    RerankInvalidResponse,
    RerankTimeout,
)


class FakeClock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds

    sleeps: list


class Scripted:
    """A reranker whose attempts follow a script of (seconds taken, error or None)."""

    name, model, supports_instruction = "fake", "m1", False

    def __init__(self, clock: FakeClock, script):
        self.clock, self.script, self.calls = clock, list(script), 0

    async def rerank(self, query, instruction, docs, top_n):
        took, error = self.script[self.calls]
        self.calls += 1
        self.clock.t += took
        if error is not None:
            raise error
        return [RerankResult(d.chunk_id, 0.5) for d in docs[:top_n]]


DOCS = [RerankDoc(uuid.UUID(int=i), f"doc {i}") for i in range(3)]


def _run(reranker, clock, *, breaker=None, timeout_s=1.5, jitter=0.2, budgets=None, monkeypatch=None):
    clock.sleeps = []
    if budgets is not None:
        async def spy(aw, timeout):
            budgets.append(round(timeout, 6))
            return await aw
        monkeypatch.setattr(client, "_wait_for", spy)
    return asyncio.run(client.rerank_with_resilience(
        reranker, "q", RERANK_INSTRUCTION, DOCS, 2, timeout_s=timeout_s,
        breaker=breaker or client.CircuitBreaker("fake", "m1", clock),
        clock=clock, sleep=clock.sleep, jitter=lambda lo, hi: jitter,
    ))


@pytest.mark.parametrize("error", [RerankHTTPError(503), RerankHTTPError(429), RerankConnectionError("x")])
def test_retry_once_at_0_2_s_with_only_the_remaining_budget(error, monkeypatch):
    clock, budgets = FakeClock(), []
    out = _run(Scripted(clock, [(0.2, error), (0.1, None)]), clock, budgets=budgets, monkeypatch=monkeypatch)
    assert (out.mode, out.attempts, out.error) == ("applied", 2, None)
    assert len(out.results) == 2 and clock.sleeps == [0.2]
    assert budgets == [1.5, pytest.approx(1.5 - 0.2 - 0.2)]


def test_jitter_is_drawn_from_100_to_300_ms():
    seen = []
    clock = FakeClock()
    clock.sleeps = []
    asyncio.run(client.rerank_with_resilience(
        Scripted(clock, [(0.2, RerankHTTPError(503)), (0.1, None)]), "q", "", DOCS, 2, timeout_s=1.5,
        breaker=client.CircuitBreaker("fake", "m1", clock), clock=clock, sleep=clock.sleep,
        jitter=lambda lo, hi: seen.append((lo, hi)) or 0.15,
    ))
    assert seen == [(0.1, 0.3)] and clock.sleeps == [0.15]


def test_no_retry_at_1_2_s():
    clock = FakeClock()
    out = _run(Scripted(clock, [(1.2, RerankHTTPError(503))]), clock)
    assert (out.mode, out.attempts, out.error) == ("fallback", 1, "http_5xx") and clock.sleeps == []


def test_retry_that_also_fails_reports_the_last_error():
    clock = FakeClock()
    out = _run(Scripted(clock, [(0.1, RerankHTTPError(503)), (0.1, RerankConnectionError("x"))]), clock)
    assert (out.mode, out.attempts, out.error) == ("fallback", 2, "connection")


@pytest.mark.parametrize("status, code", [(401, "http_4xx"), (400, "http_4xx"), (404, "http_4xx")])
def test_4xx_other_than_429_is_not_retried(status, code):
    clock = FakeClock()
    out = _run(Scripted(clock, [(0.05, RerankHTTPError(status))]), clock)
    assert (out.mode, out.attempts, out.error) == ("fallback", 1, code) and clock.sleeps == []


def test_invalid_response_is_not_retried_and_unknown_errors_are_wrapped():
    clock = FakeClock()
    out = _run(Scripted(clock, [(0.05, RerankInvalidResponse("dup index"))]), clock)
    assert (out.attempts, out.error) == (1, "invalid_response")

    class Leaky(Scripted):
        async def rerank(self, *a):
            raise ValueError("body: secret-key-vk-123")

    with pytest.raises(RerankInvalidResponse) as exc:
        asyncio.run(client._attempt(Leaky(clock, []), "q", "", DOCS, 2, 1.0))
    assert "secret-key-vk-123" not in str(exc.value) and "ValueError" in str(exc.value)


def test_error_code_mapping():
    assert [client.error_code(e) for e in (
        RerankTimeout(), RerankConnectionError(), RerankHTTPError(429), RerankHTTPError(502),
        RerankHTTPError(403), RerankInvalidResponse(),
    )] == ["timeout", "connection", "http_429", "http_5xx", "http_4xx", "invalid_response"]


class Hangs:
    name, model, supports_instruction = "hang", "m1", False

    def __init__(self, first_error=None):
        self.first_error, self.calls = first_error, 0

    async def rerank(self, *a):
        self.calls += 1
        if self.calls == 1 and self.first_error is not None:
            await asyncio.sleep(0.02)
            raise self.first_error
        await asyncio.sleep(10)


def _timed(reranker, timeout_s):
    async def go():
        start = time.monotonic()
        out = await client.rerank_with_resilience(
            reranker, "q", "", DOCS, 2, timeout_s=timeout_s,
            breaker=client.CircuitBreaker("hang", "m1"), jitter=lambda lo, hi: 0.1,
        )
        return out, time.monotonic() - start
    return asyncio.run(go())


def test_first_attempt_hitting_the_deadline_is_one_attempt_no_retry():
    reranker = Hangs()
    out, took = _timed(reranker, 0.3)
    assert (out.mode, out.attempts, out.error, reranker.calls) == ("fallback", 1, "timeout", 1)
    assert took < 0.3 + 0.1


def test_no_path_exceeds_the_deadline():
    # 503 after 20 ms, 100 ms jitter, then a retry that hangs: cut at the same deadline.
    reranker = Hangs(first_error=RerankHTTPError(503))
    out, took = _timed(reranker, 0.4)
    assert (out.mode, out.attempts, out.error, reranker.calls) == ("fallback", 2, "timeout", 2)
    assert took < 0.4 + 0.1


def test_one_breaker_failure_per_logical_call():
    clock = FakeClock()
    breaker = client.CircuitBreaker("fake", "m1", clock)
    _run(Scripted(clock, [(0.1, RerankHTTPError(503)), (0.1, RerankHTTPError(503))]), clock, breaker=breaker)
    assert len(breaker._failures) == 1


# ── circuit breaker (plan S5-2; reqs 21-23) ────────────────────────────────────

def _fail(breaker, clock, times):
    for t in times:
        clock.t = 1000.0 + t
        breaker.record_failure()


def test_five_failures_in_59_s_open_the_breaker():
    clock = FakeClock()
    breaker = client.CircuitBreaker("voyage", "rerank-3", clock)
    with capture_logs() as logs:
        _fail(breaker, clock, [0, 15, 30, 45, 59])
    assert breaker.state == "open" and not breaker.allow()
    assert logs == [{"event": "rerank_circuit_opened", "log_level": "warning", "provider": "voyage", "model": "rerank-3"}]


def test_five_failures_over_61_s_do_not():
    clock = FakeClock()
    breaker = client.CircuitBreaker("voyage", "rerank-3", clock)
    _fail(breaker, clock, [0, 15, 30, 45, 61])
    assert breaker.state == "closed" and breaker.allow()


def test_successes_while_closed_do_not_reset_the_window():
    clock = FakeClock()
    breaker = client.CircuitBreaker("voyage", "rerank-3", clock)
    _fail(breaker, clock, [0, 10])
    breaker.record_success()
    _fail(breaker, clock, [20, 30, 40])
    assert breaker.state == "open"


def test_open_breaker_makes_no_provider_call():
    clock = FakeClock()
    breaker = client.CircuitBreaker("fake", "m1", clock)
    _fail(breaker, clock, [0, 1, 2, 3, 4])
    reranker = Scripted(clock, [])
    out = _run(reranker, clock, breaker=breaker)
    assert (out.mode, out.attempts, out.results, reranker.calls) == ("circuit_open", 0, None, 0)


def _opened(clock):
    breaker = client.CircuitBreaker("fake", "m1", clock)
    _fail(breaker, clock, [0, 1, 2, 3, 4])
    return breaker


def test_one_trial_after_60_s_and_success_closes():
    clock = FakeClock()
    breaker = _opened(clock)
    clock.t = 1000.0 + 4 + 59.9
    assert not breaker.allow()
    clock.t = 1000.0 + 4 + 60
    with capture_logs() as logs:
        assert breaker.allow() and not breaker.allow()  # exactly one trial in flight
        breaker.record_success()
    assert breaker.state == "closed" and breaker.allow() and not breaker._failures
    assert [e["event"] for e in logs] == ["rerank_circuit_half_open", "rerank_circuit_closed"]
    assert [e["log_level"] for e in logs] == ["info", "info"]


def test_trial_failure_reopens_for_60_s():
    clock = FakeClock()
    breaker = _opened(clock)
    clock.t = 1000.0 + 64
    assert breaker.allow()
    with capture_logs() as logs:
        breaker.record_failure()
    assert breaker.state == "open" and [e["event"] for e in logs] == ["rerank_circuit_opened"]
    clock.t = 1000.0 + 64 + 59
    assert not breaker.allow()
    clock.t = 1000.0 + 64 + 60
    assert breaker.allow()


def test_trial_through_the_wrapper():
    clock = FakeClock()
    breaker = _opened(clock)
    clock.t = 1000.0 + 70
    out = _run(Scripted(clock, [(0.1, None)]), clock, breaker=breaker)
    assert out.mode == "applied" and breaker.state == "closed"


def test_breakers_are_per_provider_and_model():
    client.reset_breakers()
    a = client.get_breaker("voyage", "rerank-3")
    assert client.get_breaker("voyage", "rerank-3") is a
    assert client.get_breaker("voyage", "rerank-3-lite") is not a
    assert client.get_breaker("cohere", "rerank-3") is not a
    client.reset_breakers()


# ── Voyage and Cohere providers (plan S5-3a; reqs 14-16, 98, 102) ───────────────

import json  # noqa: E402

import httpx  # noqa: E402

from app.services.rerankers._hosted import parse_ranked  # noqa: E402
from app.services.rerankers.cohere import COHERE_RERANK_URL, CohereReranker  # noqa: E402
from app.services.rerankers.voyage import VOYAGE_RERANK_URL, VoyageReranker  # noqa: E402

KEY = "vk-secret-key-123"
IDS = [uuid.UUID(int=i) for i in (5, 3, 9)]
CANDS = [RerankDoc(cid, f"passage {n}") for n, cid in enumerate(IDS)]


def _recording(status=200, payload=None, raises=None):
    seen = []

    def handler(request):
        seen.append(request)
        if raises:
            raise raises
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler), seen


def _call(provider_cls, model, transport, docs=CANDS, top_n=3, instruction=RERANK_INSTRUCTION):
    return asyncio.run(provider_cls(model=model, api_key=KEY, transport=transport).rerank("revenue?", instruction, docs, top_n))


@pytest.mark.parametrize("cls, model, key", [(VoyageReranker, "rerank-3", "data"), (CohereReranker, "rerank-v5.0-fast", "results")])
def test_recorded_shape_success_is_sorted_with_chunk_id_ties(cls, model, key):
    items = [{"index": 2, "relevance_score": 0.4}, {"index": 0, "relevance_score": 0.7}, {"index": 1, "relevance_score": 0.7}]
    transport, seen = _recording(payload={key: items})
    out = _call(cls, model, transport)
    # 0.7 tie: chunk ids 3 (index 1) before 5 (index 0); then 9.
    assert [(r.chunk_id.int, r.score) for r in out] == [(3, 0.7), (5, 0.7), (9, 0.4)]
    request = seen[0]
    assert str(request.url) == (VOYAGE_RERANK_URL if cls is VoyageReranker else COHERE_RERANK_URL)
    assert request.url.scheme == "https" and request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["documents"] == ["passage 0", "passage 1", "passage 2"] and body["model"] == model
    assert body["top_k" if cls is VoyageReranker else "top_n"] == 3


@pytest.mark.parametrize("items", [
    [{"index": 3, "relevance_score": 0.5}],
    [{"index": -1, "relevance_score": 0.5}],
    [{"index": 0, "relevance_score": 0.5}, {"index": 0, "relevance_score": 0.4}],
    [{"index": "0", "relevance_score": 0.5}],
    [{"index": True, "relevance_score": 0.5}],
    [{"index": 0, "relevance_score": "high"}],
    [{"index": 0, "relevance_score": float("nan")}],
    [{"index": 0, "relevance_score": 0.5}, {"index": 1, "relevance_score": 0.4}, {"index": 2, "relevance_score": 0.3}],
    [{"index": 0, "relevance_score": 0.5}],  # fewer than top_n (A35)
    None,
])
def test_invalid_responses_raise(items):
    with pytest.raises(RerankInvalidResponse) as exc:
        parse_ranked(items, CANDS, top_n=2)
    assert "relevance_score" not in str(exc.value)


def test_instruction_prepended_only_when_the_model_supports_it():
    one = [{"index": 0, "relevance_score": 0.5}]
    transport, seen = _recording(payload={"data": one})
    _call(VoyageReranker, "rerank-2.5", transport, top_n=1)
    _call(VoyageReranker, "rerank-3", transport, top_n=1)
    transport_c, seen_c = _recording(payload={"results": one})
    _call(CohereReranker, "rerank-v5.0-fast", transport_c, top_n=1)
    queries = [json.loads(r.content)["query"] for r in seen + seen_c]
    assert queries[0] == f"{RERANK_INSTRUCTION}\n\nrevenue?"
    assert queries[1:] == ["revenue?", "revenue?"]
    assert VoyageReranker("rerank-2.5-lite", KEY).supports_instruction
    assert not VoyageReranker("rerank-3-lite", KEY).supports_instruction
    assert not CohereReranker("rerank-v5.0-pro", KEY).supports_instruction


@pytest.mark.parametrize("status, payload, raises, expected", [
    (401, {"message": f"invalid api key {KEY}"}, None, RerankHTTPError),
    (503, {"message": "busy"}, None, RerankHTTPError),
    (200, None, httpx.ConnectError("refused"), RerankConnectionError),
    (200, None, httpx.ReadTimeout("slow"), RerankTimeout),
])
def test_transport_failures_map_to_rerank_errors_without_key_or_body(status, payload, raises, expected):
    transport, _ = _recording(status, payload, raises)
    with pytest.raises(expected) as exc:
        _call(VoyageReranker, "rerank-3", transport)
    assert KEY not in str(exc.value) and "busy" not in str(exc.value) and "invalid api key" not in str(exc.value)
    if expected is RerankHTTPError:
        assert exc.value.status == status


def test_non_json_body_is_invalid():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"<html>oops</html>"))
    with pytest.raises(RerankInvalidResponse):
        _call(CohereReranker, "rerank-v5.0-fast", transport)


def test_docs_sent_and_repr_hide_the_key():
    reranker = VoyageReranker("rerank-3", KEY)
    assert reranker.docs_sent(50) == 50 and reranker.docs_sent(5000) == 1000
    assert KEY not in repr(reranker)


def test_registry_builds_hosted_providers_with_the_injected_transport():
    transport, seen = _recording(payload={"results": [{"index": 0, "relevance_score": 0.9}]})
    s = Settings(_env_file=None, RERANK_PROVIDER="cohere", RERANK_MODEL="rerank-v5.0-fast", COHERE_API_KEY=KEY)
    reranker = get_reranker(s, transport=transport)
    assert isinstance(reranker, CohereReranker) and reranker.model == "rerank-v5.0-fast"
    out = asyncio.run(reranker.rerank("q", "", CANDS, 1))
    assert len(seen) == 1 and [r.chunk_id for r in out] == [IDS[0]]


# ── local cross-encoder (plan S5-3b; req 17) ───────────────────────────────────

from app.services.rerankers import local  # noqa: E402


@pytest.mark.parametrize("logit", [-50.0, -3.0, 0.0, 2.5, 50.0, 800.0, -800.0])
def test_sigmoid_maps_logits_into_the_unit_interval(logit):
    assert 0.0 <= local.sigmoid(logit) <= 1.0
    if abs(logit) < 30:
        assert 0.0 < local.sigmoid(logit) < 1.0
    assert local.sigmoid(0.0) == 0.5


def test_local_reranker_sorts_sigmoid_scores_without_loading_a_model():
    pytest.importorskip("sentence_transformers")
    reranker = local.LocalReranker("")
    assert (reranker.name, reranker.model, reranker.supports_instruction) == (
        "local", "cross-encoder/ms-marco-MiniLM-L-6-v2", False)
    seen = []

    class StubEncoder:
        def predict(self, pairs):
            seen.extend(pairs)
            return [-1.0, 3.0, 3.0]

    reranker._encoder = StubEncoder()  # no download: the test never loads a real model
    out = asyncio.run(reranker.rerank("q", RERANK_INSTRUCTION, CANDS, 2))
    assert seen == [("q", "passage 0"), ("q", "passage 1"), ("q", "passage 2")]  # instruction not sent
    assert [r.chunk_id.int for r in out] == [3, 9] and out[0].score == pytest.approx(local.sigmoid(3.0))
    assert asyncio.run(reranker.rerank("q", "", [], 2)) == []


def test_registry_resolves_local(monkeypatch):
    pytest.importorskip("sentence_transformers")
    reranker = get_reranker(Settings(_env_file=None, RERANK_PROVIDER="local"))
    assert isinstance(reranker, local.LocalReranker) and reranker._encoder is None  # lazy
