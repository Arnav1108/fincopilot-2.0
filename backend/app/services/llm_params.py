"""Per-step chat-completion kwargs (docs/specs/model-migration.md R3).

Every chat-completion call spreads ``**chat_params(step)`` and adds only its own
call-specific kwargs (messages, response_format, stream). Settings are read on
every call, so env vars and test monkeypatches take effect without a reload.
"""
from __future__ import annotations

from typing import Any

from app.config import STEP_OUTPUT_TOKEN_CAPS, STEPS, settings


def chat_params(step: str) -> dict[str, Any]:
    """Return the model kwargs for *step*.

    Always ``model``. ``reasoning_effort`` unless the effort setting is "".
    ``temperature`` only when the setting is not None. ``max_completion_tokens``
    only for steps in ``STEP_OUTPUT_TOKEN_CAPS``. Raises KeyError for an unknown step.
    """
    if step not in STEPS:
        raise KeyError(f"unknown chat step {step!r}; expected one of {STEPS}")
    prefix = step.upper()
    params: dict[str, Any] = {"model": getattr(settings, f"{prefix}_MODEL")}
    effort = getattr(settings, f"{prefix}_REASONING_EFFORT")
    if effort != "":
        params["reasoning_effort"] = effort
    temperature = getattr(settings, f"{prefix}_TEMPERATURE")
    if temperature is not None:
        params["temperature"] = temperature
    if step in STEP_OUTPUT_TOKEN_CAPS:
        params["max_completion_tokens"] = STEP_OUTPUT_TOKEN_CAPS[step]
    return params
