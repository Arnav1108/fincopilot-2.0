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

async def test_valid_reply_is_parsed():
    reply = {"keyword_queries": ["operating income consolidated statements of income", "operating profit"],
             "entities": [{"ticker": "WMT", "fiscal_year": 2025, "form_type": "10-K",
                           "keyword_queries": ["operating income"]},
                          {"ticker": "AMZN", "fiscal_year": None, "form_type": None,
                           "keyword_queries": ["operating income"]}]}
    with capture_logs() as logs:
        result, _ = await _understand(json.dumps(reply))
    assert result == qu.Understanding(
        keyword_queries=("operating income consolidated statements of income", "operating profit"),
        entities=(qu.Entity("WMT", 2025, "10-K", ("operating income",)),
                  qu.Entity("AMZN", None, None, ("operating income",))),
    )
    (done,) = [e for e in logs if e["event"] == "query_understanding_completed"]
    assert done["entity_count"] == 2 and done["keyword_count"] == 2 and "latency_ms" in done
    assert [e["event"] for e in logs if e["event"].startswith("query_understanding")] == [
        "query_understanding_started", "query_understanding_completed"]

# ── T8: validation table and failures (R9, R10) ───────────────────────────────

def _one(**entity) -> str:
    return json.dumps({"keyword_queries": ["operating income"], "entities": [entity]})


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_one(ticker="XOM"), qu.Entity(None, None, None)),  # not in available_documents
        (_one(ticker="amzn"), qu.Entity("AMZN", None, None)),  # case folded
        (_one(ticker="WMT", fiscal_year=1850), qu.Entity("WMT", None, None)),
        (_one(ticker="WMT", fiscal_year="2025"), qu.Entity("WMT", None, None)),  # a string is rejected
        (_one(ticker="WMT", fiscal_year=True), qu.Entity("WMT", None, None)),
        (_one(ticker="WMT", fiscal_year=2025), qu.Entity("WMT", 2025, None)),
        (_one(ticker="WMT", form_type="annual"), qu.Entity("WMT", None, "10-K")),  # alias of 10-K
        (_one(ticker="WMT", form_type="annual report"), qu.Entity("WMT", None, None)),
        (_one(ticker="WMT", form_type="transcript"), qu.Entity("WMT", None, None)),  # not a filing type
        (_one(ticker="WMT", form_type="10-Q"), qu.Entity("WMT", None, "10-Q")),
        (_one(ticker=None, keyword_queries=["a b", "A  B", "", "c"]), qu.Entity(None, None, None, ("a b", "c"))),
    ],
)
async def test_t8_entity_validation(reply, expected):
    result, _ = await _understand(reply)
    assert result.entities == (expected,)
    assert not result.failed


async def test_t8_five_entities_are_cut_to_four():
    reply = {"entities": [{"ticker": "WMT"}] * 5}
    with capture_logs() as logs:
        result, _ = await _understand(json.dumps(reply))
    assert len(result.entities) == 4
    assert [e["log_level"] for e in logs if e["event"] == "query_understanding_entities_truncated"] == ["warning"]


async def test_t8_keyword_queries_validated():
    long = " ".join(["revenue"] * 40)  # 319 characters
    reply = {"keyword_queries": ["  net sales  ", "NET SALES", "", 7, "inventories, net", "goodwill", "x y", long]}
    result, _ = await _understand(json.dumps(reply))
    assert result.keyword_queries == ("net sales", "inventories, net", "goodwill")
    (cut,) = (await _understand(json.dumps({"keyword_queries": [long]})))[0].keyword_queries
    assert len(cut) <= 200 and cut == " ".join(["revenue"] * 25) and not cut.endswith(" ")


@pytest.mark.parametrize(
    ("content", "side_effect", "error_type"),
    [
        ("[1, 2]", None, "ValueError"), ('"text"', None, "ValueError"), ("", None, "JSONDecodeError"),
        ("null", None, "ValueError"), ("{not json", None, "JSONDecodeError"),
        (None, RuntimeError("api down"), "RuntimeError"), (None, TimeoutError(), "TimeoutError"),
    ],
)
async def test_t8_failures_give_the_empty_result_and_one_warning(content, side_effect, error_type):
    with capture_logs() as logs:
        result, _ = await _understand(content, side_effect=side_effect)
    assert result == qu.Understanding(failed=True)
    assert not result.keyword_queries and not result.entities
    (warning,) = [e for e in logs if e["log_level"] == "warning"]
    assert warning == {"event": "query_understanding_failed", "error_type": error_type, "log_level": "warning"}
    assert "operating" not in str(logs) and "Walmart" not in str(logs)


async def test_t8_real_timeout(monkeypatch):
    import asyncio

    async def slow(**_):
        await asyncio.sleep(5)

    monkeypatch.setattr(settings, "QUERY_UNDERSTAND_TIMEOUT_S", 0.01)
    client = MagicMock()
    client.chat.completions.create = slow
    with capture_logs() as logs, patch("app.agent.query_understanding.openai_client", client):
        result = await qu.understand(QUESTION, "operating income", DOCS)
    assert result.failed
    assert [e["error_type"] for e in logs if e["event"] == "query_understanding_failed"] == ["TimeoutError"]

# ── T9: the rewrite cache hook (R49) ──────────────────────────────────────────

REPLY = '{"keyword_queries": ["operating income"], "entities": [{"ticker": "WMT"}]}'


def test_cache_is_off_by_default():
    assert qu._cache is None


async def test_t9_miss_calls_once_and_stores_then_hit_makes_no_call(monkeypatch):
    cache: dict[str, str] = {}
    monkeypatch.setattr(qu, "_cache", cache)
    first, client = await _understand(REPLY)
    assert client.chat.completions.create.await_count == 1
    assert cache == {qu.cache_key(QUESTION, "operating income", DOCS): REPLY}
    second, client2 = await _understand('{"keyword_queries": ["something else"]}')
    assert client2.chat.completions.create.await_count == 0
    assert second == first and first.keyword_queries == ("operating income",)


async def test_t9_failed_reply_is_not_cached(monkeypatch):
    cache: dict[str, str] = {}
    monkeypatch.setattr(qu, "_cache", cache)
    result, _ = await _understand("{not json")
    assert result.failed and cache == {}


def test_t9_key_changes_with_each_component(monkeypatch):
    base = qu.cache_key(QUESTION, "operating income", DOCS)
    assert base == qu.cache_key(QUESTION, "operating income", [dict(d) for d in DOCS])
    keys = {
        qu.cache_key(QUESTION + "?", "operating income", DOCS),
        qu.cache_key(QUESTION, "operating profit", DOCS),
        qu.cache_key(QUESTION, "operating income", DOCS[:1]),
    }
    monkeypatch.setattr(settings, "REWRITER_MODEL", "gpt-5.4-mini")
    keys.add(qu.cache_key(QUESTION, "operating income", DOCS))
    monkeypatch.setattr(settings, "REWRITER_MODEL", "gpt-6-luna")
    monkeypatch.setattr(settings, "REWRITER_REASONING_EFFORT", "low")
    keys.add(qu.cache_key(QUESTION, "operating income", DOCS))
    monkeypatch.setattr(settings, "REWRITER_REASONING_EFFORT", "none")
    monkeypatch.setattr(qu, "_SYSTEM_PROMPT_REWRITER", qu._SYSTEM_PROMPT_REWRITER + " ")
    keys.add(qu.cache_key(QUESTION, "operating income", DOCS))
    assert len(keys) == 6 and base not in keys
