"""Both graph paths with QUERY_REWRITE on (spec T15; plan P3-6b).

The real compiled graph runs with every LLM call mocked (router, tool selector, planner,
rewriter, synthesizer) and a fake retrieval tool: the rewriter is called once per
retrieval step on each path, and its keyword query is what reaches the tool.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import planner, query_understanding, router, tool_selector
from app.agent.graph import compiled_graph
from app.config import settings
from app.services.openai_client import openai_client
from evals.run_answers import build_initial_state
from tests.agent.test_executor_v2 import CONV, DOCS, USER, FakeRetrieval

QUESTION = "What was operating income at Walmart and Amazon?"
PLAN = [{"tool_name": "document_retrieval", "input": {"query": "operating income Walmart", "ticker": "WMT"}},
        {"tool_name": "document_retrieval", "input": {"query": "operating income Amazon", "ticker": "AMZN"}}]


def _completion(content: str) -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


async def _stream():
    for token in ("Operating income ", "was 100 [1]."):
        part = MagicMock()
        part.choices = [MagicMock()]
        part.choices[0].delta.content = token
        yield part


def _llm(classification: str, searches: list[str]):
    async def create(**kwargs):
        if kwargs.get("stream"):
            return _stream()
        system = kwargs["messages"][0]["content"]
        if system == router._SYSTEM_PROMPT:
            return _completion(classification)
        if system == planner._SYSTEM_PROMPT:
            return _completion(json.dumps({"steps": PLAN}))
        if system == tool_selector._SYSTEM_PROMPT:
            return _completion(json.dumps({"tool_name": "document_retrieval", "input": {"query": QUESTION}}))
        if system == query_understanding._SYSTEM_PROMPT_REWRITER:
            search = kwargs["messages"][1]["content"].splitlines()[1].removeprefix("Search text: ")
            searches.append(search)
            return _completion(json.dumps({"keyword_queries": [f"kw {search}"], "entities": []}))
        raise AssertionError(f"unexpected LLM call: {system[:60]!r}")

    return create


@pytest.mark.parametrize(("classification", "expected"), [
    ("simple", [(QUESTION, None)]),
    ("complex", [("operating income Walmart", "WMT"), ("operating income Amazon", "AMZN")]),
])
async def test_t15_rewriter_once_per_retrieval_step_and_keyword_query_reaches_the_tool(
    classification, expected, monkeypatch
):
    searches: list[str] = []
    tool = FakeRetrieval()
    monkeypatch.setattr(openai_client.chat.completions, "create", AsyncMock(side_effect=_llm(classification, searches)))
    monkeypatch.setattr(settings, "QUERY_REWRITE", "keyword")
    state = build_initial_state(query=QUESTION, user_id=USER, conversation_id=CONV, available_documents=DOCS)
    with patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": tool}):
        final = await compiled_graph.ainvoke(state)

    assert final.get("error") is None and final["classification"] == classification
    assert searches == [query for query, _ in expected]  # one rewriter call per retrieval step
    assert [(i.query, i.ticker) for i in tool.inputs] == [(f"kw {query}", ticker) for query, ticker in expected]
    assert [e["variant_kind"] for e in final["retrieval_trace"]] == ["keyword"] * len(expected)
    assert final["final_output"] == "Operating income was 100 [1]."
