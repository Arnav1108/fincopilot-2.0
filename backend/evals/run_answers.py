"""Answer eval: run the full agent graph headless over the golden set (spec reqs 60-72).

Run from ``backend/`` as ``python -m evals.run_answers``. Only ``app.config`` may be
imported at module level; every other ``app.*`` import happens after ``bootstrap()``
(spec req 3).
"""
from __future__ import annotations

import argparse
import asyncio
import contextvars
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from evals import evaluators
from evals.common import (
    CHUNKER_SETTINGS,
    DEFAULT_MANIFEST_PATH,
    EXIT_FAILURE,
    EXIT_OK,
    PHASE3_SETTINGS,
    SMOKE_MANIFEST_PATH,
    bootstrap,
    check_rerank_config,
    config_snapshot,
    fail,
    load_manifest,
    nearest_rank,
    redact_secrets,
    results_path,
    verify_manifest,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger("evals.run_answers")

DEFAULT_GOLDEN_PATH = Path("evals/golden/v1.jsonl")
SMOKE_GOLDEN_PATH = Path("evals/golden/smoke.jsonl")
DEFAULT_CONCURRENCY = 2
SCHEMA_VERSION = 3  # 2: config.judge (internal | external:pending | external:<label>; plan J-2);
# 3: config records PHASE3_SETTINGS and CHUNKER_SETTINGS (agent v2 R46)
FILTER_KEYS = ("ticker", "doc_type", "fiscal_year")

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


# Per-example count of failed rewriter results (agent v2 R48 understanding_failed_count),
# kept per context like _stub_calls. The trace cannot tell a failure from a reply without a
# keyword query, and R21 fixes its keys, so the harness counts at the call itself.
_understanding_failed: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "eval_understanding_failed", default=None
)


@contextmanager
def watch_understanding() -> Iterator[None]:
    """Wrap ``query_understanding.understand`` for the run; the result is returned unchanged.

    The executor calls it through the module attribute, so the wrapper sees every call.
    """
    from app.agent import query_understanding

    original = query_understanding.understand

    async def counted(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        box = _understanding_failed.get()
        if box is not None and result.failed:
            box["failed"] += 1
        return result

    query_understanding.understand = counted
    try:
        yield
    finally:
        query_understanding.understand = original


# ── --rewrite-cache (agent v2 R49) ─────────────────────────────────────────

def _file_sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def load_rewrite_cache(path: Path) -> dict[str, str]:
    """``{cache_key: raw reply}`` from PATH, or ``{}`` for a new file. A corrupt file exits 2."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        fail(f"rewrite cache {path} is corrupt: {type(exc).__name__}; delete it or pass another path")
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        fail(f"rewrite cache {path} is corrupt: bad entries; delete it or pass another path")
    return data


@contextmanager
def rewrite_cache_mode(path: Path | None) -> Iterator[dict[str, Any] | None]:
    """Install ``query_understanding._cache`` from PATH for the run and write PATH afterwards.

    Yields the ``config.rewrite_cache`` record (None without the flag). The file is written
    with sorted keys, also when the run raises, so the same entries give the same
    ``sha256``; ``sha256_loaded`` is the file as it was read (None for a new file).
    """
    if path is None:
        yield None
        return
    from app.agent import query_understanding

    entries = load_rewrite_cache(path)
    record: dict[str, Any] = {"path": path.as_posix(), "sha256_loaded": _file_sha256(path),
                              "entries_loaded": len(entries), "sha256": None, "entries": None}
    saved = query_understanding._cache
    query_understanding._cache = entries
    try:
        yield record
    finally:
        query_understanding._cache = saved
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(entries, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        record.update(sha256=_file_sha256(path), entries=len(entries))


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
    model: str | None = None,
) -> dict[str, Any]:
    """An ``AgentState`` with exactly the keys ``chat.py:220-243`` sets.

    Memory fields are empty (no summary, no recent messages, no analyst profile) so
    questions never contaminate each other.
    """
    from app.config import settings

    return {
        "user_id": str(user_id),
        "conversation_id": str(conversation_id),
        "query": query,
        "model": model or settings.SYNTHESIZER_MODEL,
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


# ── Golden input ───────────────────────────────────────────────────────────

def load_golden(path: str | Path) -> list[dict[str, Any]]:
    """Read a golden ``.jsonl`` file; exits 2 if it is missing, unreadable or not JSON lines.

    Schema checks belong to ``python -m evals.golden.validate``.
    """
    path = Path(path)
    if not path.is_file():
        fail(f"golden file not found: {path}")
    questions: list[dict[str, Any]] = []
    try:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if line.strip():
                questions.append(json.loads(line))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"golden file unreadable: {path}: {exc}; run python -m evals.golden.validate")
    if not questions:
        fail(f"golden file has no questions: {path}")
    return questions


# ── Per-example record (spec req 63) ───────────────────────────────────────

def retrieval_queries(
    plan: list[dict[str, Any]] | None, trace: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """One ``{query, doc_ids, filters}`` per ``document_retrieval`` plan step, in plan order.

    With the executor's ``retrieval_trace`` (agent v2 R47), one ``{query, doc_ids, filters,
    variant_kind, target}`` per executed call instead, failed and relaxed calls included.
    """
    if trace is not None:
        return [{
            "query": call.get("query"),
            "doc_ids": [str(d) for d in call.get("doc_ids") or []] or None,
            "filters": {key: (call.get("filters") or {}).get(key) for key in FILTER_KEYS},
            "variant_kind": call.get("variant_kind"),
            "target": call.get("target"),
        } for call in trace]
    queries = []
    for step in plan or []:
        if step.get("tool_name") != "document_retrieval":
            continue
        inp = step.get("input") or {}
        doc_ids = [str(d) for d in inp.get("doc_ids") or []]
        queries.append({
            "query": inp.get("query"),
            "doc_ids": doc_ids or None,
            "filters": {key: inp.get(key) for key in FILTER_KEYS},
        })
    return queries


def tools_called(tool_results: dict[str, Any] | None) -> list[dict[str, Any]]:
    """``[{step_key, tool_name, status}]`` from the final ``tool_results``."""
    return [
        {"step_key": key, "tool_name": env.get("tool_name"), "status": env.get("status")}
        for key, env in (tool_results or {}).items()
    ]


# The executor's error envelope keeps only ``str(exc)`` (``app/agent/executor.py``). These
# patterns match the messages of openai's ``APITimeoutError`` ("Request timed out.") and
# ``APIConnectionError`` ("Connection error.") and of httpx timeouts and connection failures.
_NETWORK_ERROR = re.compile(
    r"timed out|timeout|connection error|connecterror|connection (?:refused|reset|aborted)", re.IGNORECASE
)


def network_tool_errors(tool_results: dict[str, Any] | None) -> list[str]:
    """``tool_name@step_key: message`` for each tool call that failed on the network (plan A23).

    A tool that times out or cannot connect did not run; that is an infrastructure
    failure, not the agent choosing to skip retrieval. Stub errors
    (``ToolUpstreamError``: "... unavailable in eval harness") do not match.
    """
    return [
        f"{env.get('tool_name')}@{key}: {env.get('error')}"
        for key, env in (tool_results or {}).items()
        if env.get("status") == "error" and _NETWORK_ERROR.search(str(env.get("error") or ""))
    ]


def synth_chunks(reranked_chunks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """``[{n, chunk_id, document_id, score}]`` for the chunks the synthesizer numbered."""
    out = []
    for n, chunk in enumerate((reranked_chunks or [])[: evaluators.synth_chunk_limit()], start=1):
        meta = chunk.get("metadata") or {}
        out.append({"n": n, "chunk_id": meta.get("chunk_id"), "document_id": meta.get("document_id"),
                    "score": chunk.get("score")})
    return out


def _error_text(error: Any) -> str:
    return redact_secrets(str(error).split("\n", 1)[0][:300])


@dataclass
class RunContext:
    """Everything the per-question target needs; shared by every example of a run."""

    user_id: str
    conversation_id: str
    available_documents: list[dict[str, Any]]
    model: str
    judge_model: str
    graph: Any
    judge_client: Any = None
    judge: str = "internal"  # "external": no judge call; step J fills the judge fields (plan J-1)


async def run_agent(question: dict[str, Any], ctx: RunContext) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the graph headless for one question (spec reqs 60, 61, 63).

    Returns the example record (no chunk content) and the final state. A graph
    exception or a final ``error`` is recorded in ``error``; the run goes on.
    """
    from langchain_core.runnables import RunnableConfig

    state = build_initial_state(
        query=question["question"], user_id=ctx.user_id, conversation_id=ctx.conversation_id,
        available_documents=ctx.available_documents, model=ctx.model,
    )
    started = time.perf_counter()
    final: dict[str, Any] = {}
    error: str | None = None
    understanding = {"failed": 0}
    token = _understanding_failed.set(understanding)
    with count_stub_calls() as counts:
        try:
            final = dict(await ctx.graph.ainvoke(state, config=RunnableConfig(run_id=uuid.uuid4())) or {})
            if final.get("error"):
                error = _error_text(final["error"])
        except Exception as exc:  # noqa: BLE001 - recorded per example (spec edge case)
            error = _error_text(f"{type(exc).__name__}: {exc}")
        finally:
            _understanding_failed.reset(token)
    latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
    return build_record(question, final, counts, error, latency_ms, understanding["failed"]), final


def build_record(
    question: dict[str, Any], final: dict[str, Any], counts: dict[str, int], error: str | None, latency_ms: float,
    understanding_failed: int = 0,
) -> dict[str, Any]:
    """The example record of spec req 63, from a final state (empty when the graph raised).

    A tool call that failed on the network makes the example errored (plan A23), so it is
    excluded from the outcome rates instead of counting as ``routed_away``. An errored
    example has no ``retrieval_outcome``.
    """
    network = network_tool_errors(final.get("tool_results"))
    if error is None and network:
        error = _error_text("tool network error: " + "; ".join(network))
    plan = final.get("plan") or []
    trace = final.get("retrieval_trace")
    queries = retrieval_queries(plan, trace)
    called = tools_called(final.get("tool_results"))
    reranked = final.get("reranked_chunks") or []
    chunks = synth_chunks(reranked)
    final_output = final.get("final_output") or ""
    citations = evaluators.parse_citations(final_output)
    return {
        "id": question["id"],
        "category": question["category"],
        "answerable": question["answerable"],
        "question": question["question"],
        "classification": final.get("classification"),
        "router_override_hit": evaluators.router_override_predicate(question["question"]),
        "plan": plan,
        "retrieval_queries": queries,
        "filters_used": any(v is not None for q in queries for v in q["filters"].values()),
        "tools_called": called,
        "stubbed_tool_calls": dict(sorted(counts.items())),
        "retrieval_outcome": (
            evaluators.retrieval_outcome(called, reranked, question["evidence"])
            if question["answerable"] and error is None
            else None
        ),
        "rag_used": bool(final.get("rag_used")),
        "synth_chunks": chunks,
        "final_output": final_output,
        "citations": citations,
        "citations_out_of_range": evaluators.citations_out_of_range(citations, len(chunks)),
        "error": error,
        "latency_ms": latency_ms,
        # Agent v2 R48. retrieval_calls: the trace length, else the ok document_retrieval calls.
        "grounding": final.get("grounding"),
        "retrieval_calls": len(trace) if trace is not None else sum(
            1 for c in called if c["tool_name"] == "document_retrieval" and c["status"] == "ok"),
        "filters_relaxed_calls": sum(1 for call in trace or [] if call.get("filters_relaxed")),
        "understanding_failed": understanding_failed,
    }


async def score_example(
    record: dict[str, Any], final: dict[str, Any], question: dict[str, Any], ctx: RunContext
) -> dict[str, Any]:
    """Add ``scores``, ``judge_raw``, ``judge_errors`` and ``abstained`` to a record.

    An errored example fails figure match (and recall) when it has key figures, and is
    not judged, so it never enters the faithfulness mean (spec edge case).
    """
    key_figures = question.get("key_figures") or []
    if record["error"]:
        failed = 0 if key_figures else None
        record["scores"] = {
            "figure_match": failed, "figure_recall": None if failed is None else 0.0,
            "faithfulness": None, "abstention_correct": None,
            "citations_out_of_range": record["citations_out_of_range"],
        }
        record.update(judge_raw={"faithfulness": None, "abstention": None}, judge_errors={}, abstained=None)
        return record
    output = record["final_output"]
    if ctx.judge == "external":  # judged outside the harness: judge fields stay null until ingest
        record["scores"] = {
            "figure_match": evaluators.figure_match(output, key_figures, record["rag_used"]),
            "figure_recall": evaluators.figure_recall(output, key_figures),
            "faithfulness": None, "abstention_correct": None,
            "citations_out_of_range": record["citations_out_of_range"],
        }
        record.update(judge_raw={"faithfulness": None, "abstention": None}, judge_errors={}, abstained=None)
        return record
    faith = await evaluators.faithfulness(
        question["question"], output, final.get("reranked_chunks") or [], record["rag_used"],
        answerable=question["answerable"], model=ctx.judge_model, client=ctx.judge_client,
    )
    abst = await evaluators.abstention(
        question["question"], output, question["answerable"], model=ctx.judge_model, client=ctx.judge_client,
    )
    record["scores"] = {
        "figure_match": evaluators.figure_match(output, key_figures, record["rag_used"]),
        "figure_recall": evaluators.figure_recall(output, key_figures),
        "faithfulness": faith["score"],
        "abstention_correct": abst["abstention_correct"],
        "citations_out_of_range": record["citations_out_of_range"],
    }
    record["judge_raw"] = {"faithfulness": faith["raw"], "abstention": abst["raw"]}
    record["judge_errors"] = {
        name: err for name, err in (("faithfulness", faith["judge_error"]), ("abstention", abst["judge_error"])) if err
    }
    record["abstained"] = abst["abstained"]
    return record


async def evaluate_question(question: dict[str, Any], ctx: RunContext) -> dict[str, Any]:
    """The full per-question target: agent run, then the three evaluators."""
    record, final = await run_agent(question, ctx)
    if record["error"]:
        log.error("eval_question_failed", id=record["id"], error=record["error"])
    return await score_example(record, final, question, ctx)


async def run_local(questions: list[dict[str, Any]], ctx: RunContext, concurrency: int) -> list[dict[str, Any]]:
    """``--no-langsmith``: every question in-process under a semaphore (spec req 71)."""
    semaphore = asyncio.Semaphore(concurrency)

    async def one(question: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            return await evaluate_question(question, ctx)

    return list(await asyncio.gather(*(one(q) for q in questions)))


# ── LangSmith dataset and experiment (spec reqs 69, 70) ───────────────────

DATASET_NAME = "fincopilot-rag-golden-v1"
EXPERIMENT_PREFIX = "rag-p0"
SMOKE_DATASET_NAME = "fincopilot-rag-golden-v1-smoke"  # spec req 79d
SMOKE_EXPERIMENT_PREFIX = "rag-p0-smoke"
LS_SCORE_KEYS = ("figure_match", "figure_recall", "faithfulness", "abstention_correct", "citations_out_of_range")


def dataset_example(question: dict[str, Any]) -> dict[str, Any]:
    """One LangSmith example: inputs, outputs and metadata of spec req 69."""
    return {
        "inputs": {"question": question["question"]},
        "outputs": {key: question[key] for key in ("reference_answer", "key_figures", "answerable", "evidence")},
        "metadata": {"id": question["id"], "category": question["category"]},
    }


def upsert_dataset(client: Any, name: str, questions: list[dict[str, Any]]) -> dict[str, int]:
    """Create the dataset if needed, then match examples by ``metadata.id``.

    Missing examples are created; an existing one is updated only when its inputs,
    outputs or metadata differ (spec req 69). Returns how many were created,
    updated and left unchanged.
    """
    if not client.has_dataset(dataset_name=name):
        client.create_dataset(name, description="FinCopilot RAG golden set (evals/golden)")
    existing = {}
    for example in client.list_examples(dataset_name=name):
        qid = (example.metadata or {}).get("id")
        if qid is not None:
            existing.setdefault(qid, example)
    to_create, updated, unchanged = [], 0, 0
    for question in questions:
        wanted = dataset_example(question)
        current = existing.get(question["id"])
        if current is None:
            to_create.append(wanted)
            continue
        current_meta = {k: (current.metadata or {}).get(k) for k in wanted["metadata"]}
        if current.inputs == wanted["inputs"] and current.outputs == wanted["outputs"] and current_meta == wanted["metadata"]:
            unchanged += 1
            continue
        client.update_example(
            current.id, inputs=wanted["inputs"], outputs=wanted["outputs"],
            metadata={**(current.metadata or {}), **wanted["metadata"]},
        )
        updated += 1
    if to_create:
        client.create_examples(dataset_name=name, examples=to_create)
    return {"created": len(to_create), "updated": updated, "unchanged": unchanged}


def _ls_evaluator(key: str) -> Any:
    """A LangSmith evaluator that reads one precomputed score from the target's outputs."""

    def evaluate(outputs: dict[str, Any]) -> dict[str, Any]:
        value = ((outputs or {}).get("scores") or {}).get(key)
        return {"key": key, "score": int(value) if isinstance(value, bool) else value}

    evaluate.__name__ = key
    return evaluate


LS_EVALUATORS = [_ls_evaluator(key) for key in LS_SCORE_KEYS]


async def run_langsmith(
    golden: list[dict[str, Any]], questions: list[dict[str, Any]], ctx: RunContext, *,
    concurrency: int, config: dict[str, Any], client: Any, aevaluate_fn: Any,
    dataset: str = DATASET_NAME, prefix: str = EXPERIMENT_PREFIX,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Upsert the dataset, then run the target through ``aevaluate`` (spec reqs 69, 70).

    The target is the same ``evaluate_question`` the local loop runs; the LangSmith
    evaluators only report its precomputed scores. Returns the records in golden
    order and the ``langsmith`` section of the output.
    """
    counts = await asyncio.to_thread(upsert_dataset, client, dataset, golden)
    print(f"dataset {dataset}: {counts['created']} created, {counts['updated']} updated, "
          f"{counts['unchanged']} unchanged")
    examples = await asyncio.to_thread(lambda: list(client.list_examples(dataset_name=dataset)))
    by_id = {(ex.metadata or {}).get("id"): ex for ex in examples}
    by_question = {q["question"]: q for q in questions}

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        return await evaluate_question(by_question[inputs["question"]], ctx)

    results = await aevaluate_fn(
        target, data=[by_id[q["id"]] for q in questions], evaluators=LS_EVALUATORS,
        experiment_prefix=prefix, max_concurrency=concurrency, metadata=config, client=client,
    )
    records: dict[str, dict[str, Any]] = {}
    async for row in results:
        outputs = getattr(row.get("run"), "outputs", None)
        if isinstance(outputs, dict) and "id" in outputs:
            records[outputs["id"]] = outputs
    out = []
    for question in questions:
        record = records.get(question["id"])
        if record is None:  # the target raised inside LangSmith, or the row is missing
            record = await score_example(
                build_record(question, {}, {}, "no result from LangSmith experiment", 0.0), {}, question, ctx
            )
            log.error("eval_question_failed", id=question["id"], error=record["error"])
        out.append(record)
    info = {"dataset": dataset, "experiment_name": results.experiment_name, "url": results.url}
    return out, info


# ── Summary and output (spec reqs 63a, 72) ─────────────────────────────────

def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _rate(flags: list[bool]) -> float | None:
    return sum(1 for f in flags if f) / len(flags) if flags else None


def summarise(examples: list[dict[str, Any]]) -> dict[str, Any]:
    """Rates, means and counts over a set of examples.

    Errored examples are excluded from every rate and mean (spec req 41), except
    ``figure_match_rate``, where an errored example with key figures counts as a fail.
    Rates over an empty set are ``None``. ``error_count`` and ``error_rate`` (plan A19)
    report the errored examples; ``n_errors`` is the same count under the spec req 72 name.
    """
    ok = [e for e in examples if not e["error"]]
    answerable = [e for e in ok if e["answerable"]]
    unanswerable = [e for e in ok if not e["answerable"]]
    scores = lambda rows, key: [e["scores"][key] for e in rows if e["scores"][key] is not None]  # noqa: E731
    stub_calls: dict[str, int] = {}
    for e in examples:
        for name, n in e["stubbed_tool_calls"].items():
            stub_calls[name] = stub_calls.get(name, 0) + n
    return {
        "n": len(examples),
        "n_errors": len(examples) - len(ok),
        "error_count": len(examples) - len(ok),
        "error_rate": (len(examples) - len(ok)) / len(examples) if examples else None,
        "figure_match_rate": _mean([float(v) for v in scores(examples, "figure_match")]),
        "figure_recall": _mean(scores(ok, "figure_recall")),
        # Answerable only: unanswerable questions are scored by the abstention judge (plan A22).
        "faithfulness_mean": _mean(scores(answerable, "faithfulness")),
        "correct_abstention_rate": _rate([e["abstained"] for e in unanswerable if e["abstained"] is not None]),
        "false_abstention_rate": _rate([e["abstained"] for e in answerable if e["abstained"] is not None]),
        "rag_used_rate_answerable": _rate([e["rag_used"] for e in answerable]),
        **evaluators.outcome_rates([e["retrieval_outcome"] for e in answerable]),
        "router_override_hits": sum(1 for e in examples if e["router_override_hit"]),
        "filters_used_count": sum(1 for e in examples if e["filters_used"]),
        "stubbed_tool_calls": dict(sorted(stub_calls.items())),
        "citations_out_of_range_total": sum(e["citations_out_of_range"] for e in examples),
        "judge_errors": sum(len(e["judge_errors"]) for e in examples),
        **phase3_summary(answerable),
    }


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def phase3_summary(answerable: list[dict[str, Any]]) -> dict[str, Any]:
    """Agent v2 R48 fields over the answerable, non-errored examples: recorded, not gated.

    The grounding rates read only full reports (an observe or enforce ``check_error`` record
    is skipped); under ``enforce`` the counts are the draft's. ``uncited_claim_rate`` is per
    claim sentence and ``ungrounded_figure_rate`` per checked number; ``out_of_range_rate``
    and ``abstained_heuristic_rate`` are per example; ``repair_rate`` is the share of enforce
    examples whose draft failed, so a repair call was made (errored repairs included).
    """
    graded = [g for g in (e.get("grounding") for e in answerable) if g and "claim_sentences" in g]
    enforced = [g for g in graded if g["mode"] == "enforce"]
    by_category: dict[str, dict[str, int]] = {}
    for e in answerable:
        counts = by_category.setdefault(e["category"], {})
        key = e.get("classification") or "none"
        counts[key] = counts.get(key, 0) + 1
    calls = [e["retrieval_calls"] for e in answerable if e.get("retrieval_calls") is not None]
    latency = sorted(e["latency_ms"] for e in answerable if e.get("latency_ms") is not None)
    return {
        "classification_counts": {c: dict(sorted(v.items())) for c, v in sorted(by_category.items())},
        "uncited_claim_rate": _ratio(sum(g["uncited"] for g in graded), sum(g["claim_sentences"] for g in graded)),
        "ungrounded_figure_rate": _ratio(sum(g["ungrounded"]["count"] for g in graded),
                                         sum(g["numbers_checked"] for g in graded)),
        "out_of_range_rate": _rate([bool(g["out_of_range"]) for g in graded]),
        "repair_rate": _rate([not g["draft_ok"] for g in enforced]),
        "abstained_heuristic_rate": _rate([g["abstained_heuristic"] for g in graded]),
        "retrieval_calls_mean": _mean(calls),
        "retrieval_calls_max": max(calls) if calls else None,
        "filters_relaxed_count": sum(e.get("filters_relaxed_calls", 0) for e in answerable),
        "understanding_failed_count": sum(e.get("understanding_failed", 0) for e in answerable),
        "latency_ms_p50": nearest_rank(latency, 50),
        "latency_ms_p95": nearest_rank(latency, 95),
    }


def build_output(
    *, run_id: str, config: dict[str, Any], examples: list[dict[str, Any]], duration_s: float,
    langsmith: dict[str, Any], partial: bool,
) -> dict[str, Any]:
    """The answers JSON document (spec req 72; plan A9 for ``partial``)."""
    summary = summarise(examples)
    summary["complete"] = summary["n_errors"] == 0
    summary["live_tools"] = bool(config.get("live_tools"))
    categories = sorted({e["category"] for e in examples})
    output: dict[str, Any] = {
        "kind": "answers",
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "config": config,
        "langsmith": langsmith,
        "duration_s": duration_s,
        "summary": summary,
        "by_category": {c: summarise([e for e in examples if e["category"] == c]) for c in categories},
        "examples": examples,
    }
    if partial:
        output["partial"] = True  # never a baseline run (plan A9)
    return output


# Summary rows in Markdown order: routed_away_rate sits on its own row above the
# retrieval miss rate (spec req 72).
SUMMARY_ROWS = (
    "n", "error_count", "error_rate", "complete", "figure_match_rate", "figure_recall", "faithfulness_mean",
    "correct_abstention_rate", "false_abstention_rate", "rag_used_rate_answerable",
    "routed_away_rate", "retrieval_miss_rate", "retrieval_miss_rate_given_routed",
    "retrieval_empty_rate", "retrieval_hit_rate", "router_override_hits", "filters_used_count",
    "stubbed_tool_calls", "live_tools", "citations_out_of_range_total", "judge_errors",
)
CATEGORY_COLUMNS = (
    "n", "error_count", "error_rate", "figure_match_rate", "figure_recall", "faithfulness_mean", "correct_abstention_rate",
    "false_abstention_rate", "rag_used_rate_answerable", "routed_away_rate", "retrieval_miss_rate",
    "retrieval_hit_rate",
)


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.3f}"
    if isinstance(value, dict):
        return ", ".join(f"{k}: {v}" for k, v in value.items()) or "none"
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_markdown(output: dict[str, Any]) -> str:
    """Errors line, errored examples, summary and per-category tables, then the examples
    that failed figure match or abstention.

    The error count and rate sit at the top, and any errored example is listed before
    the summary, because errored examples leave most rates (plan A19).
    """
    config, summary, ls = output["config"], output["summary"], output["langsmith"]
    title = "Answer eval" + (" (smoke)" if config.get("smoke") else "") + (" (partial)" if output.get("partial") else "")
    lines = [f"# {title}", "", f"- **errors: {summary['error_count']} of {summary['n']} examples "
             f"(error_rate {_fmt(summary['error_rate'])})**",
             f"- run_id: `{output['run_id']}`", f"- git_sha: `{config.get('git_sha')}`",
             f"- model: {config.get('model')}, judge_model: {config.get('judge_model')}",
             f"- langsmith: {ls.get('url') or 'not used'}", ""]
    errored = [e for e in output["examples"] if e["error"]]
    if errored:
        lines += ["## Errored examples", "",
                  "Excluded from every rate and mean except figure_match_rate (counted as a fail).", "",
                  "| id | category | error |", "|---|---|---|"]
        lines += [f"| {e['id']} | {e['category']} | {_fmt(e['error'])} |" for e in errored]
        lines.append("")
    lines += ["## Summary", "", "| metric | value |", "|---|---|"]
    lines += [f"| {key} | {_fmt(summary.get(key))} |" for key in SUMMARY_ROWS]
    lines += ["", "## By category", "", "| category | " + " | ".join(CATEGORY_COLUMNS) + " |",
              "|" + "---|" * (len(CATEGORY_COLUMNS) + 1)]
    for category, sec in output["by_category"].items():
        lines.append(f"| {category} | " + " | ".join(_fmt(sec.get(k)) for k in CATEGORY_COLUMNS) + " |")
    failed = [
        (e, [name for name, bad in (("figure_match", e["scores"]["figure_match"] == 0),
                                     ("abstention", e["scores"]["abstention_correct"] is False)) if bad])
        for e in output["examples"]
    ]
    failed = [(e, reasons) for e, reasons in failed if reasons]
    lines += ["", "## Failed figure match or abstention", ""]
    if failed:
        lines += ["| id | category | failed | error | question |", "|---|---|---|---|---|"]
        lines += [f"| {e['id']} | {e['category']} | {', '.join(r)} | {_fmt(e['error'])} | {_fmt(e['question'])} |"
                  for e, r in failed]
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def write_outputs(output: dict[str, Any], stem: Path) -> tuple[Path, Path]:
    json_path, md_path = stem.with_suffix(".json"), stem.with_suffix(".md")
    json_path.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(output), encoding="utf-8")
    return json_path, md_path


def print_summary(summary: dict[str, Any]) -> None:
    print(f"errors: {summary['error_count']} of {summary['n']} examples (error_rate {_fmt(summary['error_rate'])})")
    for key in SUMMARY_ROWS:
        print(f"  {key:<34} {_fmt(summary.get(key))}")


# ── Run ────────────────────────────────────────────────────────────────────

async def run(
    args: argparse.Namespace, *, session_factory: Any, graph: Any = None, judge_client: Any = None,
    ls_client: Any = None, aevaluate_fn: Any = None,
) -> int:
    """Run the answer eval and write the results. Returns the exit code.

    The server chooses the synthesizer model (spec D1), so ``--model`` and
    ``--judge-model`` are applied to the settings for the length of the run.
    """
    from app.config import settings

    saved = (settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL)
    settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL = args.model, args.judge_model
    try:
        return await _run(args, session_factory=session_factory, graph=graph, judge_client=judge_client,
                          ls_client=ls_client, aevaluate_fn=aevaluate_fn)
    finally:
        settings.SYNTHESIZER_MODEL, settings.JUDGE_MODEL = saved


async def _run(
    args: argparse.Namespace, *, session_factory: Any, graph: Any, judge_client: Any,
    ls_client: Any, aevaluate_fn: Any,
) -> int:
    from app.config import settings

    if not args.no_langsmith and not settings.LANGSMITH_API_KEY:
        fail("LANGSMITH_API_KEY is empty; set it or pass --no-langsmith")
    manifest = load_manifest(args.manifest)
    golden = load_golden(args.golden)
    questions = golden[: args.limit] if args.limit else golden
    user_id = uuid.UUID(str(manifest["user_id"]))
    conversation_id = uuid.UUID(str(manifest["conversation_id"]))

    async with session_factory() as db:
        from app.services.retrieval import detect_pgvector

        await detect_pgvector(db)  # spec req 37: at startup, after bootstrap()
        problems = await verify_manifest(db, manifest)
        if problems:
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            fail("database does not match the manifest; reseed with python -m evals.seed_corpus seed --reset")
        available = await load_available_documents(db, user_id, conversation_id)

    if graph is None:
        from app.agent.graph import compiled_graph

        graph = compiled_graph
    ctx = RunContext(
        user_id=str(user_id), conversation_id=str(conversation_id), available_documents=available,
        model=args.model, judge_model=args.judge_model, graph=graph, judge_client=judge_client, judge=args.judge,
    )
    run_id = str(uuid.uuid4())
    with stub_tools(args.live_tools) as info, watch_understanding(), \
            rewrite_cache_mode(getattr(args, "rewrite_cache", None)) as rewrite_cache:
        async with session_factory() as db:
            config = await config_snapshot(
                db, runner="answers", cli_args={**vars(args), **info.cli_fields()},
                golden_path=args.golden, manifest_path=args.manifest,
            )
        config["judge_prompt_sha256"] = evaluators.judge_prompt_sha256()
        config["judge"] = "internal" if args.judge == "internal" else "external:pending"
        # Schema 3 (agent v2 R46): the Phase 3 flags and the Phase 2 chunker settings, so arms can be told apart.
        config.update({name: getattr(settings, name) for name in (*PHASE3_SETTINGS, *CHUNKER_SETTINGS)})
        config["rewrite_cache"] = rewrite_cache  # agent v2 R49; sha256 filled in when the file is written
        if args.judge == "external":
            config["judge_model"] = None
        started = time.perf_counter()
        log.info("eval_run_started", run_id=run_id, kind="answers", n=len(questions), duration_s=0.0)
        if args.no_langsmith:
            examples = await run_local(questions, ctx, args.concurrency)
            ls_info: dict[str, Any] = {"dataset": None, "experiment_name": None, "url": None}
        else:
            if ls_client is None:
                from langsmith import Client

                ls_client = Client(api_key=settings.LANGSMITH_API_KEY)
            if aevaluate_fn is None:
                from langsmith import aevaluate as aevaluate_fn
            examples, ls_info = await run_langsmith(
                golden, questions, ctx, concurrency=args.concurrency, config=config,
                client=ls_client, aevaluate_fn=aevaluate_fn,
                dataset=SMOKE_DATASET_NAME if args.smoke else DATASET_NAME,
                prefix=SMOKE_EXPERIMENT_PREFIX if args.smoke else EXPERIMENT_PREFIX,
            )
    duration_s = round(time.perf_counter() - started, 3)

    output = build_output(
        run_id=run_id, config=config, examples=examples, duration_s=duration_s,
        langsmith=ls_info, partial=bool(args.limit),
    )
    stem = results_path("answers", smoke=args.smoke, out_dir=args.out, sha=config["git_sha"])
    json_path, md_path = write_outputs(output, stem)
    log.info("eval_run_completed", run_id=run_id, kind="answers", n=len(questions), duration_s=duration_s)
    print_summary(output["summary"])
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    if args.judge == "external":
        from evals import judge_external

        print(f"wrote {await judge_external.export(json_path, session_factory=session_factory)}")
    if ls_info["url"]:
        print(f"experiment: {ls_info['url']}")
    return EXIT_FAILURE if any(e["error"] for e in examples) else EXIT_OK


# ── CLI ────────────────────────────────────────────────────────────────────

def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.run_answers", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--golden", type=Path, default=None,
                        help=f"golden .jsonl file (default {DEFAULT_GOLDEN_PATH}, or {SMOKE_GOLDEN_PATH} with --smoke)")
    parser.add_argument("--manifest", type=Path, default=None,
                        help=f"seed manifest (default {DEFAULT_MANIFEST_PATH}, or {SMOKE_MANIFEST_PATH} with --smoke)")
    parser.add_argument("--out", type=Path, default=None, help="output directory (default evals/results)")
    parser.add_argument("--model", default=None, help="synthesizer model (default: the SYNTHESIZER_MODEL setting)")
    parser.add_argument("--judge-model", default=None, help="judge model (default: the JUDGE_MODEL setting)")
    parser.add_argument("--judge", choices=("internal", "external"), default="internal",
                        help="internal: the judge model scores each answer; external: no judge call, the judge "
                             "fields stay null and judge_external export writes the judge input (plan J-1)")
    parser.add_argument("--concurrency", type=_positive_int, default=DEFAULT_CONCURRENCY, help="parallel examples")
    parser.add_argument("--smoke", action="store_true", help="run the 5-question smoke set (spec req 79d)")
    parser.add_argument("--live-tools", action="store_true", help="un-stub the live-data tools (not document_finder)")
    parser.add_argument("--no-langsmith", action="store_true", help="run locally; write only local files")
    parser.add_argument("--no-trace", action="store_true", help="turn LangSmith tracing off")
    parser.add_argument("--ls-project", default=None, help="LangSmith project (default fincopilot-evals)")
    parser.add_argument("--limit", type=_positive_int, default=None,
                        help="first N questions only (debugging; output marked partial)")
    parser.add_argument("--rewrite-cache", type=Path, default=None, metavar="PATH",
                        help="rewriter replies keyed by query_understanding.cache_key: hits make no call, "
                             "misses are written back after the run (agent v2 R49)")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI and fill the ``--golden``/``--manifest`` defaults for ``--smoke``."""
    args = build_parser().parse_args(argv)
    if args.golden is None:
        args.golden = SMOKE_GOLDEN_PATH if args.smoke else DEFAULT_GOLDEN_PATH
    if args.manifest is None:
        args.manifest = SMOKE_MANIFEST_PATH if args.smoke else DEFAULT_MANIFEST_PATH
    from app.config import settings

    if args.model is None:
        args.model = settings.SYNTHESIZER_MODEL
    if args.judge_model is None:
        args.judge_model = settings.JUDGE_MODEL
    return args


async def _main(args: argparse.Namespace) -> int:
    from app.database import AsyncSessionFactory, engine

    try:
        return await run(args, session_factory=AsyncSessionFactory)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    bootstrap(ls_project=args.ls_project, no_trace=args.no_trace)
    check_rerank_config()  # spec req 25: exit 2 on an invalid reranker config
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
