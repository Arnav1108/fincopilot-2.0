from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from app.agent.router import router_node


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_router_state(**overrides):
    base = {
        "query": "What is Apple revenue?",
        "conversation_summary": "",
        "recent_messages": [],
        "has_uploaded_documents": False,
    }
    return {**base, **overrides}


def _mock_openai_client(content: str, module: str):
    """Return (patcher, mock_client). mock_client.chat.completions.create returns content."""
    mock_response = MagicMock()
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message.content = content

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

    patcher = patch(module, new=mock_client)
    return patcher, mock_client


# ---------------------------------------------------------------------------
# ROUTER (5 tests)
# ---------------------------------------------------------------------------

async def test_router_simple():
    patcher, _ = _mock_openai_client("simple", "app.agent.router.openai_client")
    with patcher:
        result = await router_node(_make_router_state())
    assert result["classification"] == "simple"


async def test_router_complex():
    patcher, _ = _mock_openai_client("complex", "app.agent.router.openai_client")
    with patcher:
        result = await router_node(_make_router_state())
    assert result["classification"] == "complex"


async def test_router_ingest():
    patcher, _ = _mock_openai_client("ingest", "app.agent.router.openai_client")
    with patcher:
        result = await router_node(_make_router_state())
    assert result["classification"] == "ingest"


async def test_router_unknown_falls_back_to_complex():
    patcher, _ = _mock_openai_client("gibberish", "app.agent.router.openai_client")
    with patcher:
        result = await router_node(_make_router_state())
    assert result["classification"] == "complex"
    assert "error" not in result


async def test_router_openai_error():
    with patch("app.agent.router.openai_client") as mock_client:
        mock_client.chat.completions.create = AsyncMock(side_effect=Exception("api error"))
        result = await router_node(_make_router_state())
    assert "error" in result


# ---------------------------------------------------------------------------
# Exact request kwargs (model-migration spec R4, R7.1)
# ---------------------------------------------------------------------------

FORBIDDEN_KWARGS = {"temperature", "top_p", "max_tokens", "n", "seed", "stop", "tools"}


async def test_router_sends_exact_kwargs():
    patcher, mock_client = _mock_openai_client("simple", "app.agent.router.openai_client")
    with patcher:
        await router_node(_make_router_state())
    kwargs = mock_client.chat.completions.create.await_args.kwargs
    assert set(kwargs) == {"model", "reasoning_effort", "max_completion_tokens", "messages"}
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["reasoning_effort"] == "none"
    assert kwargs["max_completion_tokens"] == 10
    assert not FORBIDDEN_KWARGS & set(kwargs)


async def test_router_sends_temperature_when_set(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ROUTER_TEMPERATURE", 0.0)
    monkeypatch.setattr(settings, "ROUTER_MODEL", "gpt-5.4-mini")
    patcher, mock_client = _mock_openai_client("simple", "app.agent.router.openai_client")
    with patcher:
        await router_node(_make_router_state())
    kwargs = mock_client.chat.completions.create.await_args.kwargs
    assert kwargs["temperature"] == 0.0
    assert kwargs["model"] == "gpt-5.4-mini"
