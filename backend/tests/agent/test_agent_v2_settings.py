"""Agent v2 settings (spec R2, R4, R6, R6a, R6b; plan P3-1, decisions Q2-Q5, Q10, Q13, Q14; T5, T6)."""
from __future__ import annotations

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from app.config import STEPS, Settings

DEFAULTS = {
    "QUERY_REWRITE": "off",
    "QUERY_ENTITY_SPLIT": "off",
    "QUERY_REWRITE_MAX_VARIANTS": 2,
    "QUERY_VARIANT_DEPTH": 10,
    "QUERY_UNDERSTAND_TIMEOUT_S": 3.0,
    "QUERY_MAX_CONCURRENCY": 3,
    "RETRIEVAL_CALLS_MAX": 8,
    "RETRIEVAL_MERGE": "concat",
    "AGENT_TOP_K": 5,
    "AGENT_PROMPTS": "v1",
    "SYNTH_PROMPT": "v1",
    "SYNTH_CHUNK_CAP": 10,
    "SYNTH_RETRIEVAL_JSON": "include",
    "SYNTH_TOOL_JSON_MAX_CHARS": 4000,
    "SOURCES_MATCH_SYNTH": False,
    "GROUNDING_CHECKS": "off",
    "REWRITER_MODEL": "gpt-6-luna",
    "REWRITER_REASONING_EFFORT": "none",
    "REWRITER_TEMPERATURE": None,
}


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_defaults_load():
    s = _settings()
    assert {name: getattr(s, name) for name in DEFAULTS} == DEFAULTS


def test_not_built_settings_are_absent():
    # Q5 (no HyDE) and Q3 (no drop mode).
    assert "QUERY_HYDE" not in Settings.model_fields
    assert "GROUNDING_ON_FAIL" not in Settings.model_fields


def test_defaults_match_the_tool_and_retrieval_defaults():
    from app.schemas.tools.document_retrieval import DocumentRetrievalInput
    from app.tools.document_retrieval import TOOL_MAX_TOP_K

    s = _settings()
    assert s.AGENT_TOP_K == DocumentRetrievalInput.model_fields["top_k"].default  # R6a
    assert s.SYNTH_CHUNK_CAP == s.RERANK_MAX == TOOL_MAX_TOP_K  # R6b, Q13


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("QUERY_REWRITE_MAX_VARIANTS", 0), ("QUERY_REWRITE_MAX_VARIANTS", 4),
        ("QUERY_VARIANT_DEPTH", 0), ("QUERY_VARIANT_DEPTH", 11),
        ("AGENT_TOP_K", 0), ("AGENT_TOP_K", 11),
        ("SYNTH_CHUNK_CAP", 0), ("SYNTH_CHUNK_CAP", 21),
        ("QUERY_MAX_CONCURRENCY", 0), ("RETRIEVAL_CALLS_MAX", 0), ("SYNTH_TOOL_JSON_MAX_CHARS", 0),
        ("QUERY_UNDERSTAND_TIMEOUT_S", 0.0),
    ],
)
def test_out_of_range_is_refused(name, value):
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: value})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("QUERY_REWRITE", "hyde"), ("QUERY_ENTITY_SPLIT", "yes"), ("RETRIEVAL_MERGE", "rrf"),
        ("AGENT_PROMPTS", "v3"), ("SYNTH_PROMPT", "v3"), ("SYNTH_RETRIEVAL_JSON", "drop"),
        ("GROUNDING_CHECKS", "on"), ("REWRITER_REASONING_EFFORT", "minmal"),
    ],
)
def test_bad_literal_is_refused(name, value):
    with pytest.raises(ValidationError):
        _settings(**{name: value})


@pytest.mark.parametrize(
    ("name", "value"),
    [("QUERY_REWRITE_MAX_VARIANTS", 1), ("QUERY_REWRITE_MAX_VARIANTS", 3), ("AGENT_TOP_K", 10),
     ("SYNTH_CHUNK_CAP", 1), ("SYNTH_CHUNK_CAP", 20), ("QUERY_VARIANT_DEPTH", 1)],
)
def test_range_edges_load(name, value):
    assert getattr(_settings(**{name: value}), name) == value


def test_split_without_quota_warns_and_loads():
    with capture_logs() as logs:
        s = _settings(QUERY_ENTITY_SPLIT="on", RETRIEVAL_MERGE="concat")
    assert s.QUERY_ENTITY_SPLIT == "on"
    assert [e["log_level"] for e in logs if e["event"] == "agent_v2_split_without_quota"] == ["warning"]
    with capture_logs() as logs:
        _settings(QUERY_ENTITY_SPLIT="on", RETRIEVAL_MERGE="quota")
    assert not [e for e in logs if e["event"] == "agent_v2_split_without_quota"]


def test_env_vars_reach_settings(monkeypatch):
    monkeypatch.setenv("QUERY_REWRITE", "multi")
    monkeypatch.setenv("SOURCES_MATCH_SYNTH", "true")
    monkeypatch.setenv("REWRITER_MODEL", "gpt-5.4-mini")
    s = _settings()
    assert (s.QUERY_REWRITE, s.SOURCES_MATCH_SYNTH, s.REWRITER_MODEL) == ("multi", True, "gpt-5.4-mini")


def test_recorded_settings_step_tuple_equals_steps():
    # T6: RECORDED_SETTINGS lists every step's effort and temperature in STEPS order.
    from evals import common

    efforts = [k.removesuffix("_REASONING_EFFORT") for k in common.RECORDED_SETTINGS if k.endswith("_REASONING_EFFORT")]
    temps = [k.removesuffix("_TEMPERATURE") for k in common.RECORDED_SETTINGS if k.endswith("_TEMPERATURE")]
    assert efforts == temps == [s.upper() for s in STEPS]
    assert {"REWRITER_MODEL", "REWRITER_REASONING_EFFORT", "REWRITER_TEMPERATURE"} <= set(common.RECORDED_SETTINGS)
