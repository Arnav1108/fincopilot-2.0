from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app.agent.tool_selector import tool_selector_node


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_state(**overrides):
    return {
        "classification": "simple",
        "query": "What is Apple's stock price?",
        "user_id": str(uuid.uuid4()),
        "conversation_id": str(uuid.uuid4()),
        "has_uploaded_documents": False,
        **overrides,
    }


def _mock_openai(content: str):
    """Return (patcher, mock_client) that makes AsyncOpenAI return `content`."""
    mock_response = MagicMock()
    mock_response.choices = [MagicMock()]
    mock_response.choices[0].message.content = content

    mock_client = MagicMock()
    mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

    patcher = patch("app.agent.tool_selector.openai_client", new=mock_client)
    return patcher, mock_client


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

async def test_selects_financial_data():
    payload = json.dumps({"tool_name": "financial_data", "input": {"ticker": "AAPL"}})
    patcher, _ = _mock_openai(payload)
    with patcher:
        result = await tool_selector_node(_make_state())

    assert len(result["plan"]) == 1
    assert result["plan"][0]["tool_name"] == "financial_data"
    assert result["plan"][0]["input"]["ticker"] == "AAPL"


async def test_selects_document_retrieval_when_has_documents():
    payload = json.dumps({"tool_name": "document_retrieval", "input": {"query": "risks"}})
    patcher, _ = _mock_openai(payload)
    with patcher:
        result = await tool_selector_node(_make_state(has_uploaded_documents=True))

    assert len(result["plan"]) == 1
    step = result["plan"][0]
    assert step["tool_name"] == "document_retrieval"
    # user_id and conversation_id must have been injected
    assert "user_id" in step["input"]
    assert "conversation_id" in step["input"]


async def test_null_tool_name_returns_empty_plan():
    payload = json.dumps({"tool_name": None, "input": {}})
    patcher, _ = _mock_openai(payload)
    with patcher:
        result = await tool_selector_node(_make_state())

    assert result["plan"] == []


async def test_invalid_tool_name_returns_empty_plan():
    """financial_calculator has been removed from the registry."""
    payload = json.dumps({"tool_name": "financial_calculator", "input": {}})
    patcher, _ = _mock_openai(payload)
    with patcher:
        result = await tool_selector_node(_make_state())

    assert result["plan"] == []
    assert "error" not in result


async def test_validation_error_returns_empty_plan():
    """financial_data ticker must match ^[A-Z0-9]{1,10}$; lowercase fails."""
    payload = json.dumps({"tool_name": "financial_data", "input": {"ticker": "aapl"}})
    patcher, _ = _mock_openai(payload)
    with patcher:
        result = await tool_selector_node(_make_state())

    assert result["plan"] == []
    assert "error" not in result


async def test_non_simple_classification_returns_empty_plan():
    """tool_selector must short-circuit without calling OpenAI for non-simple."""
    with patch("app.agent.tool_selector.openai_client") as mock_client:
        mock_client.chat.completions.create = AsyncMock()

        result = await tool_selector_node(_make_state(classification="complex"))

    assert result["plan"] == []
    mock_client.chat.completions.create.assert_not_called()


async def test_openai_exception_returns_error():
    with patch("app.agent.tool_selector.openai_client") as mock_client:
        mock_client.chat.completions.create = AsyncMock(side_effect=Exception("api error"))

        result = await tool_selector_node(_make_state())

    assert "error" in result
    assert "api error" in result["error"]


# ---------------------------------------------------------------------------
# Exact request kwargs (model-migration spec R4, R7.1)
# ---------------------------------------------------------------------------

FORBIDDEN_KWARGS = {"temperature", "top_p", "max_tokens", "n", "seed", "stop", "tools"}


async def test_tool_selector_sends_exact_kwargs():
    patcher, mock_client = _mock_openai(json.dumps({"tool_name": None, "input": {}}))
    with patcher:
        await tool_selector_node(_make_state())
    kwargs = mock_client.chat.completions.create.await_args.kwargs
    assert set(kwargs) == {"model", "reasoning_effort", "max_completion_tokens", "messages", "response_format"}
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["reasoning_effort"] == "none"
    assert kwargs["max_completion_tokens"] == 300
    assert kwargs["response_format"] == {"type": "json_object"}
    assert not FORBIDDEN_KWARGS & set(kwargs)


async def test_tool_selector_sends_temperature_when_set(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "TOOL_SELECTOR_TEMPERATURE", 0.0)
    patcher, mock_client = _mock_openai(json.dumps({"tool_name": None, "input": {}}))
    with patcher:
        await tool_selector_node(_make_state())
    assert mock_client.chat.completions.create.await_args.kwargs["temperature"] == 0.0


# ---------------------------------------------------------------------------
# Agent v2 prompts (spec R24, R25; T19)
# ---------------------------------------------------------------------------

async def test_t19_agent_prompts_selects_the_selector_constant(monkeypatch):
    from app.agent import tool_selector
    from app.config import settings

    for mode, expected in (("v1", tool_selector._SYSTEM_PROMPT), ("v2", tool_selector._SYSTEM_PROMPT_V2)):
        monkeypatch.setattr(settings, "AGENT_PROMPTS", mode)
        patcher, mock_client = _mock_openai(json.dumps({"tool_name": None, "input": {}}))
        with patcher:
            await tool_selector_node(_make_state())
        kwargs = mock_client.chat.completions.create.await_args.kwargs
        assert kwargs["messages"][0] == {"role": "system", "content": expected}
        assert set(kwargs) == {"model", "reasoning_effort", "max_completion_tokens", "messages", "response_format"}
        assert not FORBIDDEN_KWARGS & set(kwargs)


async def test_t19_v2_selector_comparison_is_one_validated_retrieval_step(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "AGENT_PROMPTS", "v2")
    reply = {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income"}}
    patcher, _ = _mock_openai(json.dumps(reply))
    state = _make_state(query="Which had higher operating income, Walmart or Amazon?", has_uploaded_documents=True)
    with patcher:
        result = await tool_selector_node(state)
    (step,) = result["plan"]
    assert step["tool_name"] == "document_retrieval"
    assert step["input"]["query"] == reply["input"]["query"] and step["input"]["ticker"] is None


async def test_t19_v2_selector_output_with_filters_validates(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "AGENT_PROMPTS", "v2")
    reply = {"tool_name": "document_retrieval",
             "input": {"query": "merchandise inventories balance sheet", "ticker": "wmt", "fiscal_year": 2025,
                       "doc_type": "10-K"}}
    patcher, _ = _mock_openai(json.dumps(reply))
    with patcher:
        result = await tool_selector_node(_make_state(has_uploaded_documents=True))
    (step,) = result["plan"]
    assert (step["input"]["ticker"], step["input"]["fiscal_year"], step["input"]["doc_type"]) == ("WMT", 2025, "10-K")
