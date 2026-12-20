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
