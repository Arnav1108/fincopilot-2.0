"""Tests for evals.run_answers (spec tests 24-28)."""
import asyncio
import json
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import redis.asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.agent import router
from app.agent.executor import executor_node
from app.agent.graph import compiled_graph
from app.agent.state import AgentState
from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.schemas.document import ChunkResult
from app.schemas.tools.document_retrieval import DocumentRetrievalOutput
from app.services.openai_client import openai_client
from app.tools import TOOL_REGISTRY
from app.tools.base import ToolUpstreamError
from evals import common, run_answers
from evals.evaluators import FAITHFULNESS_PROMPT, router_override_predicate
from tests._db import TEST_DATABASE_URL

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
    # Agent v2 P3-8 (plan A6): whole words; the first two no longer trigger, the last two do.
    "What was the budget target for the second quarter?",
    "sector security filing",
    "fetching the filings",
    "Download the 10-Ks",
]


def test_crafted_queries_cover_both_outcomes():
    assert len(CRAFTED_QUERIES) == 24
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


# ── Router parity, golden v1 questions (test 24, complete; plan G3) ────────
GOLDEN_V1_PATH = Path(__file__).resolve().parents[2] / "evals" / "golden" / "v1.jsonl"
GOLDEN_V1 = [json.loads(line) for line in GOLDEN_V1_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_golden_v1_has_60_questions():
    assert len(GOLDEN_V1) == 60 and len({q["id"] for q in GOLDEN_V1}) == 60


@pytest.mark.parametrize("question", GOLDEN_V1, ids=[q["id"] for q in GOLDEN_V1])
async def test_router_override_parity_golden(question):
    query = question["question"]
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
    # Agent v2 (plan P3-6a): retrieval_trace and grounding are optional; nodes set them only when a flag is on.
    assert set(state) == set(AgentState.__annotations__) - {"retrieval_trace", "grounding"}
    assert state == {
        "user_id": str(USER_ID),
        "conversation_id": str(CONV_ID),
        "query": "What were Apple's FY24 net sales?",
        "model": "gpt-6-luna",  # SYNTHESIZER_MODEL default (spec R1)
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


# ── Headless run, per-example record (test 27, record fields) ──────────────

TEST_URL = TEST_DATABASE_URL
AAPL_K = "AAPL_10-K_2024-09-28.htm"
SALES_QUOTE = "Total net sales were 391,035 million for the fiscal year ended September 28, 2024"
ANSWER = "Apple's total net sales were $391.0 billion [1]. See also [4]."

GOLDEN_3 = [
    {"id": "q001", "question": "What were Apple's total net sales in fiscal 2024?", "category": "figure_text",
     "answerable": True, "evidence": [{"document": AAPL_K, "answer_quote": SALES_QUOTE, "answer_pages": None}],
     "reference_answer": "$391.0 billion", "key_figures": [{"label": "net sales", "value": 391035000000, "unit": "usd"}]},
    {"id": "q002", "question": "How does Apple describe its supply chain risks?", "category": "narrative",
     "answerable": True, "evidence": [{"document": AAPL_K, "answer_quote": "Supply chain disruption could adversely affect our business results", "answer_pages": None}],
     "reference_answer": "...", "key_figures": []},
    {"id": "q003", "question": "What will Apple's dividend be in 2031?", "category": "unanswerable",
     "answerable": False, "evidence": [], "reference_answer": "Not in the filings.", "key_figures": []},
]


@pytest.fixture
async def session_factory():
    engine = create_async_engine(TEST_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def answers_env(session_factory, tmp_path):
    """A seeded one-document conversation plus manifest and 3-question golden files."""
    async with session_factory() as db:
        user = User(clerk_user_id=f"test_{uuid.uuid4()}")
        db.add(user)
        await db.commit()
        conv = Conversation(user_id=user.id, title="run_answers test")
        db.add(conv)
        await db.commit()
        doc = Document(user_id=user.id, conversation_id=conv.id, filename=AAPL_K, ticker="AAPL",
                       doc_type=DocumentType.filing_10k, status=DocumentStatus.ready, chunk_count=2)
        db.add(doc)
        await db.commit()
        for i, content in enumerate((SALES_QUOTE, "Filler text.")):
            db.add(DocumentChunk(document_id=doc.id, user_id=user.id, conversation_id=conv.id,
                                 chunk_index=i, content=content))
        await db.commit()
        ids = {"user": user.id, "conv": conv.id, "doc": doc.id}
    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:test", "user_id": str(ids["user"]),
        "conversation_id": str(ids["conv"]), "seeded_at": "2026-12-09T00:00:00Z",
        "documents": {AAPL_K: str(ids["doc"])}, "chunk_counts": {AAPL_K: 2},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    golden_path = tmp_path / "golden.jsonl"
    golden_path.write_text("".join(json.dumps(q) + "\n" for q in GOLDEN_3), encoding="utf-8")
    yield {"manifest_path": manifest_path, "golden_path": golden_path, "ids": ids, "out": tmp_path / "results"}
    async with session_factory() as db:
        await db.execute(delete(User).where(User.id == ids["user"]))
        await db.commit()


def _completion(content):
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=content))]
    return response


async def _stream(text):
    for token in (text[: len(text) // 2], text[len(text) // 2:]):
        chunk = MagicMock()
        chunk.choices = [MagicMock(delta=MagicMock(content=token))]
        yield chunk


@pytest.fixture
def agent_llm(monkeypatch):
    """Graph OpenAI calls: router says simple, selector picks document_retrieval, synthesizer streams ANSWER.

    Tracing is forced off so no graph run reaches LangSmith.
    """
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        if kwargs.get("stream"):
            return _stream(ANSWER)
        if kwargs.get("max_completion_tokens") == 10:
            return _completion("simple")
        query = kwargs["messages"][-1]["content"].splitlines()[-1]
        tool_input = {"query": query}
        if "supply chain" in query:
            tool_input["ticker"] = "AAPL"
        return _completion(json.dumps({"tool_name": "document_retrieval", "input": tool_input}))

    monkeypatch.setattr(openai_client.chat.completions, "create", AsyncMock(side_effect=create))
    return calls


@pytest.fixture
def retrieval_tool(monkeypatch, answers_env):
    """Patched document_retrieval: the evidence chunk plus a filler chunk, no DB or OpenAI."""
    seen = []

    async def fake(tool_input):
        seen.append(tool_input)
        ids = answers_env["ids"]
        chunks = [
            ChunkResult(chunk_id=uuid.uuid4(), document_id=ids["doc"], similarity_score=score, content=content,
                        metadata={"doc_filename": AAPL_K}, document_filename=AAPL_K, document_type="10-K")
            for score, content in ((0.9, SALES_QUOTE), (0.5, "Filler text."))
        ]
        return DocumentRetrievalOutput(chunks=chunks)

    monkeypatch.setitem(TOOL_REGISTRY, "document_retrieval", fake)
    return seen


def _judge_client():
    async def create(**kwargs):
        if kwargs["messages"][0]["content"] == FAITHFULNESS_PROMPT:
            return _completion(json.dumps({"supported_claims": 3, "unsupported_claims": 1, "unsupported": ["x"]}))
        return _completion(json.dumps({"abstained": False}))

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    return client


RECORD_KEYS = {
    "id", "category", "answerable", "question", "classification", "router_override_hit", "plan",
    "retrieval_queries", "filters_used", "tools_called", "stubbed_tool_calls", "retrieval_outcome", "rag_used",
    "synth_chunks", "final_output", "citations", "citations_out_of_range", "error", "latency_ms",
    "scores", "judge_raw", "judge_errors", "abstained",
    "grounding", "retrieval_calls", "filters_relaxed_calls", "understanding_failed",  # agent v2 R48
}


def _args(env, *extra):
    return run_answers.parse_args([
        "--golden", str(env["golden_path"]), "--manifest", str(env["manifest_path"]),
        "--out", str(env["out"]), "--no-langsmith", *extra,
    ])


def _result(env):
    (path,) = env["out"].glob("answers-*.json")
    return json.loads(path.read_text(encoding="utf-8"))


async def test_no_langsmith_run_records_path_fields(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network
):
    judge = _judge_client()
    code = await run_answers.run(_args(answers_env), session_factory=session_factory, judge_client=judge)
    assert code == 0
    out = _result(answers_env)
    assert out["kind"] == "answers" and out["schema_version"] == 3 and "partial" not in out
    # Schema 3 (agent v2 R46, T26): every Phase 3 flag and chunker setting, as the run saw it.
    for key in (*common.PHASE3_SETTINGS, *common.CHUNKER_SETTINGS):
        assert out["config"][key] == getattr(settings, key), key
    assert out["config"]["REWRITER_MODEL"] == settings.REWRITER_MODEL and "REWRITER_TEMPERATURE" in out["config"]
    assert out["config"]["rewrite_cache"] is None  # R49: no --rewrite-cache
    assert out["config"]["runner"] == "answers" and out["config"]["live_tools"] is False
    assert out["config"]["stubbed_tools"] == ["company_comparator", "document_finder", "financial_data", "web_search"]
    assert set(out["config"]["judge_prompt_sha256"]) == {"faithfulness", "abstention"}
    examples = out["examples"]
    assert [e["id"] for e in examples] == ["q001", "q002", "q003"]
    for e in examples:
        assert set(e) == RECORD_KEYS

    q1, q2, q3 = examples
    conv = str(answers_env["ids"]["conv"])
    assert q1["classification"] == "simple" and q1["router_override_hit"] is False
    assert q1["plan"][0]["tool_name"] == "document_retrieval"
    assert q1["plan"][0]["input"]["conversation_id"] == conv
    assert q1["retrieval_queries"] == [{
        "query": GOLDEN_3[0]["question"], "doc_ids": None,
        "filters": {"ticker": None, "doc_type": None, "fiscal_year": None},
    }]
    assert q1["filters_used"] is False and q2["filters_used"] is True
    assert q2["retrieval_queries"][0]["filters"]["ticker"] == "AAPL"
    assert q1["tools_called"] == [{"step_key": "step_0", "tool_name": "document_retrieval", "status": "ok"}]
    assert q1["stubbed_tool_calls"] == {}
    assert q1["rag_used"] is True
    assert [c["n"] for c in q1["synth_chunks"]] == [1, 2]
    assert set(q1["synth_chunks"][0]) == {"n", "chunk_id", "document_id", "score"}
    assert q1["synth_chunks"][0]["document_id"] == str(answers_env["ids"]["doc"])
    assert q1["synth_chunks"][0]["score"] == 0.9
    assert q1["final_output"] == ANSWER
    assert q1["citations"] == [1, 4] and q1["citations_out_of_range"] == 1
    assert q1["error"] is None and q1["latency_ms"] >= 0
    assert q1["retrieval_outcome"] == "retrieval_hit"
    assert q2["retrieval_outcome"] == "retrieval_miss"  # its quote is not in the returned chunks
    assert q3["retrieval_outcome"] is None  # unanswerable

    assert q1["scores"] == {"figure_match": 1, "figure_recall": 1.0, "faithfulness": 0.75,
                            "abstention_correct": True, "citations_out_of_range": 1}
    assert q2["scores"]["figure_match"] is None
    assert q3["scores"]["abstention_correct"] is False  # judge said "not abstained" on an unanswerable
    # Unanswerable: no faithfulness judge call, so it stays out of the mean (plan A22).
    assert q3["scores"]["faithfulness"] is None and q3["judge_raw"]["faithfulness"] is None
    faith_calls = [c for c in judge.chat.completions.create.await_args_list
                   if c.kwargs["messages"][0]["content"] == FAITHFULNESS_PROMPT]
    assert len(faith_calls) == 2  # q001 and q002 only
    assert q1["judge_raw"]["faithfulness"]["supported_claims"] == 3
    assert q1["judge_raw"]["abstention"] == {"abstained": False}
    assert q1["judge_errors"] == {} and q1["abstained"] is False
    # Chunk content never reaches the results file.
    assert "Filler text." not in json.dumps(out)


async def test_stubbed_tool_calls_counted_per_example(
    session_factory, answers_env, retrieval_tool, no_network, monkeypatch
):
    async def create(**kwargs):
        if kwargs.get("stream"):
            return _stream("Live data is unavailable.")
        if kwargs.get("max_completion_tokens") == 10:
            return _completion("simple")
        return _completion(json.dumps({"tool_name": "financial_data", "input": {"ticker": "AAPL"}}))

    monkeypatch.setattr(openai_client.chat.completions, "create", AsyncMock(side_effect=create))
    code = await run_answers.run(_args(answers_env), session_factory=session_factory, judge_client=_judge_client())
    assert code == 0
    for e in _result(answers_env)["examples"]:
        assert e["stubbed_tool_calls"] == {"financial_data": 1}
        assert e["tools_called"][0]["tool_name"] == "financial_data" and e["tools_called"][0]["status"] == "error"
        assert e["rag_used"] is False and e["retrieval_queries"] == []
    assert _result(answers_env)["examples"][0]["retrieval_outcome"] == "routed_away"


class _Graph:
    """Delegates to the real graph, but raises or returns an error state for chosen questions."""

    def __init__(self, raise_for=(), error_for=()):
        self.raise_for, self.error_for, self.configs = raise_for, error_for, []

    async def ainvoke(self, state, config=None):
        self.configs.append(config)
        if state["query"] in self.raise_for:
            raise RuntimeError("graph blew up")
        if state["query"] in self.error_for:
            return {**state, "error": "synthesizer failed"}
        return await compiled_graph.ainvoke(state, config=config)


async def test_graph_errors_recorded_and_exit_1(session_factory, answers_env, agent_llm, retrieval_tool, no_network):
    graph = _Graph(raise_for={GOLDEN_3[0]["question"]}, error_for={GOLDEN_3[1]["question"]})
    judge = _judge_client()
    code = await run_answers.run(_args(answers_env), session_factory=session_factory, graph=graph, judge_client=judge)
    assert code == 1
    q1, q2, q3 = _result(answers_env)["examples"]
    assert q1["error"] == "RuntimeError: graph blew up"
    assert q2["error"] == "synthesizer failed"
    assert q3["error"] is None
    assert q1["scores"]["figure_match"] == 0 and q1["scores"]["faithfulness"] is None  # fail, excluded
    assert q2["scores"]["figure_match"] is None and q2["scores"]["abstention_correct"] is None
    # Plan A19: error_count and error_rate are reported, and the Markdown lists the
    # errored examples above the summary.
    s = _result(answers_env)["summary"]
    assert (s["error_count"], s["n_errors"], s["complete"]) == (2, 2, False)
    assert s["error_rate"] == pytest.approx(2 / 3)
    (md_path,) = answers_env["out"].glob("answers-*.md")
    md = md_path.read_text(encoding="utf-8")
    assert "- **errors: 2 of 3 examples (error_rate 0.667)**" in md.splitlines()[:4]
    assert [l for l in md.splitlines() if l.startswith("## ")][:2] == ["## Errored examples", "## Summary"]
    errored = md.split("## Errored examples", 1)[1].split("## Summary", 1)[0]
    assert "| q001 |" in errored and "RuntimeError: graph blew up" in errored
    assert "| q002 |" in errored and "q003" not in errored
    # Only the non-errored example reached the judges.
    judged = [c.kwargs["messages"][1]["content"] for c in judge.chat.completions.create.await_args_list]
    assert all(GOLDEN_3[2]["question"] in text for text in judged)
    # Each example gets its own run_id.
    run_ids = [c["run_id"] for c in graph.configs]
    assert len(set(run_ids)) == 3 and all(isinstance(r, uuid.UUID) for r in run_ids)



# ── Network tool failures are errors, not routed_away (plan A23) ───────────────

def _env(tool, status, error=None):
    env = {"tool_name": tool, "status": status}
    if error is not None:
        env["error"] = error
    return env


@pytest.mark.parametrize("message", [
    "Request timed out.",  # openai.APITimeoutError
    "Connection error.",  # openai.APIConnectionError
    "ReadTimeout: timed out",
    "ConnectError: [Errno 111] Connection refused",
    "Connection reset by peer",
])
def test_network_tool_errors_match_timeouts_and_connection_failures(message):
    results = {"step_0": _env("document_retrieval", "error", message), "step_1": _env("document_retrieval", "ok")}
    assert run_answers.network_tool_errors(results) == [f"document_retrieval@step_0: {message}"]


@pytest.mark.parametrize("message", [
    "financial_data unavailable in eval harness",  # the stub's ToolUpstreamError
    "1 validation error for DocumentRetrievalInput",
    "Error code: 400 - invalid request",
])
def test_network_tool_errors_ignore_other_tool_errors(message):
    assert run_answers.network_tool_errors({"step_0": _env("financial_data", "error", message)}) == []
    assert run_answers.network_tool_errors(None) == []


def _final_with_tools(*envs, rag_used=False, reranked=()):
    return {"tool_results": {f"step_{i}": env for i, env in enumerate(envs)}, "rag_used": rag_used,
            "reranked_chunks": list(reranked), "final_output": "No information found.", "plan": []}


# Shapes of q012/q013 (every retrieval step timed out) and q009/q010 (one of two timed
# out) in answers-20261209T194854Z-409b11b.json, where q012/q013 counted as routed_away.
def test_all_retrieval_steps_timed_out_is_errored_not_routed_away():
    final = _final_with_tools(_env("document_retrieval", "error", "Request timed out."),
                              _env("document_retrieval", "error", "Request timed out."))
    record = run_answers.build_record(GOLDEN_3[0], final, {}, None, 1.0)
    assert record["error"] == ("tool network error: document_retrieval@step_0: Request timed out.; "
                               "document_retrieval@step_1: Request timed out.")
    assert record["retrieval_outcome"] is None


def test_one_retrieval_step_timed_out_is_errored():
    final = _final_with_tools(_env("document_retrieval", "error", "Request timed out."),
                              _env("document_retrieval", "ok"), rag_used=True, reranked=[{"content": SALES_QUOTE}])
    record = run_answers.build_record(GOLDEN_3[0], final, {}, None, 1.0)
    assert record["error"] == "tool network error: document_retrieval@step_0: Request timed out."
    assert record["retrieval_outcome"] is None


def test_stub_error_alone_is_still_routed_away():
    final = _final_with_tools(_env("financial_data", "error", "financial_data unavailable in eval harness"))
    record = run_answers.build_record(GOLDEN_3[0], final, {"financial_data": 1}, None, 1.0)
    assert record["error"] is None and record["retrieval_outcome"] == "routed_away"


def test_graph_error_keeps_its_message_and_has_no_outcome():
    final = _final_with_tools(_env("document_retrieval", "error", "Request timed out."))
    record = run_answers.build_record(GOLDEN_3[0], final, {}, "synthesizer failed", 1.0)
    assert record["error"] == "synthesizer failed" and record["retrieval_outcome"] is None


def test_summarise_excludes_network_errored_examples_from_routed_away():
    finals = [
        _final_with_tools(_env("document_retrieval", "error", "Request timed out.")),  # network: errored
        _final_with_tools(_env("financial_data", "error", "financial_data unavailable in eval harness")),  # routed
        _final_with_tools(_env("document_retrieval", "ok"), rag_used=True, reranked=[{"content": SALES_QUOTE}]),
    ]
    examples = []
    for final in finals:
        record = run_answers.build_record(GOLDEN_3[0], final, {}, None, 1.0)
        record.update(scores={"figure_match": None, "figure_recall": None, "faithfulness": None,
                              "abstention_correct": None, "citations_out_of_range": 0},
                      abstained=None, judge_errors={})
        examples.append(record)
    s = run_answers.summarise(examples)
    assert (s["error_count"], s["n"]) == (1, 3)
    assert s["routed_away_rate"] == pytest.approx(1 / 2)  # the stub-only example of the two non-errored
    assert s["retrieval_hit_rate"] == pytest.approx(1 / 2)


async def test_retrieval_timeout_in_run_is_errored_and_exits_1(
    session_factory, answers_env, agent_llm, no_network, monkeypatch
):
    """Mocked APITimeoutError inside document_retrieval: no OpenAI or network call is made."""
    import openai

    async def timed_out(tool_input):
        raise openai.APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/embeddings"))

    monkeypatch.setitem(TOOL_REGISTRY, "document_retrieval", timed_out)
    judge = _judge_client()
    code = await run_answers.run(_args(answers_env), session_factory=session_factory, judge_client=judge)
    assert code == 1
    examples = _result(answers_env)["examples"]
    for e in examples:
        assert e["error"].startswith("tool network error: document_retrieval@") and "Request timed out." in e["error"]
        assert e["retrieval_outcome"] is None
    s = _result(answers_env)["summary"]
    assert (s["error_count"], s["complete"]) == (3, False)
    assert s["routed_away_rate"] is None  # no non-errored answerable example left
    judge.chat.completions.create.assert_not_awaited()

async def test_limit_marks_partial(session_factory, answers_env, agent_llm, retrieval_tool, no_network):
    code = await run_answers.run(_args(answers_env, "--limit", "1"), session_factory=session_factory,
                                 judge_client=_judge_client())
    assert code == 0
    out = _result(answers_env)
    assert out["partial"] is True and [e["id"] for e in out["examples"]] == ["q001"]
    assert out["config"]["cli_args"]["limit"] == 1


async def test_manifest_mismatch_exits_2_before_openai(session_factory, answers_env, agent_llm, retrieval_tool):
    manifest = json.loads(answers_env["manifest_path"].read_text(encoding="utf-8"))
    manifest["chunk_counts"][AAPL_K] = 3
    answers_env["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    judge = _judge_client()
    with pytest.raises(SystemExit) as exc:
        await run_answers.run(_args(answers_env), session_factory=session_factory, judge_client=judge)
    assert exc.value.code == 2
    assert agent_llm == [] and retrieval_tool == []
    judge.chat.completions.create.assert_not_called()


def test_cli_defaults():
    args = run_answers.parse_args([])
    from app.config import settings

    assert (args.model, args.judge_model, args.concurrency) == (settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL, 2)
    assert (settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL) == ("gpt-6-luna", "gpt-6-luna")
    assert args.limit is None and args.live_tools is False and args.no_langsmith is False
    with pytest.raises(SystemExit):
        run_answers.parse_args(["--limit", "0"])


# ── Summary, rates and output files (test 27, JSON shape and rates) ────────

SUMMARY_KEYS = {
    "n", "n_errors", "error_count", "error_rate", "complete", "figure_match_rate", "figure_recall", "faithfulness_mean",
    "correct_abstention_rate", "false_abstention_rate", "rag_used_rate_answerable",
    "routed_away_rate", "retrieval_empty_rate", "retrieval_miss_rate", "retrieval_hit_rate",
    "retrieval_miss_rate_given_routed", "router_override_hits", "filters_used_count", "stubbed_tool_calls",
    "live_tools", "citations_out_of_range_total", "judge_errors",
    # agent v2 R48
    "classification_counts", "uncited_claim_rate", "ungrounded_figure_rate", "out_of_range_rate", "repair_rate",
    "abstained_heuristic_rate", "retrieval_calls_mean", "retrieval_calls_max", "filters_relaxed_count",
    "understanding_failed_count", "latency_ms_p50", "latency_ms_p95",
}


async def test_no_langsmith_json_shape_rates_and_markdown(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network, capsys
):
    code = await run_answers.run(_args(answers_env), session_factory=session_factory, judge_client=_judge_client())
    assert code == 0
    out = _result(answers_env)
    assert {"kind", "schema_version", "run_id", "config", "langsmith", "summary", "by_category", "examples"} <= set(out)
    uuid.UUID(out["run_id"])
    assert out["langsmith"] == {"dataset": None, "experiment_name": None, "url": None}
    s = out["summary"]
    assert set(s) == SUMMARY_KEYS
    assert (s["n"], s["n_errors"], s["complete"]) == (3, 0, True)
    assert (s["error_count"], s["error_rate"]) == (0, 0.0)
    assert s["figure_match_rate"] == 1.0 and s["figure_recall"] == 1.0
    assert s["faithfulness_mean"] == 0.75
    assert s["correct_abstention_rate"] == 0.0 and s["false_abstention_rate"] == 0.0
    assert s["rag_used_rate_answerable"] == 1.0
    assert s["routed_away_rate"] == 0.0 and s["retrieval_empty_rate"] == 0.0
    assert s["retrieval_hit_rate"] == 0.5 and s["retrieval_miss_rate"] == 0.5
    assert s["retrieval_miss_rate_given_routed"] == 0.5
    assert s["router_override_hits"] == 0 and s["filters_used_count"] == 1
    assert s["stubbed_tool_calls"] == {} and s["live_tools"] is False
    assert s["citations_out_of_range_total"] == 3 and s["judge_errors"] == 0
    assert set(out["by_category"]) == {"figure_text", "narrative", "unanswerable"}
    assert out["by_category"]["narrative"]["retrieval_miss_rate"] == 1.0
    assert out["by_category"]["unanswerable"]["correct_abstention_rate"] == 0.0

    (md_path,) = answers_env["out"].glob("answers-*.md")
    (json_path,) = answers_env["out"].glob("answers-*.json")
    assert md_path.stem == json_path.stem and not md_path.stem.startswith("answers-smoke")
    md = md_path.read_text(encoding="utf-8")
    assert "- **errors: 0 of 3 examples (error_rate 0.000)**" in md
    assert [l for l in md.splitlines() if l.startswith("## ")] == [
        "## Summary", "## By category", "## Failed figure match or abstention"]
    rows = [l.split("|")[1].strip() for l in md.splitlines() if l.startswith("| ")]
    assert rows.index("routed_away_rate") + 1 == rows.index("retrieval_miss_rate")
    failed = md.split("## Failed figure match or abstention", 1)[1]
    assert "| q003 | unanswerable | abstention |" in failed and "q001" not in failed
    printed = capsys.readouterr().out
    assert "figure_match_rate" in printed and "errors: 0 of 3 examples (error_rate 0.000)" in printed


def _example(i, category="narrative", *, answerable=True, error=None, outcome="retrieval_hit", fm=None,
             faith=None, abstained=False, judge_errors=None, stub=None, cites=0, override=False, filters=False):
    return {
        "id": f"q{i:03d}", "category": category, "answerable": answerable, "error": error,
        "retrieval_outcome": outcome if answerable else None, "rag_used": outcome not in ("routed_away",),
        "scores": {"figure_match": fm, "figure_recall": None if fm is None else float(fm), "faithfulness": faith,
                   "abstention_correct": None if abstained is None else (abstained if not answerable else not abstained),
                   "citations_out_of_range": cites},
        "abstained": abstained, "judge_errors": judge_errors or {}, "stubbed_tool_calls": stub or {},
        "citations_out_of_range": cites, "router_override_hit": override, "filters_used": filters,
    }


def test_summarise_errors_rates_and_counts():
    examples = [
        _example(1, "figure_text", fm=1, faith=1.0),
        _example(2, "figure_text", fm=0, error="boom", outcome="routed_away"),  # errored: fail, else excluded
        _example(3, outcome="routed_away", faith=None, stub={"financial_data": 2}, override=True),
        _example(4, outcome="retrieval_miss", faith=0.5, judge_errors={"abstention": "bad"}, abstained=None,
                 stub={"financial_data": 1, "web_search": 1}, cites=2, filters=True),
        _example(5, "unanswerable", answerable=False, abstained=True),
        _example(6, "unanswerable", answerable=False, abstained=False),
    ]
    s = run_answers.summarise(examples)
    assert s["n"] == 6 and s["n_errors"] == 1
    assert s["error_count"] == 1 and s["error_rate"] == pytest.approx(1 / 6)
    assert s["figure_match_rate"] == 0.5  # the errored example counts as a fail
    assert s["faithfulness_mean"] == 0.75
    assert s["routed_away_rate"] == pytest.approx(1 / 3)  # q003 of q001/q003/q004; q002 errored
    assert s["retrieval_miss_rate"] == pytest.approx(1 / 3)
    assert s["retrieval_miss_rate_given_routed"] == 0.5  # routed-away never counts as a miss
    assert s["correct_abstention_rate"] == 0.5
    assert s["false_abstention_rate"] == 0.0  # q004's judge failed, so it is left out
    assert s["rag_used_rate_answerable"] == pytest.approx(2 / 3)
    assert s["stubbed_tool_calls"] == {"financial_data": 3, "web_search": 1}
    assert s["judge_errors"] == 1 and s["citations_out_of_range_total"] == 2
    assert s["router_override_hits"] == 1 and s["filters_used_count"] == 1


def test_summarise_faithfulness_mean_excludes_unanswerable_smoke_q005():
    # Smoke run 20261209T142902Z: q001-q004 scored 1.0 and the unanswerable q005 scored 0.0,
    # for a mean of 0.8. The mean is over answerable questions only (plan A22).
    examples = [_example(i, faith=1.0) for i in range(1, 5)]
    examples.append(_example(5, "unanswerable", answerable=False, abstained=True, faith=0.0))
    s = run_answers.summarise(examples)
    assert s["faithfulness_mean"] == 1.0
    assert s["correct_abstention_rate"] == 1.0
    assert run_answers.summarise(examples[4:])["faithfulness_mean"] is None


def test_summarise_empty_groups_are_null():
    s = run_answers.summarise([_example(1, "unanswerable", answerable=False, abstained=True)])
    assert s["false_abstention_rate"] is None and s["routed_away_rate"] is None
    assert s["figure_match_rate"] is None and s["correct_abstention_rate"] == 1.0
    assert (s["error_count"], s["error_rate"]) == (0, 0.0)
    empty = run_answers.summarise([])
    assert (empty["error_count"], empty["error_rate"]) == (0, None)


# ── LangSmith dataset and experiment (test 28; plan X5) ────────────────────

class FakeLSClient:
    """In-memory stand-in for ``langsmith.Client``: no network."""

    def __init__(self):
        self.datasets: dict[str, list[MagicMock]] = {}
        self.calls: list[str] = []

    def has_dataset(self, *, dataset_name):
        self.calls.append("has_dataset")
        return dataset_name in self.datasets

    def create_dataset(self, dataset_name, **kwargs):
        self.calls.append("create_dataset")
        self.datasets[dataset_name] = []

    def list_examples(self, dataset_name=None, **kwargs):
        self.calls.append("list_examples")
        return iter(list(self.datasets[dataset_name]))

    def create_examples(self, *, dataset_name, examples):
        self.calls.append("create_examples")
        for ex in examples:
            self.datasets[dataset_name].append(MagicMock(id=uuid.uuid4(), inputs=dict(ex["inputs"]),
                                                         outputs=json.loads(json.dumps(ex["outputs"])),
                                                         metadata=dict(ex["metadata"])))

    def update_example(self, example_id, *, inputs, outputs, metadata):
        self.calls.append("update_example")
        for ex in (e for exs in self.datasets.values() for e in exs if e.id == example_id):
            ex.inputs, ex.outputs, ex.metadata = inputs, outputs, metadata


def test_upsert_dataset_is_idempotent():
    client = FakeLSClient()
    assert run_answers.upsert_dataset(client, "ds", GOLDEN_3) == {"created": 3, "updated": 0, "unchanged": 0}
    client.calls.clear()
    assert run_answers.upsert_dataset(client, "ds", GOLDEN_3) == {"created": 0, "updated": 0, "unchanged": 3}
    assert "create_examples" not in client.calls and "update_example" not in client.calls
    assert "create_dataset" not in client.calls

    changed = [dict(q) for q in GOLDEN_3] + [{**GOLDEN_3[1], "id": "q004", "question": "A brand new question?"}]
    changed[0]["reference_answer"] = "$391.035 billion"
    client.datasets["ds"][1].metadata["source"] = "kept"
    assert run_answers.upsert_dataset(client, "ds", changed) == {"created": 1, "updated": 1, "unchanged": 2}
    examples = {e.metadata["id"]: e for e in client.datasets["ds"]}
    assert len(examples) == 4
    assert examples["q001"].outputs["reference_answer"] == "$391.035 billion"
    assert examples["q002"].metadata == {"id": "q002", "category": "narrative", "source": "kept"}
    assert examples["q004"].inputs == {"question": "A brand new question?"}
    assert set(examples["q001"].outputs) == {"reference_answer", "key_figures", "answerable", "evidence"}


def test_dataset_example_shape():
    ex = run_answers.dataset_example(GOLDEN_3[0])
    assert ex["inputs"] == {"question": GOLDEN_3[0]["question"]}
    assert ex["metadata"] == {"id": "q001", "category": "figure_text"}


def test_ls_evaluators_report_precomputed_scores():
    outputs = {"scores": {"figure_match": 1, "figure_recall": 0.5, "faithfulness": None,
                          "abstention_correct": True, "citations_out_of_range": 2}}
    got = {fn.__name__: fn(outputs) for fn in run_answers.LS_EVALUATORS}
    assert got == {
        "figure_match": {"key": "figure_match", "score": 1},
        "figure_recall": {"key": "figure_recall", "score": 0.5},
        "faithfulness": {"key": "faithfulness", "score": None},
        "abstention_correct": {"key": "abstention_correct", "score": 1},
        "citations_out_of_range": {"key": "citations_out_of_range", "score": 2},
    }


async def test_missing_langsmith_key_exits_2(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "")
    args = run_answers.parse_args(["--golden", str(tmp_path / "g.jsonl")])
    with pytest.raises(SystemExit) as exc:
        await run_answers.run(args, session_factory=None)
    assert exc.value.code == 2


class FakeResults:
    def __init__(self, rows):
        self.rows, self.experiment_name = rows, "rag-p0-abc123"
        self.url = "https://smith.langchain.com/o/x/datasets/y/compare?selectedSessions=z"

    def __aiter__(self):
        async def gen():
            for row in self.rows:
                yield row
        return gen()


async def test_langsmith_path_runs_target_through_aevaluate(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network, monkeypatch, capsys
):
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "test-key")
    client = FakeLSClient()
    seen = {}

    async def fake_aevaluate(target, /, *, data, evaluators, experiment_prefix, max_concurrency, metadata, client):
        seen.update(prefix=experiment_prefix, concurrency=max_concurrency, metadata=metadata,
                    evaluators=[e.__name__ for e in evaluators], ids=[d.metadata["id"] for d in data])
        rows = []
        for example in data:
            outputs = await target(example.inputs)
            rows.append({"run": MagicMock(outputs=outputs), "example": example})
        return FakeResults(rows)

    args = run_answers.parse_args([
        "--golden", str(answers_env["golden_path"]), "--manifest", str(answers_env["manifest_path"]),
        "--out", str(answers_env["out"]), "--concurrency", "3", "--limit", "2",
    ])
    code = await run_answers.run(args, session_factory=session_factory, judge_client=_judge_client(),
                                 ls_client=client, aevaluate_fn=fake_aevaluate)
    assert code == 0
    assert len(client.datasets["fincopilot-rag-golden-v1"]) == 3  # the whole golden file is upserted
    assert seen["prefix"] == "rag-p0" and seen["concurrency"] == 3
    assert seen["ids"] == ["q001", "q002"]  # --limit picks the examples evaluated
    assert seen["evaluators"] == list(run_answers.LS_SCORE_KEYS)
    out = _result(answers_env)
    assert seen["metadata"] == out["config"]
    assert out["langsmith"] == {"dataset": "fincopilot-rag-golden-v1", "experiment_name": "rag-p0-abc123",
                                "url": FakeResults([]).url}
    assert [e["id"] for e in out["examples"]] == ["q001", "q002"] and out["partial"] is True
    assert out["examples"][0]["scores"]["figure_match"] == 1
    assert f"experiment: {FakeResults([]).url}" in capsys.readouterr().out


async def test_langsmith_missing_row_recorded_as_error(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network, monkeypatch
):
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "test-key")

    async def fake_aevaluate(target, /, **kwargs):
        first = kwargs["data"][0]
        return FakeResults([{"run": MagicMock(outputs=await target(first.inputs)), "example": first}])

    args = run_answers.parse_args([
        "--golden", str(answers_env["golden_path"]), "--manifest", str(answers_env["manifest_path"]),
        "--out", str(answers_env["out"]),
    ])
    code = await run_answers.run(args, session_factory=session_factory, judge_client=_judge_client(),
                                 ls_client=FakeLSClient(), aevaluate_fn=fake_aevaluate)
    assert code == 1
    examples = _result(answers_env)["examples"]
    assert examples[0]["error"] is None
    assert [e["error"] for e in examples[1:]] == ["no result from LangSmith experiment"] * 2


# ── --smoke (test 26b) ─────────────────────────────────────────────────────

def test_smoke_defaults():
    smoke = run_answers.parse_args(["--smoke"])
    assert smoke.golden == run_answers.SMOKE_GOLDEN_PATH == run_answers.Path("evals/golden/smoke.jsonl")
    assert smoke.manifest.as_posix() == "evals/golden/manifest.smoke.json"
    full = run_answers.parse_args([])
    assert full.golden.as_posix() == "evals/golden/v1.jsonl" and full.manifest.as_posix() == "evals/golden/manifest.json"
    assert full.smoke is False


async def test_smoke_uses_smoke_dataset_prefix_and_file_names(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network, monkeypatch
):
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "test-key")
    client = FakeLSClient()
    seen = {}

    async def fake_aevaluate(target, /, *, data, experiment_prefix, **kwargs):
        seen["prefix"] = experiment_prefix
        return FakeResults([{"run": MagicMock(outputs=await target(d.inputs)), "example": d} for d in data])

    args = run_answers.parse_args([
        "--smoke", "--golden", str(answers_env["golden_path"]), "--manifest", str(answers_env["manifest_path"]),
        "--out", str(answers_env["out"]),
    ])
    code = await run_answers.run(args, session_factory=session_factory, judge_client=_judge_client(),
                                 ls_client=client, aevaluate_fn=fake_aevaluate)
    assert code == 0
    assert seen["prefix"] == "rag-p0-smoke"
    assert set(client.datasets) == {"fincopilot-rag-golden-v1-smoke"}
    (json_path,) = answers_env["out"].glob("answers-*.json")
    (md_path,) = answers_env["out"].glob("answers-*.md")
    assert json_path.name.startswith("answers-smoke-") and md_path.stem == json_path.stem
    out = json.loads(json_path.read_text(encoding="utf-8"))
    assert out["config"]["smoke"] is True
    assert out["langsmith"]["dataset"] == "fincopilot-rag-golden-v1-smoke"
    assert "(smoke)" in md_path.read_text(encoding="utf-8").splitlines()[0]


async def test_smoke_no_langsmith_writes_smoke_files(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network
):
    args = run_answers.parse_args([
        "--smoke", "--no-langsmith", "--golden", str(answers_env["golden_path"]),
        "--manifest", str(answers_env["manifest_path"]), "--out", str(answers_env["out"]),
    ])
    assert await run_answers.run(args, session_factory=session_factory, judge_client=_judge_client()) == 0
    (json_path,) = answers_env["out"].glob("answers-smoke-*.json")
    assert json.loads(json_path.read_text(encoding="utf-8"))["config"]["smoke"] is True


# ── --model / --judge-model apply to settings during the run (spec D1, A16) ──

async def test_model_args_set_settings_for_the_run_only(monkeypatch):
    from app.config import settings

    seen = {}

    async def fake_run(args, **kwargs):
        seen["models"] = (settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL)
        return 0

    monkeypatch.setattr(run_answers, "_run", fake_run)
    before = (settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL)
    args = run_answers.parse_args(["--model", "gpt-5.4-mini", "--judge-model", "judge-x", "--no-langsmith"])
    assert await run_answers.run(args, session_factory=None) == 0
    assert seen["models"] == ("gpt-5.4-mini", "judge-x")
    assert (settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL) == before


def test_initial_state_model_defaults_to_setting():
    from app.config import settings

    state = run_answers.build_initial_state(query="q", user_id="u", conversation_id="c", available_documents=[])
    assert state["model"] == settings.SYNTHESIZER_MODEL


# ── J-1: --judge external (X14a) ───────────────────────────────────────────

@pytest.fixture
def db_retrieval_tool(monkeypatch, answers_env, session_factory):
    """document_retrieval returning the seeded chunks with their real ids, so export can read them."""
    from sqlalchemy import select

    async def fake(tool_input):
        doc = answers_env["ids"]["doc"]
        async with session_factory() as db:
            rows = (await db.execute(select(DocumentChunk.id, DocumentChunk.content)
                                     .where(DocumentChunk.document_id == doc).order_by(DocumentChunk.chunk_index))).all()
        return DocumentRetrievalOutput(chunks=[
            ChunkResult(chunk_id=cid, document_id=doc, similarity_score=0.9 - i / 10, content=content,
                        metadata={"doc_filename": AAPL_K}, document_filename=AAPL_K, document_type="10-K")
            for i, (cid, content) in enumerate(rows)])

    monkeypatch.setitem(TOOL_REGISTRY, "document_retrieval", fake)


async def test_judge_external_makes_no_judge_call_and_exports_the_input(
    session_factory, answers_env, agent_llm, db_retrieval_tool, no_network, monkeypatch
):
    from evals import evaluators

    for name in ("faithfulness", "abstention", "_judge"):
        monkeypatch.setattr(evaluators, name, AsyncMock(side_effect=AssertionError("no judge call")))
    with patch("openai.AsyncOpenAI", side_effect=AssertionError("no judge client")) as ctor:
        code = await run_answers.run(_args(answers_env, "--judge", "external"), session_factory=session_factory)
    assert code == 0
    ctor.assert_not_called()
    out = _result(answers_env)
    assert out["config"]["judge"] == "external:pending" and out["config"]["judge_model"] is None
    for e in out["examples"]:
        assert (e["scores"]["faithfulness"], e["scores"]["abstention_correct"], e["abstained"]) == (None, None, None)
        assert e["judge_raw"] == {"faithfulness": None, "abstention": None} and e["judge_errors"] == {}
    assert out["examples"][0]["scores"]["figure_match"] == 1  # computed locally, never judged
    assert out["summary"]["faithfulness_mean"] is None and out["summary"]["correct_abstention_rate"] is None

    (path,) = answers_env["out"].glob("answers-*-judge-input.jsonl")
    text = path.read_text(encoding="utf-8")
    lines = [json.loads(line) for line in text.splitlines()]
    assert [line["id"] for line in lines] == ["q001", "q002", "q003"]  # one per non-errored example
    q1, _, q3 = lines
    assert set(q1) == {"id", "question", "answerable", "answer", "chunks", "rubric_id", "rubrics",
                       "faithfulness_applies"}
    assert (q1["question"], q1["answer"], q1["rubric_id"]) == (GOLDEN_3[0]["question"], ANSWER, "rag-judge-v1")
    assert q1["chunks"] == f"[1] [Source: {AAPL_K}] {SALES_QUOTE}\n\n[2] [Source: {AAPL_K}] Filler text."
    assert q1["rubrics"] == ["faithfulness", "abstention"] and q3["rubrics"] == ["abstention"]
    assert (q1["faithfulness_applies"], q3["faithfulness_applies"]) == (True, False)  # A37
    assert settings.OPENAI_API_KEY not in text


async def test_judge_internal_is_the_default_and_recorded(session_factory, answers_env, agent_llm, retrieval_tool,
                                                          no_network):
    assert run_answers.parse_args([]).judge == "internal"
    await run_answers.run(_args(answers_env), session_factory=session_factory, judge_client=_judge_client())
    out = _result(answers_env)
    assert out["config"]["judge"] == "internal" and out["config"]["judge_model"] == settings.JUDGE_MODEL
    assert not list(answers_env["out"].glob("*-judge-input.jsonl"))


# ── Agent v2 R47-R48: executed queries, per-example and summary fields (T26) ──

def _call(query, variant_kind="original", target=0, *, relaxed=False, error=None, ticker=None, doc_ids=None):
    """One executor trace entry as R21 shapes it."""
    return {"step_key": "step_0", "target": target, "variant_kind": variant_kind, "query": query,
            "doc_ids": doc_ids, "filters": {"ticker": ticker, "doc_type": None, "fiscal_year": None},
            "filters_relaxed": relaxed, "top_k": 5, "chunk_ids": [], "error": error}


def test_trace_bearing_state_records_each_executed_call():
    doc = uuid.uuid4()
    final = _final_with_tools(_env("document_retrieval", "ok"))
    final["plan"] = [{"tool_name": "document_retrieval", "input": {"query": "plan query"}}]
    final["retrieval_trace"] = [
        _call("apple sales", ticker="AAPL", doc_ids=[doc]),
        _call("apple net sales 2024", "keyword"),
        _call("msft cloud", "entity", 1, ticker="MSFT", error="boom"),
        _call("msft cloud", "entity", 1, relaxed=True),
    ]
    final["grounding"] = {"mode": "observe", "ok": True}
    record = run_answers.build_record(GOLDEN_3[0], final, {}, None, 1.0)
    assert record["retrieval_queries"] == [
        {"query": "apple sales", "doc_ids": [str(doc)], "filters": {"ticker": "AAPL", "doc_type": None,
                                                                   "fiscal_year": None},
         "variant_kind": "original", "target": 0},
        {"query": "apple net sales 2024", "doc_ids": None, "filters": {"ticker": None, "doc_type": None,
                                                                      "fiscal_year": None},
         "variant_kind": "keyword", "target": 0},
        {"query": "msft cloud", "doc_ids": None, "filters": {"ticker": "MSFT", "doc_type": None, "fiscal_year": None},
         "variant_kind": "entity", "target": 1},
        {"query": "msft cloud", "doc_ids": None, "filters": {"ticker": None, "doc_type": None, "fiscal_year": None},
         "variant_kind": "entity", "target": 1},
    ]
    assert record["filters_used"] is True
    assert (record["retrieval_calls"], record["filters_relaxed_calls"]) == (4, 1)
    assert record["grounding"] == {"mode": "observe", "ok": True} and record["understanding_failed"] == 0


def test_without_a_trace_the_plan_and_ok_retrieval_tools_are_recorded():
    final = _final_with_tools(_env("document_retrieval", "ok"), _env("document_retrieval", "error", "bad"),
                              _env("financial_data", "ok"))
    final["plan"] = [{"tool_name": "document_retrieval", "input": {"query": "plan query", "ticker": "AAPL"}}]
    record = run_answers.build_record(GOLDEN_3[0], final, {}, None, 1.0)
    assert record["retrieval_queries"] == [{"query": "plan query", "doc_ids": None,
                                            "filters": {"ticker": "AAPL", "doc_type": None, "fiscal_year": None}}]
    assert (record["retrieval_calls"], record["filters_relaxed_calls"], record["grounding"]) == (1, 0, None)
    assert run_answers.build_record(GOLDEN_3[0], {}, {}, "boom", 1.0)["retrieval_calls"] == 0


def _graded(mode="observe", *, claims=2, uncited=0, checked=4, ungrounded=0, oor=(), abstained=False, draft_ok=True):
    return {"mode": mode, "ok": draft_ok, "claim_sentences": claims, "uncited": uncited, "numbers_checked": checked,
            "ungrounded": {"count": ungrounded, "raw": []}, "out_of_range": list(oor),
            "abstained_heuristic": abstained, "draft_ok": draft_ok}


def test_summarise_phase3_fields_over_answerable_non_errored_examples():
    rows = [
        {**_example(1, "figure_text"), "classification": "simple", "latency_ms": 100.0, "retrieval_calls": 2,
         "filters_relaxed_calls": 1, "understanding_failed": 1,
         "grounding": _graded("enforce", uncited=1, ungrounded=1, oor=[7], draft_ok=False)},
        {**_example(2, "figure_text"), "classification": "complex", "latency_ms": 300.0, "retrieval_calls": 4,
         "grounding": _graded("enforce", claims=2, checked=4)},
        {**_example(3, "narrative"), "classification": "simple", "latency_ms": 200.0, "retrieval_calls": 0,
         "grounding": {"mode": "observe", "check_error": "ValueError"}},  # not a report: skipped
        {**_example(4, "narrative"), "classification": None, "latency_ms": 50.0, "retrieval_calls": 1,
         "grounding": _graded(abstained=True, claims=0, checked=0)},
        {**_example(5, "figure_text", error="boom"), "classification": "simple", "latency_ms": 9000.0,
         "retrieval_calls": 8, "understanding_failed": 3, "grounding": _graded(uncited=2)},  # errored: excluded
        {**_example(6, "unanswerable", answerable=False), "classification": "simple", "latency_ms": 9000.0,
         "retrieval_calls": 8, "filters_relaxed_calls": 2, "grounding": _graded(uncited=2)},  # unanswerable
    ]
    s = run_answers.summarise(rows)
    assert s["classification_counts"] == {"figure_text": {"complex": 1, "simple": 1},
                                          "narrative": {"none": 1, "simple": 1}}
    assert s["uncited_claim_rate"] == 0.25 and s["ungrounded_figure_rate"] == 0.125
    assert s["out_of_range_rate"] == pytest.approx(1 / 3) and s["abstained_heuristic_rate"] == pytest.approx(1 / 3)
    assert s["repair_rate"] == 0.5  # enforce examples whose draft failed
    assert (s["retrieval_calls_mean"], s["retrieval_calls_max"]) == (1.75, 4)
    assert (s["filters_relaxed_count"], s["understanding_failed_count"]) == (1, 1)
    assert (s["latency_ms_p50"], s["latency_ms_p95"]) == (100.0, 300.0)


def test_summarise_phase3_fields_are_null_without_data():
    s = run_answers.summarise([_example(1)])  # a schema-2-shaped example: no Phase 3 keys
    assert all(s[k] is None for k in ("uncited_claim_rate", "ungrounded_figure_rate", "out_of_range_rate",
                                      "repair_rate", "abstained_heuristic_rate", "retrieval_calls_mean",
                                      "retrieval_calls_max", "latency_ms_p50", "latency_ms_p95"))
    assert (s["filters_relaxed_count"], s["understanding_failed_count"]) == (0, 0)
    assert s["classification_counts"] == {"narrative": {"none": 1}}


class _UnderstandingGraph:
    """Calls the rewriter through the module, as the executor does; one failure per question."""

    async def ainvoke(self, state, config=None):
        from app.agent import query_understanding

        for question in (state["query"], "failed:" + state["query"]):
            await query_understanding.understand(question, question, None)
        return {"final_output": "", "plan": []}


async def test_watch_understanding_counts_failures_per_question_and_restores(monkeypatch):
    from app.agent import query_understanding

    async def fake(question, search_text, available_documents):
        await asyncio.sleep(0)
        return query_understanding.Understanding(failed=question.startswith("failed:"))

    monkeypatch.setattr(query_understanding, "understand", fake)
    ctx = run_answers.RunContext(user_id="u", conversation_id="c", available_documents=[], model="m",
                                 judge_model="j", graph=_UnderstandingGraph())
    with run_answers.watch_understanding():
        assert query_understanding.understand is not fake
        records = await asyncio.gather(*(run_answers.run_agent(q, ctx) for q in GOLDEN_3))
    assert [r["understanding_failed"] for r, _ in records] == [1, 1, 1]
    assert query_understanding.understand is fake
    record, _ = await run_answers.run_agent(GOLDEN_3[0], ctx)  # not watched: nothing counted
    assert record["understanding_failed"] == 0


# ── Agent v2 R49: --rewrite-cache (T26) ──────────────────────────────────────

REPLY_A = json.dumps({"keyword_queries": ["apple net sales"]})
REPLY_B = json.dumps({"keyword_queries": ["microsoft cloud revenue"]})


def test_rewrite_cache_flag_parses():
    assert run_answers.parse_args([]).rewrite_cache is None
    assert run_answers.parse_args(["--rewrite-cache", "evals/results/rw.json"]).rewrite_cache == Path(
        "evals/results/rw.json")


async def test_rewrite_cache_loads_hits_writes_and_records_the_sha(tmp_path):
    import hashlib

    from app.agent import query_understanding
    from app.services.llm_params import chat_params

    path = tmp_path / "rw.json"
    key_a = query_understanding.cache_key("Question A?", "search a", [])
    path.write_text(json.dumps({key_a: REPLY_A}), encoding="utf-8")
    loaded_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    create = AsyncMock(return_value=_completion(REPLY_B))
    with patch("app.agent.query_understanding.openai_client") as client:
        client.chat.completions.create = create
        with run_answers.rewrite_cache_mode(path) as record:
            assert query_understanding._cache == {key_a: REPLY_A}
            hit = await query_understanding.understand("Question A?", "search a", [])
            assert create.await_count == 0 and hit.keyword_queries == ("apple net sales",)
            miss = await query_understanding.understand("Question B?", "search b", [])
    assert query_understanding._cache is None
    assert miss.keyword_queries == ("microsoft cloud revenue",)
    assert create.await_count == 1 and create.await_args.kwargs == {
        **chat_params("rewriter"),
        "messages": [{"role": "system", "content": query_understanding._SYSTEM_PROMPT_REWRITER},
                     {"role": "user", "content": query_understanding.build_user_message("Question B?", "search b", [])}],
        "response_format": {"type": "json_object"},
    }
    key_b = query_understanding.cache_key("Question B?", "search b", [])
    assert json.loads(path.read_text(encoding="utf-8")) == {key_a: REPLY_A, key_b: REPLY_B}
    assert record == {"path": path.as_posix(), "sha256_loaded": loaded_sha, "entries_loaded": 1,
                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "entries": 2}
    assert not (tmp_path / "rw.json.tmp").exists()


@pytest.mark.parametrize("text", ["not json", "[1, 2]", '{"k": 3}'])
def test_corrupt_rewrite_cache_exits_2(tmp_path, text):
    path = tmp_path / "rw.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        with run_answers.rewrite_cache_mode(path):
            pass
    assert exc.value.code == 2 and path.read_text(encoding="utf-8") == text


async def test_run_records_the_rewrite_cache_file(
    session_factory, answers_env, agent_llm, retrieval_tool, no_network, tmp_path
):
    import hashlib

    path = tmp_path / "cache" / "rw.json"
    code = await run_answers.run(_args(answers_env, "--rewrite-cache", str(path)), session_factory=session_factory,
                                 judge_client=_judge_client())
    assert code == 0
    record = _result(answers_env)["config"]["rewrite_cache"]
    assert record == {"path": path.as_posix(), "sha256_loaded": None, "entries_loaded": 0,
                      "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "entries": 0}
