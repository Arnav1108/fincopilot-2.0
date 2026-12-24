"""Synthesizer v2 context and prompt flags (agent-v2 spec R28-R33, R41; plan P3-3, P3-9, P3-11, P3-12)."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import synthesizer
from app.agent.stream_context import reset_stream_queue, set_stream_queue
from app.config import settings
from evals import evaluators, run_answers


def _chunks(n: int) -> list[dict]:
    return [
        {"content": f"Segment {i} operating income was {100 + i},000.", "score": 0.9 - i / 100,
         "metadata": {"chunk_id": f"c{i}", "document_id": "d1", "doc_filename": f"FILE_{i % 2}.htm"}}
        for i in range(n)
    ]


def _client(tokens: list[str] | None = None, replies: list[str] | None = None) -> MagicMock:
    """Streamed calls yield ``tokens``; non-streamed calls return ``replies`` in order."""
    replies = list(replies or [])

    async def stream():
        for tok in tokens or ["answer"]:
            part = MagicMock()
            part.choices = [MagicMock()]
            part.choices[0].delta.content = tok
            yield part

    def create(**kwargs):
        if kwargs.get("stream"):
            return stream()
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.content = reply
        return resp

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    return client


async def _run(state: dict, client: MagicMock | None = None) -> tuple[dict, list[dict], MagicMock]:
    client = client or _client()
    queue: asyncio.Queue = asyncio.Queue()
    token = set_stream_queue(queue)
    try:
        with patch("app.agent.synthesizer.openai_client", client):
            result = await synthesizer.synthesizer_node(state)
    finally:
        reset_stream_queue(token)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return result, events, client


def _state(**overrides) -> dict:
    return {"query": "What was segment operating income?", "reranked_chunks": [], "tool_results": {},
            "conversation_summary": "", "recent_messages": [], "analyst_profile": {}, **overrides}


def _user_message(client: MagicMock, call: int = 0) -> str:
    return client.chat.completions.create.await_args_list[call].kwargs["messages"][1]["content"]


# ── T16: SYNTH_CHUNK_CAP (R28) ────────────────────────────────────────────────

@pytest.mark.parametrize("cap", [3, 10, 12])
async def test_t16_cap_is_shared_with_the_judge_context_and_synth_chunks(cap, monkeypatch):
    monkeypatch.setattr(settings, "SYNTH_CHUNK_CAP", cap)
    chunks = _chunks(14)
    _, _, client = await _run(_state(reranked_chunks=chunks))
    block = _user_message(client).split("Document chunks:\n", 1)[1]
    assert block == evaluators.build_judge_context(chunks)
    assert block.count("[Source: ") == cap
    assert f"[{cap}] [Source: " in block and f"[{cap + 1}] [Source: " not in block
    assert [c["n"] for c in run_answers.synth_chunks(chunks)] == list(range(1, cap + 1))
    assert len(run_answers.synth_chunks(chunks[:2])) == 2


@pytest.mark.parametrize("cap", [3, 10, 12])
def test_t16_retrieval_outcome_reads_the_same_window(cap, monkeypatch):
    monkeypatch.setattr(settings, "SYNTH_CHUNK_CAP", cap)
    chunks = _chunks(14)
    called = [{"tool_name": "document_retrieval", "status": "ok"}]
    inside = [{"answer_quote": chunks[cap - 1]["content"]}]
    outside = [{"answer_quote": chunks[cap]["content"]}]
    assert evaluators.retrieval_outcome(called, chunks, inside) == "retrieval_hit"
    assert evaluators.retrieval_outcome(called, chunks, outside) == "retrieval_miss"


def test_synth_chunk_limit_default_name_is_kept():
    assert evaluators.SYNTH_CHUNK_LIMIT == 10 == type(settings).model_fields["SYNTH_CHUNK_CAP"].default


# ── T17: retrieval JSON, the cut and its log (R29, R30) ───────────────────────

def _envelopes() -> dict:
    return {
        "step_0": {"tool_name": "document_retrieval", "status": "ok", "data": {"chunks": [{"content": "x" * 50}]}},
        "step_1": {"tool_name": "financial_data", "status": "ok", "data": {"ticker": "WMT", "price": 1.5}},
        "step_2": {"tool_name": "web_search", "status": "error", "error": "upstream down"},
    }


async def test_t17_omit_drops_retrieval_json_and_keeps_other_tools(monkeypatch):
    monkeypatch.setattr(settings, "SYNTH_RETRIEVAL_JSON", "omit")
    _, _, client = await _run(_state(reranked_chunks=_chunks(2), tool_results=_envelopes()))
    msg = _user_message(client)
    assert "document_retrieval result:" not in msg
    assert 'financial_data result: {"ticker":"WMT","price":1.5}' in msg
    assert "web_search failed: upstream down" in msg
    assert client.chat.completions.create.await_args.kwargs["messages"][0]["content"] == synthesizer._SYSTEM_PROMPT_RAG


async def test_t17_omit_with_only_retrieval_has_no_tool_results_block(monkeypatch):
    monkeypatch.setattr(settings, "SYNTH_RETRIEVAL_JSON", "omit")
    only = {"step_0": _envelopes()["step_0"]}
    _, _, client = await _run(_state(reranked_chunks=_chunks(2), tool_results=only))
    msg = _user_message(client)
    assert "Tool Results:" not in msg and "Document chunks:\n[1] [Source: " in msg
    assert client.chat.completions.create.await_args.kwargs["messages"][0]["content"] == synthesizer._SYSTEM_PROMPT_RAG


async def test_t17_include_keeps_retrieval_json():
    _, _, client = await _run(_state(reranked_chunks=_chunks(2), tool_results=_envelopes()))
    assert 'document_retrieval result: {"chunks":[{"content":"' in _user_message(client)


@pytest.mark.parametrize("limit", [100, 4000])
async def test_t17_tool_json_cut_and_logged(limit, monkeypatch):
    from structlog.testing import capture_logs

    monkeypatch.setattr(settings, "SYNTH_TOOL_JSON_MAX_CHARS", limit)
    data = {"ticker": "WMT", "rows": ["y" * 30] * 200}
    env = {"step_0": {"tool_name": "financial_data", "status": "ok", "data": data}}
    with capture_logs() as logs:
        _, _, client = await _run(_state(tool_results=env))
    line = next(x for x in _user_message(client).splitlines() if x.startswith("financial_data result: "))
    payload = line.removeprefix("financial_data result: ")
    assert len(payload) == limit + 3 and payload.endswith("...")
    (event,) = [e for e in logs if e["event"] == "synth_tool_json_truncated"]
    assert event["log_level"] == "info" and event["tool"] == "financial_data" and event["limit"] == limit
    assert event["length"] > limit and "WMT" not in str(event)


async def test_t17_short_json_is_not_logged():
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        await _run(_state(tool_results={"step_0": _envelopes()["step_1"]}))
    assert not [e for e in logs if e["event"] == "synth_tool_json_truncated"]


# ── T18: SYNTH_PROMPT (R33) ───────────────────────────────────────────────────

FORBIDDEN_KWARGS = {"temperature", "top_p", "max_tokens", "n", "seed", "stop", "tools"}
OK_TOOL = {"step_0": {"tool_name": "financial_data", "status": "ok", "data": {"ticker": "WMT", "price": 1.0}}}


@pytest.mark.parametrize(("mode", "rag_prompt"), [("v1", synthesizer._SYSTEM_PROMPT_RAG),
                                                  ("v2", synthesizer._SYSTEM_PROMPT_RAG_V2)])
@pytest.mark.parametrize(("path", "state"), [
    ("rag", _state(reranked_chunks=_chunks(2))),
    ("tools", _state(tool_results=OK_TOOL)),
    ("llm_only", _state(query="What is a P/E ratio?")),
])
async def test_t18_synth_prompt_v2_only_on_the_rag_path(monkeypatch, mode, rag_prompt, path, state):
    monkeypatch.setattr(settings, "SYNTH_PROMPT", mode)
    replies = ['{"chart_type": null}'] if path == "tools" else []
    _, _, client = await _run(state, _client(replies=replies))
    streamed = [c.kwargs for c in client.chat.completions.create.await_args_list if c.kwargs.get("stream")]
    (kwargs,) = streamed
    expected = {"rag": rag_prompt, "tools": synthesizer._SYSTEM_PROMPT_TOOLS,
                "llm_only": synthesizer._SYSTEM_PROMPT_LLM_ONLY}[path]
    assert kwargs["messages"][0] == {"role": "system", "content": expected}
    assert set(kwargs) == {"model", "reasoning_effort", "messages", "stream"}
    assert not FORBIDDEN_KWARGS & set(kwargs)


async def test_t18_v2_user_message_is_the_v1_message(monkeypatch):
    state = _state(reranked_chunks=_chunks(3))
    _, _, v1 = await _run(dict(state))
    monkeypatch.setattr(settings, "SYNTH_PROMPT", "v2")
    _, _, v2 = await _run(dict(state))
    assert _user_message(v2) == _user_message(v1)


# ── T22: GROUNDING_CHECKS=observe (R41, R43, R53) ─────────────────────────────

TOKENS = ["Segment 1 operating income was ", "101,000 [2]. ", "Margin was 99% [1]."]


async def test_t22_observe_streams_exactly_as_off_and_records_the_check(monkeypatch):
    from structlog.testing import capture_logs

    state = _state(reranked_chunks=_chunks(3))
    off, off_events, _ = await _run(dict(state), _client(tokens=TOKENS))
    monkeypatch.setattr(settings, "GROUNDING_CHECKS", "observe")
    with capture_logs() as logs:
        on, on_events, _ = await _run(dict(state), _client(tokens=TOKENS))
    assert on_events == off_events and on["final_output"] == off["final_output"] == "".join(TOKENS)
    assert "grounding" not in off
    record = on["grounding"]
    assert (record["mode"], record["ok"], record["n_chunks"], record["numbers_checked"]) == ("observe", False, 3, 3)
    assert record["ungrounded"] == {"count": 1, "raw": ["99%"]} and record["citations"] == [1, 2]
    assert (record["draft_ok"], record["repaired"], record["annotated"], record["repair_error"]) == (
        False, False, False, None)
    assert "operating income" not in str(record) and "Margin" not in str(record)  # no answer text
    (event,) = [e for e in logs if e["event"] == "grounding_checked"]
    assert event["ungrounded"] == 1 and "Margin" not in str(event)


async def test_t22_checker_exception_is_logged_and_swallowed(monkeypatch):
    from structlog.testing import capture_logs

    monkeypatch.setattr(settings, "GROUNDING_CHECKS", "observe")
    monkeypatch.setattr(synthesizer.grounding, "check_answer", MagicMock(side_effect=ValueError("boom")))
    with capture_logs() as logs:
        result, events, _ = await _run(_state(reranked_chunks=_chunks(2)), _client(tokens=TOKENS))
    assert result["final_output"] == "".join(TOKENS)
    assert result["grounding"] == {"mode": "observe", "check_error": "ValueError"}
    assert [e["error_type"] for e in logs if e["event"] == "grounding_check_failed"] == ["ValueError"]
    assert [e["token"] for e in events if e["type"] == "token"] == TOKENS


async def test_t22_observe_skips_answers_without_chunks(monkeypatch):
    monkeypatch.setattr(settings, "GROUNDING_CHECKS", "observe")
    result, _, _ = await _run(_state(tool_results=OK_TOOL), _client(replies=['{"chart_type": null}']))
    assert "grounding" not in result


# ── T23: GROUNDING_CHECKS=enforce (R41, Q2, Q3) ───────────────────────────────

GOOD = ["Segment 1 operating income was ", "101,000 [2]."]


def _token_text(events: list[dict]) -> str:
    return "".join(e["token"] for e in events if e["type"] == "token")


async def _run_enforce(state: dict, client: MagicMock) -> tuple[dict, list[dict], list[int]]:
    """Runs with enforce on; also records how many token events existed when the check ran."""
    queue: asyncio.Queue = asyncio.Queue()
    real_check = synthesizer.grounding.check_answer
    seen_at_check: list[int] = []

    def check(*args, **kwargs):
        seen_at_check.append(sum(e["type"] == "token" for e in list(queue._queue)))
        return real_check(*args, **kwargs)

    token = set_stream_queue(queue)
    try:
        with patch.object(settings, "GROUNDING_CHECKS", "enforce"), \
                patch.object(synthesizer.grounding, "check_answer", side_effect=check), \
                patch("app.agent.synthesizer.openai_client", client):
            result = await synthesizer.synthesizer_node(state)
    finally:
        reset_stream_queue(token)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return result, events, seen_at_check


async def test_t23_pass_emits_status_first_then_one_token_equal_to_final_output():
    result, events, seen = await _run_enforce(_state(reranked_chunks=_chunks(3)), _client(tokens=GOOD))
    assert seen == [0]  # no token before the check
    assert [e["type"] for e in events] == ["node_update", "status", "token"]
    assert events[1] == {"type": "status", "stage": "checking_sources", "message": "Checking sources"}
    assert events[2]["token"] == result["final_output"] == "".join(GOOD)
    record = result["grounding"]
    assert (record["mode"], record["ok"], record["draft_ok"], record["annotated"]) == ("enforce", True, True, False)


async def test_t23_failing_draft_is_annotated_and_stored_as_emitted():
    tokens = GOOD + [" Margin was 99% [1]."]
    result, events, seen = await _run_enforce(_state(reranked_chunks=_chunks(3)), _client(tokens=tokens, replies=[
        RuntimeError("repair unavailable")]))  # a P3-12b repair call, if any, fails here
    assert seen[0] == 0 and [e["type"] for e in events].count("status") == 1
    assert result["final_output"].endswith("Margin was 99% (unverified) [1].")
    assert _token_text(events) == result["final_output"]
    assert result["grounding"]["draft_ok"] is False and result["grounding"]["annotated"] is True


async def test_t23_tool_only_answer_is_not_buffered():
    tokens = ["Price ", "is 101."]
    result, events, seen = await _run_enforce(_state(tool_results=OK_TOOL),
                                              _client(tokens=tokens, replies=['{"chart_type": null}']))
    assert seen == [] and "status" not in [e["type"] for e in events] and "grounding" not in result
    assert [e["token"] for e in events if e["type"] == "token"] == tokens


async def test_t23_checker_exception_keeps_the_draft(monkeypatch):
    monkeypatch.setattr(settings, "GROUNDING_CHECKS", "enforce")
    monkeypatch.setattr(synthesizer.grounding, "check_answer", MagicMock(side_effect=ValueError("boom")))
    result, events, _ = await _run(_state(reranked_chunks=_chunks(2)), _client(tokens=GOOD))
    assert result["final_output"] == _token_text(events) == "".join(GOOD)
    assert result["grounding"] == {"mode": "enforce", "check_error": "ValueError"}


# ── T23: the one repair call (R42, Q12) ──────────────────────────────────────

BAD = GOOD + [" Margin was 99% [1]."]


async def test_t23_failure_makes_exactly_one_repair_call_with_the_r42_message():
    from app.agent import grounding

    state = _state(reranked_chunks=_chunks(3))
    client = _client(tokens=BAD, replies=["Segment 1 operating income was 101,000 [2]."])
    result, events, _ = await _run_enforce(state, client)
    calls = client.chat.completions.create.await_args_list
    assert len(calls) == 2 and not calls[1].kwargs.get("stream")
    kwargs = calls[1].kwargs
    assert set(kwargs) == {"model", "reasoning_effort", "messages"} and not FORBIDDEN_KWARGS & set(kwargs)
    assert kwargs["messages"][0] == {"role": "system", "content": grounding._GROUNDING_REPAIR_PROMPT}
    draft = "".join(BAD)
    excerpts = _user_message(client, 0).split("Document chunks:\n", 1)[1]
    report = grounding.check_answer(draft, state["reranked_chunks"], question=state["query"], cap=10)
    problems = grounding.repair_problems(draft, report, question=state["query"])
    assert problems == ['- the figure "99%" in "Margin was 99% [1]." is not in the cited excerpt(s) [1]']
    assert kwargs["messages"][1] == {"role": "user",
                                     "content": grounding.repair_message(state["query"], excerpts, draft, problems)}
    # repaired-ok: the repair text is emitted and stored, never the draft
    assert result["final_output"] == _token_text(events) == "Segment 1 operating income was 101,000 [2]."
    record = result["grounding"]
    assert (record["draft_ok"], record["repaired"], record["ok"], record["annotated"], record["repair_error"]) == (
        False, True, True, False, None)


async def test_t23_repair_still_failing_is_annotated():
    result, events, _ = await _run_enforce(_state(reranked_chunks=_chunks(3)),
                                           _client(tokens=BAD, replies=["Margin was 98% [1]."]))
    assert result["final_output"] == _token_text(events) == "Margin was 98% (unverified) [1]."
    record = result["grounding"]
    assert (record["repaired"], record["ok"], record["annotated"]) == (True, False, True)


@pytest.mark.parametrize(("reply", "error"), [(RuntimeError("api down"), "RuntimeError"), ("   ", "ValueError")])
async def test_t23_repair_error_falls_back_to_the_annotated_draft(reply, error):
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        result, events, _ = await _run_enforce(_state(reranked_chunks=_chunks(3)), _client(tokens=BAD, replies=[reply]))
    assert result["final_output"] == _token_text(events) == "".join(GOOD) + " Margin was 99% (unverified) [1]."
    record = result["grounding"]
    assert (record["repaired"], record["repair_error"], record["annotated"]) == (False, error, True)
    assert [(e["ok_after"], e["error_type"]) for e in logs if e["event"] == "grounding_repair"] == [(None, error)]
    assert "Margin" not in str([e for e in logs if e["event"].startswith("grounding_")])
