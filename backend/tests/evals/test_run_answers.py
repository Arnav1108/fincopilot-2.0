"""Tests for evals.run_answers (spec tests 24-28)."""
import asyncio
import json
import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import redis.asyncio

from app.agent import router
from app.agent.executor import executor_node
from app.agent.state import AgentState
from app.models.conversation import Conversation
from app.models.document import Document, DocumentStatus, DocumentType
from app.tools import TOOL_REGISTRY
from app.tools.base import ToolUpstreamError
from evals import common, run_answers
from evals.evaluators import router_override_predicate

# ── Router parity, crafted strings (test 24, part; plan A5) ────────────────
# Substring matching makes "target"/"budget" contain "get" and "second"/"sector"/
# "securities" contain "sec". The golden questions are added at G3.
CRAFTED_QUERIES = [
    "What is the target operating margin in the 10-K?",
    "Which second-quarter filing shows higher revenue?",
    "What budget did the SEC approve?",
    "Summarise the second section of the annual report",
    "Get Apple's 10-K",
    "Fetch Microsoft's latest filing",
    "Download the earnings transcript",
    "Retrieve the EDGAR record for NVDA",
    "Pull the 10k for XOM",
    "What was Apple's revenue in fiscal 2024?",
    "How did JPMorgan's net interest income change?",
    "What are the targets for the securities portfolio?",
    "Describe the sector outlook",
    "Which budget items are in the second half?",
    "Did revenue get better year over year?",
    "List the risk factors in the filing",
    "What is the target dividend payout?",
    "Explain the togetherness of segments in the 10-Q",
    "Was there a pullback in capex per the annual report?",
    "How much did Exxon spend on research?",
]


def test_crafted_queries_cover_both_outcomes():
    assert len(CRAFTED_QUERIES) == 20
    outcomes = {router_override_predicate(q) for q in CRAFTED_QUERIES}
    assert outcomes == {True, False}
    assert any(w in q.lower() for q in CRAFTED_QUERIES for w in ("target", "budget"))
    assert any("second" in q.lower() for q in CRAFTED_QUERIES)


async def _router_calls_llm(query: str) -> bool:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content="simple"))]
    create = AsyncMock(return_value=response)
    state = {
        "query": query,
        "conversation_id": "00000000-0000-0000-0000-000000000002",
        "has_uploaded_documents": True,
        "conversation_summary": "",
        "recent_messages": [],
    }
    with patch.object(router.openai_client.chat.completions, "create", create):
        result = await router.router_node(state)
    assert "error" not in result
    if create.await_count == 0:
        assert result == {"classification": "complex"}
    return create.await_count > 0


@pytest.mark.parametrize("query", CRAFTED_QUERIES)
async def test_router_override_parity_crafted(query):
    assert router_override_predicate(query) == (not await _router_calls_llm(query))


# ── Headless initial state (test 25) ───────────────────────────────────────

USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
CONV_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
DOCS = [{"id": "d1", "filename": "AAPL_10-K_2024-09-28.htm", "doc_type": "10-K", "ticker": "AAPL",
         "filing_date": "2024-11-01"}]


def test_initial_state_has_exactly_the_agent_state_keys():
    state = run_answers.build_initial_state(
        query="What were Apple's FY24 net sales?",
        user_id=USER_ID,
        conversation_id=CONV_ID,
        available_documents=DOCS,
    )
    assert set(state) == set(AgentState.__annotations__)
    assert state == {
        "user_id": str(USER_ID),
        "conversation_id": str(CONV_ID),
        "query": "What were Apple's FY24 net sales?",
        "model": "gpt-4o",
        "classification": "simple",
        "plan": [],
        "tool_results": {},
        "retrieved_chunks": [],
        "reranked_chunks": [],
        "retrieval_quality_score": 1.0,
        "rag_used": False,
        "relevance_score": None,
        "retry_count": 0,
        "conversation_summary": "",
        "recent_messages": [],
        "final_output": "",
        "error": None,
        "analyst_profile": {},
        "has_uploaded_documents": True,
        "available_documents": DOCS,
        "portfolio_data": None,
        "chart_data": None,
    }
    # AgentState holds JSON primitives only.
    json.dumps(state)


def test_initial_state_model_override():
    state = run_answers.build_initial_state(
        query="q", user_id=str(USER_ID), conversation_id=str(CONV_ID), available_documents=[], model="gpt-4o-mini"
    )
    assert state["model"] == "gpt-4o-mini"
    assert state["user_id"] == str(USER_ID)


async def test_load_available_documents_matches_chat_shape(db, test_user):
    conv = Conversation(user_id=test_user.id, title="eval")
    other = Conversation(user_id=test_user.id, title="other")
    db.add_all([conv, other])
    await db.commit()

    async def add(conversation, filename, doc_type, status, ticker=None, filing_date=None):
        doc = Document(user_id=test_user.id, conversation_id=conversation.id, filename=filename,
                       doc_type=doc_type, status=status, ticker=ticker, filing_date=filing_date)
        db.add(doc)
        await db.commit()
        return doc

    k = await add(conv, "AAPL_10-K_2024-09-28.htm", DocumentType.filing_10k, DocumentStatus.ready,
                  "AAPL", date(2024, 11, 1))
    note = await add(conv, "notes.txt", DocumentType.other, DocumentStatus.ready)
    await add(conv, "broken.htm", DocumentType.filing_10q, DocumentStatus.failed, "AAPL")
    await add(other, "MSFT_10-K.htm", DocumentType.filing_10k, DocumentStatus.ready, "MSFT")

    docs = await run_answers.load_available_documents(db, test_user.id, conv.id)
    assert docs == [
        {"id": str(k.id), "filename": "AAPL_10-K_2024-09-28.htm", "doc_type": "10-K", "ticker": "AAPL",
         "filing_date": "2024-11-01"},
        {"id": str(note.id), "filename": "notes.txt", "doc_type": "other", "ticker": None, "filing_date": None},
    ]


# ── Default stubs (test 26) ────────────────────────────────────────────────

STUB_PLAN_INPUTS = {
    "document_finder": {"ticker": "AAPL", "filing_type": "10-K"},
    "financial_data": {"ticker": "AAPL"},
    "company_comparator": {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue"]},
    "web_search": {"query": "apple revenue"},
}


@pytest.fixture
def no_network(monkeypatch):
    """Fail the test if anything reaches httpx or Redis."""
    guard = AsyncMock(side_effect=AssertionError("network call from a stubbed tool"))
    monkeypatch.setattr(httpx.AsyncClient, "send", guard)
    monkeypatch.setattr(httpx.Client, "send", MagicMock(side_effect=AssertionError("network call")))
    monkeypatch.setattr(redis.asyncio.Redis, "execute_command", guard)
    return guard


def test_default_stub_set():
    assert run_answers.stub_tool_names(False) == (
        "document_finder", "financial_data", "company_comparator", "web_search", "news_fetch",
    )
    for name in run_answers.NEVER_STUBBED_TOOLS:
        assert name not in run_answers.stub_tool_names(False)
        assert name not in run_answers.stub_tool_names(True)


async def test_stubs_raise_and_count_without_network(no_network):
    originals = dict(TOOL_REGISTRY)
    with run_answers.stub_tools() as info, run_answers.count_stub_calls() as counts:
        assert info.stubbed_tools == sorted(STUB_PLAN_INPUTS)
        assert info.not_registered == ["news_fetch"]
        for name in STUB_PLAN_INPUTS:
            assert isinstance(TOOL_REGISTRY[name], run_answers.StubTool)
        for name in run_answers.NEVER_STUBBED_TOOLS:
            assert TOOL_REGISTRY[name] is originals[name]
        for name in STUB_PLAN_INPUTS:
            with pytest.raises(ToolUpstreamError, match=f"{name} unavailable in eval harness"):
                await TOOL_REGISTRY[name](None)
    assert counts == {name: 1 for name in STUB_PLAN_INPUTS}
    assert TOOL_REGISTRY == originals
    assert all(TOOL_REGISTRY[k] is v for k, v in originals.items())
    no_network.assert_not_called()


async def test_executor_records_error_envelopes_for_stubs(no_network):
    plan = [{"tool_name": name, "input": inp} for name, inp in STUB_PLAN_INPUTS.items()]
    state = run_answers.build_initial_state(
        query="q", user_id=USER_ID, conversation_id=CONV_ID, available_documents=[]
    )
    state["plan"] = plan
    with run_answers.stub_tools(), run_answers.count_stub_calls() as counts:
        out = await executor_node(state)
    assert "error" not in out
    assert out["rag_used"] is False
    assert len(out["tool_results"]) == len(plan)
    for i, step in enumerate(plan):
        envelope = out["tool_results"][f"step_{i}"]
        assert envelope == {
            "tool_name": step["tool_name"],
            "status": "error",
            "error": f"{step['tool_name']} unavailable in eval harness",
        }
    # document_finder errored, so the executor's finder follow-up retrieval never ran.
    assert not any(key.endswith("_retrieval") for key in out["tool_results"])
    assert counts == {name: 1 for name in STUB_PLAN_INPUTS}
    no_network.assert_not_called()


def test_registry_restored_when_run_raises():
    originals = dict(TOOL_REGISTRY)
    with pytest.raises(RuntimeError):
        with run_answers.stub_tools():
            raise RuntimeError("graph blew up")
    assert all(TOOL_REGISTRY[k] is v for k, v in originals.items())
    assert set(TOOL_REGISTRY) == set(originals)


def test_news_fetch_stubbed_when_registered():
    registry = {"news_fetch": object(), "document_finder": object(), "document_retrieval": object()}
    original = dict(registry)
    with run_answers.stub_tools(registry=registry) as info:
        assert info.stubbed_tools == ["document_finder", "news_fetch"]
        assert sorted(info.not_registered) == ["company_comparator", "financial_data", "web_search"]
        assert registry["document_retrieval"] is original["document_retrieval"]
    assert registry == original


async def test_stub_counts_are_per_example_under_concurrency():
    async def example(name, n):
        with run_answers.count_stub_calls() as counts:
            for _ in range(n):
                await asyncio.sleep(0)
                with pytest.raises(ToolUpstreamError):
                    await run_answers.StubTool(name)(None)
            return counts

    a, b = await asyncio.gather(example("web_search", 3), example("financial_data", 2))
    assert a == {"web_search": 3}
    assert b == {"financial_data": 2}


async def test_stub_outside_counting_context_still_raises():
    with pytest.raises(ToolUpstreamError):
        await run_answers.StubTool("web_search")(None)


# ── --live-tools (test 26a) ────────────────────────────────────────────────

async def test_live_tools_keeps_live_data_tools(db, tmp_path):
    originals = dict(TOOL_REGISTRY)
    with run_answers.stub_tools(live_tools=True) as info:
        for name in ("financial_data", "company_comparator", "web_search"):
            assert TOOL_REGISTRY[name] is originals[name]
        assert isinstance(TOOL_REGISTRY["document_finder"], run_answers.StubTool)
        assert info.stubbed_tools == ["document_finder"]
        assert info.not_registered == []
    assert all(TOOL_REGISTRY[k] is v for k, v in originals.items())

    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:rag-golden-v1",
        "user_id": str(uuid.uuid4()), "conversation_id": str(uuid.uuid4()),
        "seeded_at": "2026-12-08T00:00:00Z", "documents": {}, "chunk_counts": {},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    snap = await common.config_snapshot(
        db,
        runner="answers",
        cli_args={"model": "gpt-4o", "smoke": False, **info.cli_fields()},
        golden_path=tmp_path / "v1.jsonl",
        manifest_path=manifest_path,
    )
    assert snap["live_tools"] is True
    assert snap["stubbed_tools"] == ["document_finder"]
