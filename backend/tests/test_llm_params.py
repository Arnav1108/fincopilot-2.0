"""Per-step model settings, chat_params() and the D3 cap validation (spec R1, R3, D2-D4)."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import STEP_OUTPUT_TOKEN_CAPS, STEPS, Settings, settings
from app.services.llm_params import chat_params

CAPPED = {"router": 10, "tool_selector": 300, "title": 30, "memory_extraction": 300, "rewriter": 400}
DEFAULT_EFFORT = {step: ("low" if step == "judge" else "none") for step in STEPS}


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_steps_and_caps():
    assert STEPS == (
        "router", "planner", "tool_selector", "synthesizer", "judge", "summary", "memory_extraction", "title", "rewriter",
    )
    assert STEP_OUTPUT_TOKEN_CAPS == CAPPED


def test_rewriter_chat_params(monkeypatch):
    # Agent v2 R4 / T5: the rewriter step, gpt-6-luna, effort none, cap 400; no temperature unless set.
    for name in ("MODEL", "REASONING_EFFORT", "TEMPERATURE"):
        monkeypatch.setattr(settings, f"REWRITER_{name}", getattr(_settings(), f"REWRITER_{name}"))
    assert chat_params("rewriter") == {"model": "gpt-6-luna", "reasoning_effort": "none", "max_completion_tokens": 400}
    monkeypatch.setattr(settings, "REWRITER_TEMPERATURE", 0.0)
    assert chat_params("rewriter")["temperature"] == 0.0


@pytest.mark.parametrize("step", STEPS)
def test_defaults(step):
    s = _settings()
    prefix = step.upper()
    assert getattr(s, f"{prefix}_MODEL") == "gpt-6-luna"
    assert getattr(s, f"{prefix}_REASONING_EFFORT") == DEFAULT_EFFORT[step]
    assert getattr(s, f"{prefix}_TEMPERATURE") is None


def test_evaluator_model_removed():
    assert not hasattr(_settings(), "EVALUATOR_MODEL")


@pytest.mark.parametrize("step", STEPS)
def test_chat_params_defaults(step, monkeypatch):
    for name in ("MODEL", "REASONING_EFFORT", "TEMPERATURE"):
        monkeypatch.setattr(settings, f"{step.upper()}_{name}", getattr(_settings(), f"{step.upper()}_{name}"))
    expected = {"model": "gpt-6-luna", "reasoning_effort": DEFAULT_EFFORT[step]}
    if step in CAPPED:
        expected["max_completion_tokens"] = CAPPED[step]
    assert chat_params(step) == expected


@pytest.mark.parametrize("step", STEPS)
def test_env_swap(step, monkeypatch):
    prefix = step.upper()
    effort = "none" if step in ("router", "title") else "low"
    monkeypatch.setattr(settings, f"{prefix}_MODEL", "gpt-5.4-mini")
    monkeypatch.setattr(settings, f"{prefix}_REASONING_EFFORT", effort)
    monkeypatch.setattr(settings, f"{prefix}_TEMPERATURE", 0.3)
    params = chat_params(step)
    assert params["model"] == "gpt-5.4-mini"
    assert params["reasoning_effort"] == effort
    assert params["temperature"] == 0.3


@pytest.mark.parametrize("step", STEPS)
def test_empty_effort_omits_key(step, monkeypatch):
    monkeypatch.setattr(settings, f"{step.upper()}_REASONING_EFFORT", "")
    assert "reasoning_effort" not in chat_params(step)


def test_zero_temperature_is_sent(monkeypatch):
    monkeypatch.setattr(settings, "ROUTER_TEMPERATURE", 0.0)
    params = chat_params("router")
    assert "temperature" in params and params["temperature"] == 0.0


def test_unset_temperature_is_not_sent(monkeypatch):
    monkeypatch.setattr(settings, "PLANNER_TEMPERATURE", None)
    assert "temperature" not in chat_params("planner")


def test_unknown_step():
    with pytest.raises(KeyError):
        chat_params("evaluator")


def test_env_vars_reach_settings(monkeypatch):
    monkeypatch.setenv("SYNTHESIZER_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("SYNTHESIZER_REASONING_EFFORT", "low")
    monkeypatch.setenv("SYNTHESIZER_TEMPERATURE", "0.2")
    s = _settings()
    assert (s.SYNTHESIZER_MODEL, s.SYNTHESIZER_REASONING_EFFORT, s.SYNTHESIZER_TEMPERATURE) == ("gpt-5.4-mini", "low", 0.2)


# ── D3: startup validation of capped steps ─────────────────────────────────

@pytest.mark.parametrize(
    ("setting", "effort", "cap"),
    [
        ("ROUTER_REASONING_EFFORT", "low", 10),
        ("ROUTER_REASONING_EFFORT", "", 10),
        ("TITLE_REASONING_EFFORT", "minimal", 30),
        ("TITLE_REASONING_EFFORT", "", 30),
    ],
)
def test_capped_step_requires_none(setting, effort, cap):
    with pytest.raises(ValidationError) as exc:
        _settings(**{setting: effort})
    message = str(exc.value)
    assert setting in message and f"{effort!r}" in message
    assert f"max_completion_tokens is {cap}" in message and "< 256" in message
    assert f"Set {setting}=none" in message


def test_all_bad_capped_steps_reported_at_once():
    with pytest.raises(ValidationError) as exc:
        _settings(ROUTER_REASONING_EFFORT="high", TITLE_REASONING_EFFORT="low")
    assert "ROUTER_REASONING_EFFORT" in str(exc.value) and "TITLE_REASONING_EFFORT" in str(exc.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"TOOL_SELECTOR_REASONING_EFFORT": "high"},
        {"MEMORY_EXTRACTION_REASONING_EFFORT": "low"},
        {"SYNTHESIZER_REASONING_EFFORT": "medium"},
        {"PLANNER_REASONING_EFFORT": ""},
    ],
)
def test_uncapped_or_large_cap_steps_accept_any_effort(overrides):
    _settings(**overrides)


def test_bad_effort_literal_rejected():
    with pytest.raises(ValidationError):
        _settings(PLANNER_REASONING_EFFORT="minmal")
