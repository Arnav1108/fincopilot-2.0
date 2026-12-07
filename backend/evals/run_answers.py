"""Answer eval: run the full agent graph headless over the golden set (spec reqs 60-72).

Run from ``backend/`` as ``python -m evals.run_answers``. Only ``app.config`` may be
imported at module level; every other ``app.*`` import happens after ``bootstrap()``
(spec req 3).
"""
from __future__ import annotations

import contextvars
import uuid
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_MODEL = "gpt-4o"  # matches chat.py's Form default

# ── Tool stubs (spec reqs 62, 62a) ─────────────────────────────────────────

# Stubbed by default. ``news_fetch`` is skipped (and reported) when not registered.
DEFAULT_STUBBED_TOOLS = ("document_finder", "financial_data", "company_comparator", "web_search", "news_fetch")
# ``--live-tools`` re-enables these; ``document_finder`` stays stubbed under every flag
# because it blocks on a human confirmation (audit F11) and would ingest new documents.
LIVE_TOOLS = ("financial_data", "company_comparator", "web_search", "news_fetch")
# Never stubbed.
NEVER_STUBBED_TOOLS = ("portfolio_analysis", "document_retrieval")

# Per-example stub call counts. Each example runs in its own context, and LangGraph's
# node tasks inherit it, so concurrent examples never share a counter.
_stub_calls: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "eval_stub_calls", default=None
)


def stub_tool_names(live_tools: bool) -> tuple[str, ...]:
    """The tools to stub for a run, before checking the registry (spec req 62a)."""
    if live_tools:
        return tuple(name for name in DEFAULT_STUBBED_TOOLS if name not in LIVE_TOOLS)
    return DEFAULT_STUBBED_TOOLS


class StubTool:
    """Stand-in for a registry tool: counts the call and raises ``ToolUpstreamError``.

    No network, Redis or DB access. The executor turns the error into an error
    envelope, as for any failing tool.
    """

    def __init__(self, name: str) -> None:
        self.name = name

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - mirrors BaseTool
        from app.tools.base import ToolUpstreamError

        counts = _stub_calls.get()
        if counts is not None:
            counts[self.name] = counts.get(self.name, 0) + 1
        raise ToolUpstreamError(f"{self.name} unavailable in eval harness")


@dataclass(frozen=True)
class StubInfo:
    live_tools: bool
    stubbed_tools: list[str]  # sorted; the names actually replaced
    not_registered: list[str]  # sorted; stub-set names missing from the registry

    def cli_fields(self) -> dict[str, Any]:
        """The derived fields ``config_snapshot`` reads from ``cli_args`` (plan O4)."""
        return {
            "live_tools": self.live_tools,
            "stubbed_tools": self.stubbed_tools,
            "not_registered": self.not_registered,
        }


@contextmanager
def stub_tools(
    live_tools: bool = False, registry: MutableMapping[str, Any] | None = None
) -> Iterator[StubInfo]:
    """Replace the stub-set entries of ``TOOL_REGISTRY`` for the duration of the block.

    Dict items are replaced in place, because ``executor.py``, ``tool_selector.py`` and
    ``planner.py`` all read the shared dict. The original objects are restored in a
    ``finally`` block, so they come back even when the run raises.
    """
    if registry is None:
        from app.tools import TOOL_REGISTRY

        registry = TOOL_REGISTRY
    wanted = stub_tool_names(live_tools)
    stubbed = sorted(name for name in wanted if name in registry)
    not_registered = sorted(name for name in wanted if name not in registry)
    originals = {name: registry[name] for name in stubbed}
    try:
        for name in stubbed:
            registry[name] = StubTool(name)
        yield StubInfo(live_tools=live_tools, stubbed_tools=stubbed, not_registered=not_registered)
    finally:
        for name, tool in originals.items():
            registry[name] = tool


@contextmanager
def count_stub_calls() -> Iterator[dict[str, int]]:
    """Collect stub calls made in the current context into a fresh dict."""
    counts: dict[str, int] = {}
    token = _stub_calls.set(counts)
    try:
        yield counts
    finally:
        _stub_calls.reset(token)


# ── Headless initial state (spec req 60) ───────────────────────────────────

async def load_available_documents(
    db: "AsyncSession", user_id: uuid.UUID, conversation_id: uuid.UUID
) -> list[dict[str, Any]]:
    """``available_documents`` built with the query and dict shape of ``chat.py:610-631``."""
    from sqlalchemy import select

    from app.models.document import Document, DocumentStatus

    result = await db.execute(
        select(Document)
        .where(
            Document.conversation_id == conversation_id,
            Document.user_id == user_id,
            Document.status == DocumentStatus.ready,
        )
        .order_by(Document.created_at.asc())
        .limit(20)
    )
    return [
        {
            "id": str(d.id),
            "filename": d.filename,
            "doc_type": d.doc_type.value if d.doc_type else "other",
            "ticker": d.ticker,
            "filing_date": d.filing_date.isoformat() if d.filing_date else None,
        }
        for d in result.scalars().all()
    ]


def build_initial_state(
    *,
    query: str,
    user_id: uuid.UUID | str,
    conversation_id: uuid.UUID | str,
    available_documents: list[dict[str, Any]],
    model: str = DEFAULT_MODEL,
) -> dict[str, Any]:
    """An ``AgentState`` with exactly the keys ``chat.py:220-243`` sets.

    Memory fields are empty (no summary, no recent messages, no analyst profile) so
    questions never contaminate each other.
    """
    return {
        "user_id": str(user_id),
        "conversation_id": str(conversation_id),
        "query": query,
        "model": model,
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
        "available_documents": available_documents,
        "portfolio_data": None,
        "chart_data": None,
    }
