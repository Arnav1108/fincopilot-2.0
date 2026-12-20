from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app.agent.executor import executor_node
from app.tools import ToolError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_state(**overrides):
    return {
        "query": "What is Apple revenue?",
        "user_id": str(uuid.uuid4()),
        "conversation_id": str(uuid.uuid4()),
        "plan": [],
        "tool_results": {},
        **overrides,
    }


def _ok_result(data: dict | None = None) -> MagicMock:
    """A mock tool return value with model_dump returning a real dict."""
    m = MagicMock()
    m.model_dump.return_value = data or {"ticker": "AAPL", "current_price": 150.0}
    return m


def _retrieval_result(chunks_content: list[str]) -> MagicMock:
    """A mock DocumentRetrievalOutput with .chunks attribute."""
    chunks = []
    for text in chunks_content:
        c = MagicMock()
        c.content = text
        c.metadata = {}
        c.chunk_id = uuid.uuid4()
        c.document_id = uuid.uuid4()
        c.similarity_score = 0.9
        chunks.append(c)
    m = MagicMock()
    m.chunks = chunks
    m.model_dump.return_value = {"chunks": []}
    return m


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

async def test_empty_plan_returns_empty_results():
    result = await executor_node(_make_state(plan=[]))
    assert result["tool_results"] == {}
    assert result["retrieved_chunks"] == []
    assert result["rag_used"] is False


async def test_successful_tool_call():
    plan = [{"tool_name": "financial_data", "input": {"ticker": "AAPL"}}]
    mock_tool = AsyncMock(return_value=_ok_result({"ticker": "AAPL", "current_price": 150.0}))

    with patch("app.agent.executor.TOOL_REGISTRY", {"financial_data": mock_tool}):
        result = await executor_node(_make_state(plan=plan))

    assert "step_0" in result["tool_results"]
    envelope = result["tool_results"]["step_0"]
    assert envelope["status"] == "ok"
    assert envelope["tool_name"] == "financial_data"
    assert isinstance(envelope["data"], dict)


async def test_tool_error_isolated():
    """A ToolError on step_0 must not prevent step_1 from succeeding."""
    plan = [
        {"tool_name": "financial_data", "input": {"ticker": "AAPL"}},
        {"tool_name": "web_search", "input": {"query": "Apple news", "search_type": "news"}},
    ]
    mock_failing = AsyncMock(side_effect=ToolError("upstream failure"))
    mock_ok = AsyncMock(return_value=_ok_result({"results": []}))

    with patch(
        "app.agent.executor.TOOL_REGISTRY",
        {"financial_data": mock_failing, "web_search": mock_ok},
    ):
        result = await executor_node(_make_state(plan=plan))

    assert result["tool_results"]["step_0"]["status"] == "error"
    assert "upstream failure" in result["tool_results"]["step_0"]["error"]
    assert result["tool_results"]["step_1"]["status"] == "ok"


async def test_validation_error_isolated():
    """Invalid input on step_0 (bad ticker pattern) must not prevent step_1."""
    plan = [
        {"tool_name": "financial_data", "input": {"ticker": "aapl lowercase"}},  # fails pattern
        {"tool_name": "web_search", "input": {"query": "Apple news", "search_type": "news"}},
    ]
    mock_web = AsyncMock(return_value=_ok_result({"results": []}))

    with patch(
        "app.agent.executor.TOOL_REGISTRY",
        {"financial_data": AsyncMock(), "web_search": mock_web},
    ):
        result = await executor_node(_make_state(plan=plan))

    assert result["tool_results"]["step_0"]["status"] == "error"
    assert result["tool_results"]["step_1"]["status"] == "ok"


async def test_generic_exception_isolated():
    """A bare Exception on step_0 must not prevent step_1."""
    plan = [
        {"tool_name": "financial_data", "input": {"ticker": "AAPL"}},
        {"tool_name": "web_search", "input": {"query": "Apple news", "search_type": "news"}},
    ]
    mock_failing = AsyncMock(side_effect=Exception("network timeout"))
    mock_ok = AsyncMock(return_value=_ok_result({"results": []}))

    with patch(
        "app.agent.executor.TOOL_REGISTRY",
        {"financial_data": mock_failing, "web_search": mock_ok},
    ):
        result = await executor_node(_make_state(plan=plan))

    assert result["tool_results"]["step_0"]["status"] == "error"
    assert "network timeout" in result["tool_results"]["step_0"]["error"]
    assert result["tool_results"]["step_1"]["status"] == "ok"


async def test_document_retrieval_chunk_collection():
    """document_retrieval result must be normalised into retrieved_chunks and rag_used=True."""
    plan = [{"tool_name": "document_retrieval", "input": {"query": "revenue"}}]
    mock_retrieval = AsyncMock(return_value=_retrieval_result(["Apple revenue was 100B"]))

    with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": mock_retrieval}):
        result = await executor_node(_make_state(plan=plan))

    assert result["rag_used"] is True
    assert len(result["retrieved_chunks"]) == 1
    assert result["retrieved_chunks"][0]["content"] == "Apple revenue was 100B"


async def test_document_retrieval_runs_first():
    """document_retrieval must run before other tools regardless of plan order."""
    call_order: list[str] = []

    plan = [
        {"tool_name": "web_search", "input": {"query": "Apple news", "search_type": "news"}},
        {"tool_name": "document_retrieval", "input": {"query": "revenue"}},
    ]

    async def mock_retrieval(inp):
        call_order.append("document_retrieval")
        return _retrieval_result([])

    async def mock_web(inp):
        call_order.append("web_search")
        return _ok_result({"results": []})

    # model_dump must be available on the web result
    mock_web_tool = AsyncMock(side_effect=mock_web)
    mock_web_tool.return_value = _ok_result({"results": []})

    with patch(
        "app.agent.executor.TOOL_REGISTRY",
        {"document_retrieval": AsyncMock(side_effect=mock_retrieval), "web_search": AsyncMock(side_effect=mock_web)},
    ):
        await executor_node(_make_state(plan=plan))

    assert call_order.index("document_retrieval") < call_order.index("web_search")


# ---------------------------------------------------------------------------
# doc_ids validation tests
# ---------------------------------------------------------------------------

_DOC_A_ID = str(uuid.uuid4())
_DOC_B_ID = str(uuid.uuid4())
_UNKNOWN_ID = str(uuid.uuid4())


def _make_state_with_docs(**overrides):
    return _make_state(
        available_documents=[
            {"id": _DOC_A_ID, "filename": "apple_q2.pdf", "doc_type": "10-Q", "ticker": "AAPL", "filing_date": None},
            {"id": _DOC_B_ID, "filename": "apple_q3.pdf", "doc_type": "10-Q", "ticker": "AAPL", "filing_date": None},
        ],
        **overrides,
    )


async def test_doc_ids_valid_uuid_passes_through():
    """A doc_id present in available_documents is kept and passed to the tool."""
    captured_inputs: list = []

    async def mock_retrieval(inp):
        captured_inputs.append(inp)
        return _retrieval_result(["chunk content"])

    plan = [{"tool_name": "document_retrieval", "input": {"query": "revenue", "doc_ids": [_DOC_A_ID]}}]
    with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": AsyncMock(side_effect=mock_retrieval)}):
        await executor_node(_make_state_with_docs(plan=plan))

    assert len(captured_inputs) == 1
    assert captured_inputs[0].doc_ids is not None
    assert len(captured_inputs[0].doc_ids) == 1


async def test_doc_ids_invalid_uuid_dropped():
    """A doc_id NOT in available_documents is dropped; tool is called with doc_ids=None."""
    captured_inputs: list = []

    async def mock_retrieval(inp):
        captured_inputs.append(inp)
        return _retrieval_result(["chunk content"])

    plan = [{"tool_name": "document_retrieval", "input": {"query": "revenue", "doc_ids": [_UNKNOWN_ID]}}]
    with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": AsyncMock(side_effect=mock_retrieval)}):
        await executor_node(_make_state_with_docs(plan=plan))

    assert len(captured_inputs) == 1
    assert captured_inputs[0].doc_ids is None  # all dropped → None → full retrieval


async def test_doc_ids_all_dropped_falls_back_to_full_retrieval():
    """When all doc_ids are invalid, the tool is called with doc_ids=None."""
    captured_inputs: list = []

    async def mock_retrieval(inp):
        captured_inputs.append(inp)
        return _retrieval_result([])

    plan = [{"tool_name": "document_retrieval", "input": {"query": "revenue", "doc_ids": [_UNKNOWN_ID]}}]
    with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": AsyncMock(side_effect=mock_retrieval)}):
        await executor_node(_make_state_with_docs(plan=plan))

    assert captured_inputs[0].doc_ids is None


async def test_doc_ids_empty_targeted_retrieval_no_rag():
    """Zero chunks from a targeted (doc_ids) retrieval leaves rag_used=False."""
    plan = [{"tool_name": "document_retrieval", "input": {"query": "revenue", "doc_ids": [_DOC_A_ID]}}]
    mock_retrieval = AsyncMock(return_value=_retrieval_result([]))  # zero chunks

    with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": mock_retrieval}):
        result = await executor_node(_make_state_with_docs(plan=plan))

    assert result["rag_used"] is False
    assert result["retrieved_chunks"] == []


# ---------------------------------------------------------------------------
# Agent v2 R31 / T17: SOURCES_MATCH_SYNTH
# ---------------------------------------------------------------------------

async def _sources_event(monkeypatch, match: bool, cap: int) -> list:
    import asyncio

    from app.agent.stream_context import reset_stream_queue, set_stream_queue
    from app.config import settings

    monkeypatch.setattr(settings, "SOURCES_MATCH_SYNTH", match)
    monkeypatch.setattr(settings, "SYNTH_CHUNK_CAP", cap)
    plan = [{"tool_name": "document_retrieval", "input": {"query": f"q{i}"}} for i in range(3)]
    tool = AsyncMock(side_effect=[_retrieval_result([f"s{i}c{j}" for j in range(5)]) for i in range(3)])
    queue: asyncio.Queue = asyncio.Queue()
    token = set_stream_queue(queue)
    try:
        with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": tool}):
            result = await executor_node(_make_state(plan=plan))
    finally:
        reset_stream_queue(token)
    events = [queue.get_nowait() for _ in range(queue.qsize())]
    (sources,) = [e for e in events if e["type"] == "sources"]
    assert len(result["reranked_chunks"]) == 15  # state is unchanged either way
    return sources["chunks"]


async def test_sources_default_lists_every_chunk(monkeypatch):
    assert len(await _sources_event(monkeypatch, False, 10)) == 15


async def test_sources_match_synth_lists_the_numbered_chunks(monkeypatch):
    chunks = await _sources_event(monkeypatch, True, 10)
    assert [c["content"] for c in chunks] == [f"s{i}c{j}" for i in range(2) for j in range(5)]
    assert len(await _sources_event(monkeypatch, True, 3)) == 3
