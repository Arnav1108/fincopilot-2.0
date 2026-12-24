"""Recorder of the agent v1 parity fixture (agent-v2 plan P3-0; spec R1, T1-T4).

``record()`` runs the router, planner, tool selector, executor and synthesizer with
mocked OpenAI clients, fake tools, fixed UUIDs and every setting at its code default
(``Settings(_env_file=None)``, so a local ``.env`` cannot leak in). The parity test calls
it in-process and compares it with ``agent_v1_parity.json``; ``python -m
tests.agent.fixtures._record_agent_v1`` rewrites that file (run only on the v1 code).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import BaseModel

FIXTURE = Path(__file__).with_name("agent_v1_parity.json")
USER_ID = "00000000-0000-4000-8000-000000000001"
CONV_ID = "00000000-0000-4000-8000-000000000002"
DOC_A = "00000000-0000-4000-8000-0000000000a1"
DOC_B = "00000000-0000-4000-8000-0000000000b2"
DOCS = [
    {"id": DOC_A, "filename": "WMT_10-K_2025.htm", "doc_type": "10-K", "ticker": "WMT", "filing_date": None},
    {"id": DOC_B, "filename": "AMZN_10-K_2025.htm", "doc_type": "10-K", "ticker": "AMZN", "filing_date": None},
]
# No word here flips under the P3-8 word-boundary override (checked by the parity test).
QUERIES = {
    "rag": "What was the operating income reported in the annual filing?",
    "plan": "Compare operating income of Walmart and Amazon",
    "finder": "Fetch the latest 10-K for Walmart",
    "tools": "What is the current share price of Walmart?",
}


class _Data(BaseModel):
    ticker: str
    current_price: float


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _chunk(doc: str, n: int, text: str) -> Any:
    from app.schemas.document import ChunkResult

    return ChunkResult(
        chunk_id=uuid.UUID(f"00000000-0000-4000-9000-{doc[-2:]}{n:010d}"), document_id=uuid.UUID(doc),
        similarity_score=round(0.9 - n / 100, 4), content=text,
        metadata={"doc_filename": DOCS[0 if doc == DOC_A else 1]["filename"], "chunk_index": n},
        document_filename=DOCS[0 if doc == DOC_A else 1]["filename"], document_type="10-K",
    )


async def fake_retrieval(inp: Any) -> Any:
    """Five chunks per call from the first doc_id (DOC_A without one); one shared text."""
    from app.schemas.tools.document_retrieval import DocumentRetrievalOutput

    doc = str(inp.doc_ids[0]) if inp.doc_ids else DOC_A
    texts = [f"Operating income was {100 + i * 7},{i}00 million in {doc[-2:]} part {i}." for i in range(4)]
    texts.append("Amounts are in millions except per share data.")
    return DocumentRetrievalOutput(chunks=[_chunk(doc, i, t) for i, t in enumerate(texts)])


def _client(content: str | None = None, tokens: list[str] | None = None) -> MagicMock:
    async def stream():
        for tok in tokens or []:
            part = MagicMock()
            part.choices = [MagicMock()]
            part.choices[0].delta.content = tok
            yield part

    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=lambda **kw: stream() if kw.get("stream") else resp)
    return client


def _kwargs(client: MagicMock) -> list[dict[str, Any]]:
    out = []
    for call in client.chat.completions.create.await_args_list:
        kw = dict(call.kwargs)
        kw["messages"] = [
            {"role": m["role"], "content_sha256": sha(m["content"])} if m["role"] == "system" else m
            for m in kw["messages"]
        ]
        out.append(kw)
    return out


def _state(query: str, **extra: Any) -> dict[str, Any]:
    return {"query": query, "user_id": USER_ID, "conversation_id": CONV_ID, "conversation_summary": "",
            "recent_messages": [], "analyst_profile": {}, "has_uploaded_documents": True,
            "available_documents": DOCS, "tool_results": {}, "reranked_chunks": [], **extra}


async def _run(node: Any, module: str, state: dict, client: MagicMock, tools: dict | None = None) -> dict:
    from app.agent.stream_context import reset_stream_queue, set_stream_queue

    queue: asyncio.Queue = asyncio.Queue()
    token = set_stream_queue(queue)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch(f"app.agent.{module}.openai_client", client))
            if tools is not None:
                stack.enter_context(patch("app.agent.executor.TOOL_REGISTRY", tools))
            result = await node(state)
    finally:
        reset_stream_queue(token)
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    calls = tools["document_retrieval"].await_args_list if tools else []
    return {"result": result, "events": events, "kwargs": _kwargs(client),
            "retrieval_inputs": [c.args[0].model_dump(mode="json") for c in calls]}


def _tools() -> dict[str, Any]:
    from app.schemas.tools.document_finder import DocumentFinderOutput

    return {
        "document_retrieval": AsyncMock(side_effect=fake_retrieval),
        "financial_data": AsyncMock(return_value=_Data(ticker="WMT", current_price=101.5)),
        "document_finder": AsyncMock(return_value=DocumentFinderOutput(status="ready", chunk_count=5, document_id=DOC_A)),
    }


async def _record() -> dict[str, Any]:
    from app.agent import executor, planner, router, synthesizer, tool_selector

    out: dict[str, Any] = {"prompt_sha256": {
        "router": sha(router._SYSTEM_PROMPT), "planner": sha(planner._SYSTEM_PROMPT),
        "tool_selector": sha(tool_selector._SYSTEM_PROMPT), "rag": sha(synthesizer._SYSTEM_PROMPT_RAG),
        "tools": sha(synthesizer._SYSTEM_PROMPT_TOOLS), "llm_only": sha(synthesizer._SYSTEM_PROMPT_LLM_ONLY),
    }}
    out["router"] = await _run(router.router_node, "router", _state(QUERIES["rag"]), _client("simple"))
    step = '{"tool_name": "document_retrieval", "input": {"query": "operating income", "doc_ids": ["%s"]}}'
    plan = '{"steps": [%s, %s]}' % (step % DOC_A, step % DOC_B)
    out["planner"] = await _run(planner.planner_node, "planner",
                                _state(QUERIES["plan"], classification="complex"), _client(plan))
    sel = '{"tool_name": "document_retrieval", "input": {"query": "%s"}}' % QUERIES["rag"]
    out["tool_selector"] = await _run(tool_selector.tool_selector_node, "tool_selector",
                                      _state(QUERIES["rag"], classification="simple"), _client(sel))
    plans = {
        "one_step": [out["tool_selector"]["result"]["plan"][0]],
        "three_step": out["planner"]["result"]["plan"] + [{"tool_name": "financial_data", "input": {"ticker": "WMT"}}],
        "finder": [{"tool_name": "document_finder", "input": {"ticker": "WMT", "filing_type": "10-K"}}],
    }
    queries = {"one_step": QUERIES["rag"], "three_step": QUERIES["plan"], "finder": QUERIES["finder"]}
    for name, p in plans.items():
        out[f"executor_{name}"] = await _run(executor.executor_node, "synthesizer",
                                             _state(queries[name], plan=p), _client(), _tools())
    three = out["executor_three_step"]["result"]
    retrieval_only = {k: v for k, v in three["tool_results"].items() if v["tool_name"] == "document_retrieval"}
    synth_states = {
        "rag": _state(QUERIES["rag"], tool_results=retrieval_only, reranked_chunks=three["reranked_chunks"]),
        "tools": _state(QUERIES["tools"], tool_results={"step_0": three["tool_results"]["step_2"]}),
        "mixed": _state(QUERIES["plan"], tool_results=three["tool_results"], reranked_chunks=three["reranked_chunks"]),
    }
    for name, st in synth_states.items():
        out[f"synthesizer_{name}"] = await _run(synthesizer.synthesizer_node, "synthesizer", st,
                                                _client(tokens=["Operating income ", "was 100,000 million ", "[1]."]))
    return json.loads(json.dumps(out, sort_keys=True, default=str))


def record() -> dict[str, Any]:
    """The parity record, with every setting at its code default."""
    from app.config import Settings, settings

    defaults = Settings(_env_file=None)
    with patch.multiple(settings, **{name: getattr(defaults, name) for name in Settings.model_fields}):
        return asyncio.run(_record())


def dumps(data: dict[str, Any]) -> str:
    lines = [f"{json.dumps(k)}: {json.dumps(v, sort_keys=True)}" for k, v in sorted(data.items())]
    return "{\n" + ",\n".join(lines) + "\n}\n"


if __name__ == "__main__":
    FIXTURE.write_text(dumps(record()), encoding="utf-8")
    print(f"wrote {FIXTURE}")
