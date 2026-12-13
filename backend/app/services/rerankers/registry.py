"""Provider lookup and config validation (spec reqs 18, 24, 91c)."""
from __future__ import annotations

import importlib
import importlib.util
from typing import Any

import httpx

from app.services.rerankers.base import RerankConfigError, Reranker
from app.services.rerankers.local import LOCAL_DEFAULT_MODEL  # sentence_transformers loads lazily

PROVIDERS = ("passthrough", "voyage", "cohere", "local")
LOCAL_EXTRA_MESSAGE = 'RERANK_PROVIDER=local needs the optional extra: pip install ".[rerank-local]"'

# provider -> (module, class). Imported lazily so the local extra loads only when chosen.
_CLASSES = {
    "passthrough": ("app.services.rerankers.passthrough", "PassthroughReranker"),
    "voyage": ("app.services.rerankers.voyage", "VoyageReranker"),
    "cohere": ("app.services.rerankers.cohere", "CohereReranker"),
    "local": ("app.services.rerankers.local", "LocalReranker"),
}
_cache: dict[tuple[str, str], Reranker] = {}


def validate_rerank_config(settings: Any) -> None:
    """Raise ``RerankConfigError`` with an actionable message (req 24)."""
    provider = settings.RERANK_PROVIDER
    if provider not in PROVIDERS:
        raise RerankConfigError(f"RERANK_PROVIDER={provider!r} is not one of {'|'.join(PROVIDERS)}")
    if provider == "voyage" and not settings.VOYAGE_API_KEY:
        raise RerankConfigError("RERANK_PROVIDER=voyage needs VOYAGE_API_KEY")
    if provider == "cohere" and not settings.COHERE_API_KEY:
        raise RerankConfigError("RERANK_PROVIDER=cohere needs COHERE_API_KEY")
    if provider in ("voyage", "cohere") and not settings.RERANK_MODEL:
        raise RerankConfigError(f"RERANK_PROVIDER={provider} needs RERANK_MODEL (no default model)")
    if provider == "local":
        if importlib.util.find_spec("sentence_transformers") is None:
            raise RerankConfigError(LOCAL_EXTRA_MESSAGE)
        if settings.APP_ENV == "production":
            raise RerankConfigError("RERANK_PROVIDER=local is test-only and not allowed when APP_ENV=production")
    lo, hi, cand = settings.RERANK_MIN, settings.RERANK_MAX, settings.RERANK_CANDIDATES
    if not 1 <= lo <= hi <= cand <= 100:
        raise RerankConfigError(
            f"need 1 <= RERANK_MIN ({lo}) <= RERANK_MAX ({hi}) <= RERANK_CANDIDATES ({cand}) <= 100"
        )
    floor = settings.RERANK_FLOOR
    if floor is not None and not 0.0 <= floor <= 1.0:
        raise RerankConfigError(f"RERANK_FLOOR={floor} must be empty (no floor) or within [0, 1]")
    if not settings.RERANK_TIMEOUT_S > 0:
        raise RerankConfigError(f"RERANK_TIMEOUT_S={settings.RERANK_TIMEOUT_S} must be > 0")


def effective_model(settings: Any) -> str:
    """The model name in use: ``local`` defaults to the MiniLM cross-encoder."""
    if settings.RERANK_PROVIDER == "local":
        return settings.RERANK_MODEL or LOCAL_DEFAULT_MODEL
    return settings.RERANK_MODEL


def _build(settings: Any, transport: httpx.AsyncBaseTransport | None) -> Reranker:
    module, cls = _CLASSES[settings.RERANK_PROVIDER]
    factory = getattr(importlib.import_module(module), cls)
    if settings.RERANK_PROVIDER in ("voyage", "cohere"):
        key = settings.VOYAGE_API_KEY if settings.RERANK_PROVIDER == "voyage" else settings.COHERE_API_KEY
        return factory(model=settings.RERANK_MODEL, api_key=key, transport=transport)
    return factory(model=effective_model(settings))


def get_reranker(settings: Any, transport: httpx.AsyncBaseTransport | None = None) -> Reranker:
    """One cached instance per process for the configured provider and model (req 18).
    With an injected ``transport`` (tests and offline mode, req 91c) a fresh, uncached
    instance is returned so a fake never leaks into the process-wide cache."""
    if transport is not None:
        return _build(settings, transport)
    key = (settings.RERANK_PROVIDER, effective_model(settings))
    if key not in _cache:
        _cache[key] = _build(settings, None)
    return _cache[key]


def clear_reranker_cache() -> None:
    _cache.clear()
