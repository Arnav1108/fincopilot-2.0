"""Reranker package (plan S5; spec reqs 9-24, 91c). No network: providers use injected transports."""
import asyncio
import hashlib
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
