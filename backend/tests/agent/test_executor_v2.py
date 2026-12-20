"""Executor on the agent v2 path (spec R7, R13-R23; plan P3-6; T14)."""
from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent.executor import executor_node
from app.config import settings
from app.schemas.document import ChunkResult
from app.schemas.tools.document_retrieval import DocumentRetrievalOutput

USER = "00000000-0000-4000-8000-000000000001"
CONV = "00000000-0000-4000-8000-000000000002"
DOCS = [{"id": "00000000-0000-4000-8000-0000000000a1", "filename": "WMT_10-K.htm", "doc_type": "10-K", "ticker": "WMT"},
        {"id": "00000000-0000-4000-8000-0000000000b2", "filename": "AMZN_10-K.htm", "doc_type": "10-K", "ticker": "AMZN"}]
QUESTION = "Which had higher operating income, Walmart or Amazon?"


class FakeRetrieval:
    """Returns ``n`` chunks named after the query (and ticker); records every input."""

    def __init__(self, n: int = 10, empty_for: tuple[str, ...] = (), fail_for: tuple[str, ...] = ()):
        self.n, self.empty_for, self.fail_for, self.inputs = n, empty_for, fail_for, []

    async def __call__(self, inp):
        self.inputs.append(inp)
        tag = f"{inp.ticker or '-'}:{inp.query}"
        if any(s in tag for s in self.fail_for):
            raise RuntimeError("Connection error.")
        if any(s in tag for s in self.empty_for):
            return DocumentRetrievalOutput(chunks=[])
        n = min(self.n, inp.top_k)
        return DocumentRetrievalOutput(chunks=[
            ChunkResult(chunk_id=uuid.uuid5(uuid.NAMESPACE_URL, f"{tag}#{i}"), document_id=uuid.UUID(DOCS[0]["id"]),
                        similarity_score=0.9 - i / 100, content=f"{tag} chunk {i}", metadata={})
            for i in range(n)])


def _rewriter(reply: dict | None = None, error: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = json.dumps(reply or {})
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=resp, side_effect=error)
    return client


async def run(plan, reply=None, *, tool=None, error=None, query=QUESTION, **flags):
    tool = tool or FakeRetrieval()
    rewriter = _rewriter(reply, error)
    state = {"query": query, "user_id": USER, "conversation_id": CONV, "plan": plan, "tool_results": {},
             "available_documents": DOCS}
    with patch.multiple(settings, **flags), patch("app.agent.query_understanding.openai_client", rewriter), \
            patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": tool}):
        result = await executor_node(state)
    return result, tool, rewriter


def _step(query="operating income Walmart Amazon", **extra) -> list[dict]:
    return [{"tool_name": "document_retrieval", "input": {"query": query, **extra}}]


KEYWORD = {"keyword_queries": ["operating income statements of income", "operating profit"], "entities": []}
SPLIT = {"keyword_queries": ["operating income"],
         "entities": [{"ticker": "WMT", "keyword_queries": ["operating income wmt"]},
                      {"ticker": "AMZN", "keyword_queries": ["operating income amzn"]}]}


# ── T14 (a) keyword, (b) multi, (c) split ─────────────────────────────────────

async def test_t14a_keyword_calls_the_tool_once_with_the_keyword_query():
    result, tool, rewriter = await run(_step(), KEYWORD, QUERY_REWRITE="keyword")
    assert [i.query for i in tool.inputs] == ["operating income statements of income"]
    assert tool.inputs[0].top_k == 5
    assert rewriter.chat.completions.create.await_count == 1
    assert len(result["reranked_chunks"]) == 5 and result["rag_used"] is True
    assert result["tool_results"]["step_0"]["status"] == "ok"


async def test_t14b_multi_calls_original_and_rewrites_and_fuses():
    result, tool, _ = await run(_step(), KEYWORD, QUERY_REWRITE="multi")
    assert [i.query for i in tool.inputs] == ["operating income Walmart Amazon",
                                              "operating income statements of income", "operating profit"]
    assert {i.top_k for i in tool.inputs} == {10}  # QUERY_VARIANT_DEPTH when fusing
    assert len(result["reranked_chunks"]) == 5  # fused, cut to the step's k
    tops = [c["content"] for c in result["reranked_chunks"][:3]]
    assert tops == ["-:operating income Walmart Amazon chunk 0", "-:operating income statements of income chunk 0",
                    "-:operating profit chunk 0"]
    assert len(result["retrieved_chunks"]) == 30  # every chunk seen


async def test_t14c_split_makes_one_call_per_entity_with_ticker_and_ceil_k():
    result, tool, _ = await run(_step(), SPLIT, QUERY_ENTITY_SPLIT="on", RETRIEVAL_MERGE="quota")
    assert [(i.ticker, i.query, i.top_k) for i in tool.inputs] == [
        ("WMT", "operating income wmt", 5), ("AMZN", "operating income amzn", 5)]
    contents = [c["content"] for c in result["reranked_chunks"]]
    assert [c.split(":")[0] for c in contents] == ["WMT"] * 5 + ["AMZN"] * 5  # 5 + 5, group-major


# ── T14 (e) rewriter failure, (g) AGENT_TOP_K, flags without the rewriter ─────

async def test_t14e_rewriter_failure_keeps_the_original_query():
    result, tool, _ = await run(_step(), error=RuntimeError("api down"), QUERY_REWRITE="multi")
    assert [i.query for i in tool.inputs] == ["operating income Walmart Amazon"]
    assert tool.inputs[0].top_k == 5 and len(result["reranked_chunks"]) == 5


async def test_t14g_agent_top_k_fills_only_a_missing_top_k():
    result, tool, rewriter = await run(_step() + _step("risk factors", top_k=3), AGENT_TOP_K=8)
    assert [i.top_k for i in tool.inputs] == [8, 3]
    assert rewriter.chat.completions.create.await_count == 0  # R7: no QUERY_* flag on
