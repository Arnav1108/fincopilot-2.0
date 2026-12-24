"""Both graph paths with QUERY_REWRITE on (spec T15; plan P3-6b), and T28 (plan P3-16a).

The real compiled graph runs with every LLM call mocked (router, tool selector, planner,
rewriter, synthesizer) and a fake retrieval tool: the rewriter is called once per
retrieval step on each path, and its keyword query is what reaches the tool.
"""
from __future__ import annotations

import asyncio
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


# ── T28: mocked end to end through compiled_graph (plan P3-16a) ──────────────

class _Calls:
    """One shared create(): replies by system prompt; records every call's kwargs."""

    def __init__(self, replies: dict[str, str], tokens: list[str]):
        self.replies, self.tokens, self.kwargs = replies, tokens, []

    async def __call__(self, **kwargs):
        self.kwargs.append(kwargs)
        if kwargs.get("stream"):
            return self._stream()
        system = kwargs["messages"][0]["content"]
        if system not in self.replies:
            raise AssertionError(f"unexpected LLM call: {system[:60]!r}")
        return _completion(self.replies[system])

    async def _stream(self):
        for token in self.tokens:
            part = MagicMock()
            part.choices = [MagicMock()]
            part.choices[0].delta.content = token
            yield part

    def system_prompts(self) -> list[str]:
        return [k["messages"][0]["content"] for k in self.kwargs]


async def _run_graph(state, calls, tools, monkeypatch, **flags):
    """Every setting at its code default plus ``flags``; returns (node updates, final state, events)."""
    from app.agent.stream_context import reset_stream_queue, set_stream_queue
    from app.config import Settings

    defaults = Settings(_env_file=None)
    for name in Settings.model_fields:
        monkeypatch.setattr(settings, name, getattr(defaults, name))
    for name, value in flags.items():
        monkeypatch.setattr(settings, name, value)
    # The bound method: AsyncMock awaits a side effect only when it is a coroutine function.
    monkeypatch.setattr(openai_client.chat.completions, "create", AsyncMock(side_effect=calls.__call__))
    queue: asyncio.Queue = asyncio.Queue()
    token = set_stream_queue(queue)
    updates: dict[str, dict] = {}
    try:
        with patch("app.agent.executor.TOOL_REGISTRY", tools):
            async for chunk in compiled_graph.astream(state, stream_mode="updates"):
                updates.update(chunk)
    finally:
        reset_stream_queue(token)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    final = {k: v for update in updates.values() for k, v in (update or {}).items()}
    return {k: json.loads(json.dumps(v, sort_keys=True, default=str)) for k, v in updates.items()}, final, events


async def test_t28a_defaults_reproduce_the_p3_0_trace(monkeypatch):
    from tests.agent.fixtures import _record_agent_v1 as rec

    expected = json.loads(rec.FIXTURE.read_text(encoding="utf-8"))
    query = rec.QUERIES["rag"]
    selection = json.dumps({"tool_name": "document_retrieval", "input": {"query": query}})
    calls = _Calls({router._SYSTEM_PROMPT: "simple", tool_selector._SYSTEM_PROMPT: selection},
                   ["Operating income ", "was 100,000 million ", "[1]."])
    state = {**build_initial_state(query=query, user_id=rec.USER_ID, conversation_id=rec.CONV_ID,
                                   available_documents=rec.DOCS), **rec._state(query)}
    updates, final, _ = await _run_graph(state, calls, rec._tools(), monkeypatch)

    assert list(updates) == ["router_node", "tool_selector_node", "executor_node", "synthesizer_node"]
    assert updates["router_node"] == expected["router"]["result"]
    assert updates["tool_selector_node"] == expected["tool_selector"]["result"]
    assert updates["executor_node"] == expected["executor_one_step"]["result"]
    assert final["final_output"] == expected["synthesizer_rag"]["result"]["final_output"]
    assert "retrieval_trace" not in final and "grounding" not in final
    hashed = [{**k, "messages": [{"role": "system", "content_sha256": rec.sha(k["messages"][0]["content"])},
                                 *k["messages"][1:]]} for k in calls.kwargs[:2]]
    assert hashed == expected["router"]["kwargs"] + expected["tool_selector"]["kwargs"]


ON_ARM = {"QUERY_REWRITE": "multi", "QUERY_ENTITY_SPLIT": "on", "RETRIEVAL_MERGE": "quota", "AGENT_PROMPTS": "v2",
          "SYNTH_PROMPT": "v2", "SYNTH_RETRIEVAL_JSON": "omit", "SOURCES_MATCH_SYNTH": True,
          "GROUNDING_CHECKS": "observe"}
SPLIT_REPLY = {"keyword_queries": ["operating income"],
               "entities": [{"ticker": "WMT", "keyword_queries": ["operating income wmt"]},
                            {"ticker": "AMZN", "keyword_queries": ["operating income amzn"]}]}


async def test_t28b_all_flags_on_cross_company_simple_path(monkeypatch):
    from app.agent import synthesizer

    selection = json.dumps({"tool_name": "document_retrieval", "input": {"query": QUESTION}})
    calls = _Calls({router._SYSTEM_PROMPT: "simple", tool_selector._SYSTEM_PROMPT_V2: selection,
                    query_understanding._SYSTEM_PROMPT_REWRITER: json.dumps(SPLIT_REPLY)},
                   ["Operating income ", "was 100 [1]."])
    tool = FakeRetrieval()
    state = build_initial_state(query=QUESTION, user_id=USER, conversation_id=CONV, available_documents=DOCS)
    updates, final, _ = await _run_graph(state, calls, {"document_retrieval": tool}, monkeypatch, **ON_ARM)

    assert final.get("error") is None and final["classification"] == "simple" and final["rag_used"] is True
    assert sorted({e["target"] for e in final["retrieval_trace"]}) == [0, 1]  # two targets, one per company
    assert {(i.ticker, i.query) for i in tool.inputs} == {
        ("WMT", QUESTION), ("WMT", "operating income wmt"), ("AMZN", QUESTION), ("AMZN", "operating income amzn")}
    tickers = [c["content"].split(":", 1)[0] for c in final["reranked_chunks"]]
    assert sorted(tickers) == ["AMZN"] * 5 + ["WMT"] * 5  # quota merge: 5 + 5
    assert calls.system_prompts()[-1] == synthesizer._SYSTEM_PROMPT_RAG_V2 and calls.kwargs[-1]["stream"] is True
    assert final["grounding"]["mode"] == "observe" and final["grounding"]["n_chunks"] == 10
    assert final["final_output"] == "Operating income was 100 [1]."  # observe never changes the answer


async def test_t28c_enforce_emits_the_repaired_text_once(monkeypatch):
    from app.agent import grounding
    from tests.agent.fixtures import _record_agent_v1 as rec

    query = rec.QUERIES["rag"]
    selection = json.dumps({"tool_name": "document_retrieval", "input": {"query": query}})
    repaired = "Operating income was 100,000 million [1]."
    calls = _Calls({router._SYSTEM_PROMPT: "simple", tool_selector._SYSTEM_PROMPT: selection,
                    grounding._GROUNDING_REPAIR_PROMPT: repaired},
                   ["Operating income ", "was 999 million ", "[1]."])  # 999 is in no excerpt
    state = build_initial_state(query=query, user_id=rec.USER_ID, conversation_id=rec.CONV_ID,
                                available_documents=rec.DOCS)
    _, final, events = await _run_graph(state, calls, rec._tools(), monkeypatch, GROUNDING_CHECKS="enforce")

    assert calls.system_prompts().count(grounding._GROUNDING_REPAIR_PROMPT) == 1
    assert [e["token"] for e in events if e["type"] == "token"] == [repaired]
    assert [e for e in events if e.get("stage") == "checking_sources"] == [
        {"type": "status", "stage": "checking_sources", "message": "Checking sources"}]
    assert final["final_output"] == repaired
    record = final["grounding"]
    assert (record["mode"], record["draft_ok"], record["repaired"], record["ok"], record["annotated"]) == (
        "enforce", False, True, True, False)
