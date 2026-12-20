"""Query understanding, the rewriter step (agent-v2 spec R7-R11, R49; plan P3-4; T7-T9)."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from app.agent import query_understanding as qu
from app.config import settings

FORBIDDEN_KWARGS = {"temperature", "top_p", "max_tokens", "n", "seed", "stop", "tools", "stream"}
DOCS = [
    {"id": "u1", "filename": "WMT_10-K.htm", "doc_type": "10-K", "ticker": "wmt"},
    {"id": "u2", "filename": "AMZN_10-Q.htm", "doc_type": "10-Q", "ticker": "AMZN"},
    {"id": "u3", "filename": "WMT_10-Q.htm", "doc_type": "10-Q", "ticker": "WMT"},
]
QUESTION = "Which had higher operating income, Walmart or Amazon?"


def _client(content=None, side_effect=None) -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=resp, side_effect=side_effect)
    return client


async def _understand(content=None, docs=DOCS, side_effect=None, search_text="operating income"):
    client = _client(content, side_effect)
    with patch("app.agent.query_understanding.openai_client", client):
        result = await qu.understand(QUESTION, search_text, docs)
    return result, client


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "REWRITER_MODEL", "gpt-6-luna")
    monkeypatch.setattr(settings, "REWRITER_REASONING_EFFORT", "none")
    monkeypatch.setattr(settings, "REWRITER_TEMPERATURE", None)


# ── T7: exact kwargs and the R8 message ───────────────────────────────────────

async def test_t7_exact_kwargs():
    _, client = await _understand('{"keyword_queries": ["operating income"], "entities": []}')
    kwargs = client.chat.completions.create.await_args.kwargs
    assert set(kwargs) == {"model", "reasoning_effort", "max_completion_tokens", "messages", "response_format"}
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["reasoning_effort"] == "none"
    assert kwargs["max_completion_tokens"] == 400
    assert kwargs["response_format"] == {"type": "json_object"}
    assert not FORBIDDEN_KWARGS & set(kwargs)
    assert kwargs["messages"][0] == {"role": "system", "content": qu._SYSTEM_PROMPT_REWRITER}
    assert [m["role"] for m in kwargs["messages"]] == ["system", "user"]


async def test_t7_user_message_with_documents():
    _, client = await _understand('{"keyword_queries": [], "entities": []}')
    assert client.chat.completions.create.await_args.kwargs["messages"][1]["content"] == (
        f"Question: {QUESTION}\n"
        "Search text: operating income\n"
        "Companies: WMT, AMZN\n"
        "Filing types: 10-K, 10-Q"
    )


async def test_t7_user_message_without_documents():
    _, client = await _understand('{"keyword_queries": [], "entities": []}', docs=[], search_text=QUESTION)
    assert client.chat.completions.create.await_args.kwargs["messages"][1]["content"] == (
        f"Question: {QUESTION}\nSearch text: {QUESTION}\nCompanies: none\nFiling types: unknown"
    )


async def test_temperature_sent_only_when_set(monkeypatch):
    monkeypatch.setattr(settings, "REWRITER_TEMPERATURE", 0.0)
    _, client = await _understand('{"keyword_queries": []}')
    assert client.chat.completions.create.await_args.kwargs["temperature"] == 0.0


def test_r11_message_holds_only_the_four_lines():
    # No summary, recent messages, filenames, ids or chunk text reach the rewriter.
    msg = qu.build_user_message(QUESTION, "operating income", DOCS)
    assert msg.count("\n") == 3
    assert not any(s in msg for s in ("WMT_10-K.htm", "u1", "HyDE", "summary"))

