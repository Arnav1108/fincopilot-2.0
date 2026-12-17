"""Ingestion v2 settings (spec reqs 4-7; decisions Q1, Q3, Q4, Q10, Q13; plan S2-1)."""
import pytest
from pydantic import ValidationError

from app.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_defaults_reproduce_today():
    s = _settings()
    assert s.CHUNKER == "v1"
    assert (s.CHUNK_TEXT_TARGET_TOKENS, s.CHUNK_MAX_TOKENS, s.TABLE_MAX_TOKENS) == (600, 800, 3000)
    assert (s.EMBEDDING_BATCH_MAX_TOKENS, s.EMBEDDING_INPUT_MAX_TOKENS) == (0, 8000)
    assert (s.RETAIN_UPLOADS, s.RETAIN_UPLOADS_MAX_BYTES) == (True, 50_000_000)
    assert s.RETAIN_UPLOADS_MAX_BYTES == s.MAX_UPLOAD_BYTES  # A3
    assert (s.RERANK_WITH_HEADER, s.FISCAL_FILTER) == (False, "off")
    assert (s.RERANK_DOC_MAX_TOKENS, s.SYNTH_CHUNK_LABEL) == (1500, "filename")


@pytest.mark.parametrize("overrides", [
    {"CHUNK_TEXT_TARGET_TOKENS": 801},                                   # target > max
    {"CHUNK_MAX_TOKENS": 99, "CHUNK_TEXT_TARGET_TOKENS": 50},            # max < 100
    {"TABLE_MAX_TOKENS": 799},                                           # table < chunk max
    {"EMBEDDING_INPUT_MAX_TOKENS": 2999},                                # input < table max
    {"EMBEDDING_BATCH_MAX_TOKENS": -1},
    {"RERANK_DOC_MAX_TOKENS": -1},
    {"RETAIN_UPLOADS_MAX_BYTES": -1},
    {"CHUNK_TEXT_TARGET_TOKENS": -1},
])
def test_invalid_combinations_fail_at_load(overrides):
    with pytest.raises(ValidationError, match="invalid ingestion settings"):
        _settings(**overrides)


@pytest.mark.parametrize("name, value", [
    ("CHUNKER", "v3"), ("FISCAL_FILTER", "loose"), ("SYNTH_CHUNK_LABEL", "title"),
])
def test_literal_values_are_checked(name, value):
    with pytest.raises(ValidationError):
        _settings(**{name: value})


def test_zero_and_off_values_are_accepted():
    s = _settings(RERANK_DOC_MAX_TOKENS=0, RETAIN_UPLOADS=False, EMBEDDING_BATCH_MAX_TOKENS=0)
    assert (s.RERANK_DOC_MAX_TOKENS, s.RETAIN_UPLOADS, s.EMBEDDING_BATCH_MAX_TOKENS) == (0, False, 0)
    s = _settings(CHUNKER="v2", FISCAL_FILTER="lenient", SYNTH_CHUNK_LABEL="header", RERANK_WITH_HEADER=True)
    assert (s.CHUNKER, s.FISCAL_FILTER, s.SYNTH_CHUNK_LABEL, s.RERANK_WITH_HEADER) == ("v2", "lenient", "header", True)
    assert _settings(FISCAL_FILTER="strict").FISCAL_FILTER == "strict"


def test_env_vars_set_the_flags(monkeypatch):
    monkeypatch.setenv("CHUNKER", "v2")
    monkeypatch.setenv("TABLE_MAX_TOKENS", "2000")
    monkeypatch.setenv("RETAIN_UPLOADS", "false")
    s = _settings()
    assert (s.CHUNKER, s.TABLE_MAX_TOKENS, s.RETAIN_UPLOADS) == ("v2", 2000, False)
