"""Title generation request kwargs (model-migration spec R4, R7.1). No network."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from app.config import settings
from app.services.title_generator import generate_title


def _mock_client(content: str = "AAPL FY2024 Gross Margin Breakdown") -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=resp)
    return client


async def test_title_sends_exact_kwargs():
    client = _mock_client()
    with patch("app.services.title_generator.AsyncOpenAI", return_value=client):
        title = await generate_title("What was Apple's FY2024 gross margin?")
    assert title == "AAPL FY2024 Gross Margin Breakdown"
    kwargs = client.chat.completions.create.await_args.kwargs
    assert set(kwargs) == {"model", "reasoning_effort", "max_completion_tokens", "messages"}
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["reasoning_effort"] == "none"
    assert kwargs["max_completion_tokens"] == 30
    assert not {"temperature", "max_tokens", "n", "seed", "stop"} & set(kwargs)


async def test_title_uses_settings_swap(monkeypatch):
    monkeypatch.setattr(settings, "TITLE_MODEL", "gpt-5.4-mini")
    monkeypatch.setattr(settings, "TITLE_TEMPERATURE", 0.3)
    client = _mock_client()
    with patch("app.services.title_generator.AsyncOpenAI", return_value=client):
        await generate_title("hi")
    kwargs = client.chat.completions.create.await_args.kwargs
    assert (kwargs["model"], kwargs["temperature"]) == ("gpt-5.4-mini", 0.3)


async def test_title_failure_returns_empty_string():
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("boom"))
    with patch("app.services.title_generator.AsyncOpenAI", return_value=client):
        assert await generate_title("hi") == ""
