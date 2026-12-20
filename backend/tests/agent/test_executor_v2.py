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


async def run(plan, reply=None, *, tool=None, error=None, query=QUESTION, extra_tools=None, **flags):
    tool = tool or FakeRetrieval()
    rewriter = _rewriter(reply, error)
    state = {"query": query, "user_id": USER, "conversation_id": CONV, "plan": plan, "tool_results": {},
             "available_documents": DOCS}
    with patch.multiple(settings, **flags), patch("app.agent.query_understanding.openai_client", rewriter), \
            patch("app.agent.executor.TOOL_REGISTRY", {"document_retrieval": tool, **(extra_tools or {})}):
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


# ── More flag cases (plan P3-6a2) ─────────────────────────────────────────────

async def test_t14c_split_with_concat_concatenates_both_groups():
    result, tool, _ = await run(_step(), SPLIT, QUERY_ENTITY_SPLIT="on")
    assert len(tool.inputs) == 2 and len(result["reranked_chunks"]) == 10


async def test_agent_top_k_does_not_reach_a_selector_shaped_step():
    # The selector stores its validated input, so a simple-path step always carries top_k (5).
    _, tool, _ = await run(_step(top_k=5, ticker=None, doc_ids=None), AGENT_TOP_K=8)
    assert tool.inputs[0].top_k == 5


async def test_quota_only_makes_no_rewriter_call():
    result, tool, rewriter = await run(_step(ticker="WMT") + _step(ticker="AMZN"), RETRIEVAL_MERGE="quota",
                                       SYNTH_CHUNK_CAP=6)
    assert rewriter.chat.completions.create.await_count == 0
    assert [c["content"].split(":")[0] for c in result["reranked_chunks"]] == ["WMT"] * 3 + ["AMZN"] * 3


async def test_failed_calls_give_an_error_envelope_only_when_all_fail():
    tool = FakeRetrieval(fail_for=("profit",))
    result, _, _ = await run(_step(), KEYWORD, tool=tool, QUERY_REWRITE="multi")
    assert result["tool_results"]["step_0"]["status"] == "ok" and len(result["reranked_chunks"]) == 5
    tool = FakeRetrieval(fail_for=(":",))
    result, _, _ = await run(_step(), KEYWORD, tool=tool, QUERY_REWRITE="multi")
    assert result["tool_results"]["step_0"] == {"tool_name": "document_retrieval", "status": "error",
                                                "error": "Connection error."}
    assert result["rag_used"] is False


async def test_budget_is_shared_across_steps():
    plan = _step() + _step("risk factors")
    _, tool, _ = await run(plan, KEYWORD, QUERY_REWRITE="multi", RETRIEVAL_CALLS_MAX=4)
    assert len(tool.inputs) == 4  # 3 calls fit step 0 (budget 4); step 1 keeps one call


# ── T14 (f) the trace and the R53 events ──────────────────────────────────────

TRACE_KEYS = {"step_key", "target", "variant_kind", "query", "doc_ids", "filters", "filters_relaxed", "top_k",
              "chunk_ids", "error"}


async def test_t14f_trace_has_the_r21_keys_one_entry_per_call():
    result, tool, _ = await run(_step(), SPLIT, QUERY_REWRITE="multi", QUERY_ENTITY_SPLIT="on")
    trace = result["retrieval_trace"]
    assert len(trace) == len(tool.inputs) == 4 and all(set(e) == TRACE_KEYS for e in trace)
    assert [(e["target"], e["variant_kind"], e["query"]) for e in trace] == [
        (0, "original", "operating income Walmart Amazon"), (0, "entity", "operating income wmt"),
        (1, "original", "operating income Walmart Amazon"), (1, "entity", "operating income amzn")]
    assert trace[1]["filters"] == {"ticker": "WMT", "doc_type": None, "fiscal_year": None}
    assert trace[1]["top_k"] == 10 and trace[1]["filters_relaxed"] is False and trace[1]["error"] is None
    assert trace[1]["chunk_ids"] == [str(c.chunk_id) for c in (await tool(tool.inputs[1])).chunks]
    json.dumps(trace)  # plain JSON (state contract)


async def test_t14f_trace_records_a_failed_call_and_the_original_after_a_rewriter_failure():
    result, _, _ = await run(_step(), error=RuntimeError("x"), tool=FakeRetrieval(fail_for=("-:",)),
                             QUERY_REWRITE="keyword")
    (entry,) = result["retrieval_trace"]
    assert (entry["variant_kind"], entry["error"], entry["chunk_ids"]) == ("original", "Connection error.", [])


async def test_t14f_trace_absent_at_defaults():
    result, tool, rewriter = await run(_step(), QUERY_REWRITE="off")  # the default, set explicitly
    assert "retrieval_trace" not in result and set(result) == {"tool_results", "retrieved_chunks",
                                                               "reranked_chunks", "rag_used"}
    assert rewriter.chat.completions.create.await_count == 0 and len(tool.inputs) == 1


async def test_r53_events_carry_metadata_only():
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        await run(_step() + _step("risk factors"), SPLIT, QUERY_REWRITE="multi", QUERY_ENTITY_SPLIT="on",
                  RETRIEVAL_MERGE="quota", RETRIEVAL_CALLS_MAX=5)
    by_event = {e["event"]: e for e in logs}
    assert {k: by_event["retrieval_variants"][k] for k in ("target_count", "variant_count")} == {
        "target_count": 2, "variant_count": 2}  # the last step: budget left 1, each target keeps one
    assert by_event["retrieval_budget_exceeded"]["exceeded"] is True
    merge = by_event["retrieval_merge"]
    assert (merge["mode"], merge["groups"], merge["quota"]) == ("quota", 4, [3, 3, 2, 2])
    text = str([e for e in logs if e["event"].startswith("retrieval_")])
    assert "operating" not in text and "risk" not in text


# ── T14 (d) filter relaxation (R15), (h) the finder follow-up (R22) ───────────

ONE = {"keyword_queries": ["operating income"], "entities": [{"ticker": "WMT", "fiscal_year": 2025}]}


async def test_t14d_empty_filtered_target_repeats_once_without_the_derived_filters():
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        result, tool, _ = await run(_step(), ONE, tool=FakeRetrieval(empty_for=("WMT:",)), QUERY_REWRITE="keyword",
                                    QUERY_ENTITY_SPLIT="on")
    assert [(i.ticker, i.fiscal_year, i.query) for i in tool.inputs] == [
        ("WMT", 2025, "operating income"), (None, None, "operating income")]
    first, retry = result["retrieval_trace"]
    assert (first["filters_relaxed"], first["chunk_ids"]) == (False, [])
    assert retry["filters_relaxed"] is True
    assert retry["filters"] == {"ticker": None, "doc_type": None, "fiscal_year": None}
    assert len(result["reranked_chunks"]) == 5
    relaxed = [e for e in logs if e["event"] == "filter_relaxed"]
    assert [e["dropped_keys"] for e in relaxed] == [["ticker", "fiscal_year"]]


async def test_t14d_relaxation_counts_against_the_budget():
    result, tool, _ = await run(_step(), ONE, tool=FakeRetrieval(empty_for=("WMT:",)), QUERY_REWRITE="keyword",
                                QUERY_ENTITY_SPLIT="on", RETRIEVAL_CALLS_MAX=1)
    assert len(tool.inputs) == 1 and result["reranked_chunks"] == []
    assert [e["filters_relaxed"] for e in result["retrieval_trace"]] == [False]


@pytest.mark.parametrize("step", [{"ticker": "WMT"}, {}])
async def test_t14d_no_relaxation_without_derived_filters(step):
    # A step's own ticker is never dropped, and an unfiltered target has nothing to relax.
    result, tool, _ = await run(_step(**step), KEYWORD, tool=FakeRetrieval(n=0), QUERY_REWRITE="keyword")
    assert len(tool.inputs) == 1 and [e["filters_relaxed"] for e in result["retrieval_trace"]] == [False]


FINDER_PLAN = [{"tool_name": "document_finder", "input": {"ticker": "WMT", "filing_type": "10-K"}}]


def _finder():
    from app.schemas.tools.document_finder import DocumentFinderOutput

    return {"document_finder": AsyncMock(return_value=DocumentFinderOutput(status="ready", chunk_count=5,
                                                                           document_id=DOCS[0]["id"]))}


async def test_t14h_finder_follow_up_goes_through_understanding():
    result, tool, rewriter = await run(FINDER_PLAN, KEYWORD, extra_tools=_finder(), QUERY_REWRITE="keyword")
    assert rewriter.chat.completions.create.await_count == 1
    assert [(i.query, i.ticker, i.top_k) for i in tool.inputs] == [("operating income statements of income", None, 5)]
    assert [e["step_key"] for e in result["retrieval_trace"]] == ["step_0_retrieval"]
    assert result["tool_results"]["step_0_retrieval"]["status"] == "ok" and len(result["reranked_chunks"]) == 5


async def test_t14h_finder_follow_up_adds_no_entity_filter():
    _, tool, _ = await run(FINDER_PLAN, SPLIT, extra_tools=_finder(), QUERY_ENTITY_SPLIT="on")
    assert [(i.query, i.ticker) for i in tool.inputs] == [(QUESTION, None)]


async def test_t14h_failed_finder_follow_up_records_no_envelope():
    result, _, _ = await run(FINDER_PLAN, KEYWORD, tool=FakeRetrieval(fail_for=(":",)), extra_tools=_finder(),
                             QUERY_REWRITE="keyword")
    assert set(result["tool_results"]) == {"step_0"} and result["rag_used"] is False
