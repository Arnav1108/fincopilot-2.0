"""Retrieval v2 settings and constants (spec reqs 26, 28, 28a; plan S3-2, X1, X6)."""
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services import retrieval


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_defaults_are_the_phase0_rung():
    # X1: the defaults reproduce Phase 0 (req 5, 28a).
    s = _settings()
    assert (s.FUSION, s.FTS_MODE) == ("linear", "and")
    assert (s.RERANK_CANDIDATES, s.RERANK_MAX, s.RERANK_MIN) == (50, 10, 3)
    # X1 extended (S5-1): the control reranker, no model, no floor, 1.5 s, no keys.
    assert (s.RERANK_PROVIDER, s.RERANK_MODEL, s.RERANK_FLOOR, s.RERANK_TIMEOUT_S) == ("passthrough", "", None, 1.5)
    # Key defaults are empty (the test env sets dummy keys, req 91e, so read the field defaults).
    assert all(Settings.model_fields[k].default == "" for k in ("VOYAGE_API_KEY", "COHERE_API_KEY"))
    assert s.HYBRID_SEARCH_ALPHA == 0.7


def test_fts_mode_or_accepted_since_s4():
    # X6: the S4 term builder exists, so FTS_MODE=or is a valid rung.
    assert _settings(FTS_MODE="or").FTS_MODE == "or"


def test_fusion_values():
    assert _settings(FUSION="rrf").FUSION == "rrf"
    with pytest.raises(ValidationError):
        _settings(FUSION="hybrid")
    with pytest.raises(ValidationError):
        _settings(FTS_MODE="phrase")


def test_env_vars_set_the_flags(monkeypatch):
    monkeypatch.setenv("FUSION", "rrf")
    monkeypatch.setenv("RERANK_MAX", "8")
    s = _settings()
    assert s.FUSION == "rrf" and s.RERANK_MAX == 8


def test_retrieval_constants():
    # Req 28: constants live in retrieval.py, not in settings.
    assert (retrieval.DENSE_K, retrieval.FTS_K, retrieval.RRF_K) == (100, 100, 60)
    assert retrieval.HNSW_EF_SEARCH == 100
    assert retrieval.LINEAR_POOL_MULTIPLIER == 3
