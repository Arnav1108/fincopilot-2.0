from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import structlog
from pydantic import ValidationError

from app.agent import query_understanding
from app.agent import retrieval_plan as rp
from app.agent.state import AgentState, ChunkDict
from app.agent.stream_context import emit_event
from app.config import settings
from app.schemas.tools.company_comparator import CompanyComparatorInput
from app.schemas.tools.document_finder import DocumentFinderInput
from app.schemas.tools.document_retrieval import DocumentRetrievalInput, DocumentRetrievalOutput
from app.schemas.tools.financial_data import FinancialDataInput
from app.schemas.tools.portfolio_analysis import PortfolioAnalysisInput
from app.schemas.tools.web_search import WebSearchInput
from app.tools import TOOL_REGISTRY, ToolError

_MAX_RETRIEVAL_QUERY_LEN = 500

_TOOL_INPUT_MODELS = {
    "company_comparator": CompanyComparatorInput,
    "document_finder": DocumentFinderInput,
    "document_retrieval": DocumentRetrievalInput,
    "financial_data": FinancialDataInput,
    "portfolio_analysis": PortfolioAnalysisInput,
    "web_search": WebSearchInput,
}


def _prepare_retrieval_input(raw_input: dict, state: AgentState, step_key: str, logger: Any) -> None:
    """Cut the query and drop doc_ids that are not in available_documents (in place)."""
    if isinstance(raw_input.get("query"), str):
        raw_input["query"] = raw_input["query"][:_MAX_RETRIEVAL_QUERY_LEN]
    if raw_input.get("doc_ids"):
        valid_ids = {d["id"] for d in (state.get("available_documents") or [])}
        original = [str(x) for x in raw_input["doc_ids"]]
        filtered = [x for x in raw_input["doc_ids"] if str(x) in valid_ids]
        dropped = set(original) - {str(x) for x in filtered}
        if dropped:
            logger.warning(
                "executor_doc_ids_invalid_dropped",
                dropped=list(dropped),
                step_key=step_key,
            )
        raw_input["doc_ids"] = filtered if filtered else None


async def _run_step(i: int, step: dict, state: AgentState) -> tuple[str, dict, Any]:
    """
    Execute a single plan step. Returns (step_key, envelope, live_result).
    live_result is the raw tool output before serialization; None on failure.
    Never raises — failures return a failure envelope so siblings still run.
    """
    logger = structlog.get_logger(__name__)
    tool_name = step["tool_name"]
    step_key = f"step_{i}"
    raw_input: dict = dict(step.get("input") or {})

    try:
        if tool_name in ("document_retrieval", "document_finder"):
            raw_input["user_id"] = state["user_id"]
            raw_input["conversation_id"] = state["conversation_id"]
        if tool_name == "portfolio_analysis":
            raw_input["user_id"] = state["user_id"]

        if tool_name == "document_retrieval":
            _prepare_retrieval_input(raw_input, state, step_key, logger)

        tool_input = _TOOL_INPUT_MODELS[tool_name].model_validate(raw_input)

        emit_event({"type": "tool_call", "tool_name": tool_name, "step_id": step_key, "status": "running"})
        result = await TOOL_REGISTRY[tool_name](tool_input)
        emit_event({"type": "tool_call", "tool_name": tool_name, "step_id": step_key, "status": "complete"})

        if (
            tool_name == "document_retrieval"
            and hasattr(result, "chunks")
            and not result.chunks
            and step.get("input", {}).get("doc_ids")
        ):
            logger.warning(
                "executor_retrieval_empty_for_doc_ids",
                doc_ids=step["input"]["doc_ids"],
                step_key=step_key,
            )

        envelope: dict = {"tool_name": tool_name, "status": "ok", "data": result.model_dump(mode="json")}
        return step_key, envelope, result

    except (ToolError, ValidationError) as e:
        logger.warning(
            "executor_tool_error",
            tool_name=tool_name,
            step_id=step_key,
            error_type=type(e).__name__,
            error=str(e),
        )
        emit_event({"type": "tool_call", "tool_name": tool_name, "step_id": step_key, "status": "error"})
        return step_key, {"tool_name": tool_name, "status": "error", "error": str(e)}, None

    except Exception as e:
        logger.error(
            "executor_tool_error",
            tool_name=tool_name,
            step_id=step_key,
            error_type=type(e).__name__,
            error=str(e),
        )
        emit_event({"type": "tool_call", "tool_name": tool_name, "step_id": step_key, "status": "error"})
        return step_key, {"tool_name": tool_name, "status": "error", "error": str(e)}, None


# ── Agent v2 retrieval (spec R7, R13-R23; plan P3-6) ─────────────────────────

# R21: any of these off its default takes the v2 path; at defaults the code above runs (R1).
_V2_FLAGS = ("QUERY_REWRITE", "QUERY_ENTITY_SPLIT", "RETRIEVAL_MERGE", "AGENT_TOP_K")


def _v2_active() -> bool:
    fields = type(settings).model_fields
    return any(getattr(settings, name) != fields[name].default for name in _V2_FLAGS)


@dataclass
class _Turn:
    """Per-turn v2 state: the call budget (R19), merge groups (R20) and every chunk seen."""

    calls_left: int
    groups: list[rp.Group] = field(default_factory=list)
    pool: list[ChunkDict] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)  # R21; in-process only, never logged


def _chunk_dicts(chunks: list) -> list[ChunkDict]:
    return _normalize_chunks(DocumentRetrievalOutput(chunks=chunks))


def _log_call_error(logger: Any, step_key: str, exc: Exception) -> None:
    log = logger.warning if isinstance(exc, (ToolError, ValidationError)) else logger.error
    log("executor_tool_error", tool_name="document_retrieval", step_id=step_key,
        error_type=type(exc).__name__, error=str(exc))


async def _retrieve(step_key: str, inp: DocumentRetrievalInput, state: AgentState, turn: _Turn,
                    entity_filters: bool = True) -> tuple[list, int, str | None]:
    """Understand, plan, call and fuse one retrieval input. Returns (chunks, ok calls, last error)."""
    logger = structlog.get_logger(__name__)
    understanding = query_understanding.EMPTY
    if settings.QUERY_REWRITE != "off" or settings.QUERY_ENTITY_SPLIT == "on":  # R7
        understanding = await query_understanding.understand(state["query"], inp.query, state.get("available_documents"))
    step_input = {
        "query": inp.query, "top_k": inp.top_k, "ticker": inp.ticker, "fiscal_year": inp.fiscal_year,
        "doc_ids": [str(d) for d in inp.doc_ids] if inp.doc_ids else None,
        "doc_type": inp.doc_type.value if inp.doc_type else None,
    }
    split = settings.QUERY_ENTITY_SPLIT == "on" and entity_filters  # R22: the finder follow-up adds no filter
    flags = rp.Flags(rewrite=settings.QUERY_REWRITE, split=split,
                     max_rewrites=settings.QUERY_REWRITE_MAX_VARIANTS, cap=settings.SYNTH_CHUNK_CAP)
    budget = rp.apply_budget(rp.build_targets(step_input, understanding, flags), turn.calls_left)
    targets = budget.targets
    calls = [(t, v) for t in targets for v in t.variants]
    if budget.dropped or budget.exceeded:
        logger.info("retrieval_budget_exceeded", step_key=step_key, dropped=budget.dropped,
                    exceeded=budget.exceeded, calls_max=settings.RETRIEVAL_CALLS_MAX)
    logger.info("retrieval_variants", step_key=step_key, target_count=len(targets), variant_count=len(calls))
    turn.calls_left -= len(calls)
    semaphore = asyncio.Semaphore(settings.QUERY_MAX_CONCURRENCY)
    position = {id(t): n for n, t in enumerate(targets)}

    async def call(t: rp.Target, v: rp.Variant, top_k: int, filters: dict) -> tuple[list | None, Exception | None]:
        try:
            variant_input = DocumentRetrievalInput.model_validate({
                "user_id": state["user_id"], "conversation_id": state["conversation_id"],
                "query": v.query[:_MAX_RETRIEVAL_QUERY_LEN], "top_k": top_k, "doc_ids": t.doc_ids, **filters,
            })
            async with semaphore:
                result = await TOOL_REGISTRY["document_retrieval"](variant_input)
            return list(result.chunks), None
        except Exception as exc:  # noqa: BLE001 - one failed variant must not stop its siblings
            _log_call_error(logger, step_key, exc)
            return None, exc

    def record(job: tuple, relaxed: bool, chunks: list | None, exc: Exception | None) -> None:
        t, v, top_k, filters = job[-4:]
        turn.trace.append({  # R21: one entry per call, plain JSON
            "step_key": step_key, "target": position[id(t)], "variant_kind": v.kind, "query": v.query,
            "doc_ids": t.doc_ids, "filters": filters, "filters_relaxed": relaxed, "top_k": top_k,
            "chunk_ids": [str(c.chunk_id) for c in chunks or []], "error": str(exc) if exc else None,
        })
        if chunks is not None:
            turn.pool.extend(_chunk_dicts(chunks))

    jobs = [(t, v, t.k if len(t.variants) == 1 else settings.QUERY_VARIANT_DEPTH, t.filters()) for t, v in calls]  # R17
    results = await asyncio.gather(*[call(*job) for job in jobs])
    lists: dict[int, list[list]] = {id(t): [] for t in targets}
    for job, (chunks, exc) in zip(jobs, results):
        record(job, False, chunks, exc)
        if chunks is not None:
            lists[id(job[0])].append(chunks)
    fused = [rp.fuse_ranked(lists[id(t)], t.k) if len(t.variants) > 1 else (lists[id(t)] or [[]])[0]
             for t in targets]

    # R15: a target with rewriter-derived filters whose calls succeeded but found nothing
    # repeats once without those keys (the step's own filters and doc_ids stay), in budget.
    relax = [n for n, t in enumerate(targets) if t.derived and lists[id(t)] and not fused[n]]
    if len(relax) > max(turn.calls_left, 0):
        logger.info("retrieval_budget_exceeded", step_key=step_key, dropped=len(relax) - max(turn.calls_left, 0),
                    exceeded=False, calls_max=settings.RETRIEVAL_CALLS_MAX)
        relax = relax[: max(turn.calls_left, 0)]
    turn.calls_left -= len(relax)
    relax_jobs = []
    for n in relax:
        t = targets[n]
        logger.info("filter_relaxed", step_key=step_key, dropped_keys=list(t.derived))
        filters = {key: None if key in t.derived else value for key, value in t.filters().items()}
        relax_jobs.append((n, t, t.variants[0], t.k, filters))
    relax_results = await asyncio.gather(*[call(*job[1:]) for job in relax_jobs])
    for job, (chunks, exc) in zip(relax_jobs, relax_results):
        record(job, True, chunks, exc)
        fused[job[0]] = chunks or []

    if any(t.split for t in targets):
        turn.groups.extend(rp.Group(chunks=_chunk_dicts(f), ticker=t.ticker) for t, f in zip(targets, fused))
    else:
        turn.groups.append(rp.Group(chunks=_chunk_dicts(fused[0]), ticker=targets[0].ticker))
    errors = [exc for _, exc in [*results, *relax_results] if exc is not None]
    ok_calls = len(jobs) + len(relax_jobs) - len(errors)
    return [c for f in fused for c in f], ok_calls, str(errors[-1]) if errors else None


async def _run_retrieval_v2(step_key: str, step_input: dict, state: AgentState, turn: _Turn,
                            entity_filters: bool = True) -> tuple[str, dict]:
    """One document_retrieval call site on the v2 path (a plan step, or R22 the finder
    follow-up with its input unchanged). Never raises.

    The envelope is ``ok`` when any call succeeded (data: the step's fused chunks, in
    DocumentRetrievalOutput shape) and ``error`` with the last error text when every
    call failed, so network failures still mark an eval example as errored (A23).
    """
    logger = structlog.get_logger(__name__)
    raw_input: dict = dict(step_input)
    raw_input["user_id"] = state["user_id"]
    raw_input["conversation_id"] = state["conversation_id"]
    _prepare_retrieval_input(raw_input, state, step_key, logger)
    if raw_input.get("top_k") is None:
        raw_input["top_k"] = settings.AGENT_TOP_K  # R23: a top_k the planner or selector set wins
    try:
        inp = DocumentRetrievalInput.model_validate(raw_input)
    except ValidationError as exc:
        _log_call_error(logger, step_key, exc)
        emit_event({"type": "tool_call", "tool_name": "document_retrieval", "step_id": step_key, "status": "error"})
        return step_key, {"tool_name": "document_retrieval", "status": "error", "error": str(exc)}
    emit_event({"type": "tool_call", "tool_name": "document_retrieval", "step_id": step_key, "status": "running"})
    chunks, ok_calls, error = await _retrieve(step_key, inp, state, turn, entity_filters)
    if not ok_calls:
        emit_event({"type": "tool_call", "tool_name": "document_retrieval", "step_id": step_key, "status": "error"})
        return step_key, {"tool_name": "document_retrieval", "status": "error", "error": error or "no retrieval call ran"}
    emit_event({"type": "tool_call", "tool_name": "document_retrieval", "step_id": step_key, "status": "complete"})
    data = DocumentRetrievalOutput(chunks=chunks).model_dump(mode="json")
    return step_key, {"tool_name": "document_retrieval", "status": "ok", "data": data}


async def executor_node(state: AgentState) -> dict:
    logger = structlog.get_logger(__name__)
    emit_event({"type": "node_update", "node": "executor_node", "status": "running"})
    try:
        plan: list[dict] = list(state.get("plan") or [])

        if not plan:
            return {
                "tool_results": {},
                "retrieved_chunks": [],
                "reranked_chunks": [],
                "rag_used": False,
            }

        tool_results: dict[str, Any] = {}
        all_chunks: list[ChunkDict] = []
        error_count = 0

        # Separate document_retrieval steps (run first, sequentially) from others
        retrieval_steps = [(i, step) for i, step in enumerate(plan) if step["tool_name"] == "document_retrieval"]
        other_steps = [(i, step) for i, step in enumerate(plan) if step["tool_name"] != "document_retrieval"]

        # Agent v2 (plan P3-6): with every R21 flag at its default, turn is None and the
        # code below is today's.
        turn = _Turn(calls_left=settings.RETRIEVAL_CALLS_MAX) if _v2_active() else None

        # Run document_retrieval steps sequentially first so RAG context
        # is available before the synthesizer and chunk count is authoritative
        for i, step in retrieval_steps:
            if turn is not None:
                step_key, envelope = await _run_retrieval_v2(f"step_{i}", step.get("input") or {}, state, turn)
                tool_results[step_key] = envelope
                error_count += envelope["status"] == "error"
                continue
            step_key, envelope, live_result = await _run_step(i, step, state)
            tool_results[step_key] = envelope
            if envelope["status"] == "error":
                error_count += 1
            elif live_result is not None:
                all_chunks.extend(_normalize_chunks(live_result))

        # Run remaining steps concurrently with bounded concurrency ≤4
        if other_steps:
            semaphore = asyncio.Semaphore(4)

            async def _run_with_semaphore(idx: int, s: dict) -> tuple[str, dict, Any]:
                async with semaphore:
                    return await _run_step(idx, s, state)

            gathered = await asyncio.gather(*[_run_with_semaphore(i, step) for i, step in other_steps])

            for step_key, envelope, live_result in gathered:
                tool_results[step_key] = envelope
                if envelope["status"] == "error":
                    error_count += 1
                    continue

                # Document finder follow-up: when a filing was successfully fetched,
                # immediately run a retrieval so the new doc is queryable this turn.
                if envelope["tool_name"] == "document_finder" and live_result is not None:
                    if hasattr(live_result, "status") and live_result.status in ("ready", "duplicate"):
                        retrieval_key = f"{step_key}_retrieval"
                        if turn is not None:  # R22: same function, the finder's input unchanged
                            _, follow_up = await _run_retrieval_v2(
                                retrieval_key, {"query": state["query"]}, state, turn, entity_filters=False)
                            if follow_up["status"] == "ok":
                                tool_results[retrieval_key] = follow_up
                            else:
                                logger.warning("executor_finder_retrieval_failed", step_key=step_key,
                                               error=follow_up["error"])
                            continue
                        try:
                            retrieval_input = DocumentRetrievalInput(
                                query=state["query"][:_MAX_RETRIEVAL_QUERY_LEN],
                                user_id=state["user_id"],
                                conversation_id=state["conversation_id"],
                            )
                            emit_event({"type": "tool_call", "tool_name": "document_retrieval", "step_id": retrieval_key, "status": "running"})
                            retrieval_result = await TOOL_REGISTRY["document_retrieval"](retrieval_input)
                            emit_event({"type": "tool_call", "tool_name": "document_retrieval", "step_id": retrieval_key, "status": "complete"})
                            tool_results[retrieval_key] = {
                                "tool_name": "document_retrieval",
                                "status": "ok",
                                "data": retrieval_result.model_dump(mode="json"),
                            }
                            all_chunks.extend(_normalize_chunks(retrieval_result))
                        except Exception as e:
                            logger.warning(
                                "executor_finder_retrieval_failed",
                                step_key=step_key,
                                error=str(e),
                            )

        if turn is not None:
            # R20: every call site (plan steps, finder follow-up) added its groups to the
            # turn; retrieved_chunks keeps every chunk seen, reranked_chunks is the merged
            # list the synthesizer numbers.
            merged = rp.merge_groups(turn.groups, settings.SYNTH_CHUNK_CAP, settings.RETRIEVAL_MERGE)
            logger.info("retrieval_merge", mode=merged.mode, groups=len(turn.groups), quota=merged.quota,
                        selected=merged.selected)
            all_chunks = _dedup_chunks(turn.pool)
            reranked_chunks = merged.chunks
            rag_used = len(reranked_chunks) > 0
        else:
            all_chunks = _dedup_chunks(all_chunks)
            reranked_chunks = all_chunks  # TODO: replace with real reranker
            rag_used = len(all_chunks) > 0

        if rag_used:
            # Agent v2 R31: optionally only the chunks the synthesizer numbers.
            sources = reranked_chunks[: settings.SYNTH_CHUNK_CAP] if settings.SOURCES_MATCH_SYNTH else reranked_chunks
            emit_event({"type": "sources", "chunks": sources})

        logger.debug(
            "executor_completed",
            step_count=len(plan),
            chunk_count=len(all_chunks),
            error_count=error_count,
        )
        out = {
            "tool_results": tool_results,
            "retrieved_chunks": all_chunks,
            "reranked_chunks": reranked_chunks,
            "rag_used": rag_used,
        }
        if turn is not None:
            out["retrieval_trace"] = turn.trace  # R21: absent at defaults
        return out

    except Exception as e:
        logger.error("executor_error", error=str(e))
        return {"error": str(e)}


def _normalize_chunks(raw: Any) -> list[ChunkDict]:
    # DocumentRetrievalOutput is a Pydantic model with a .chunks list of ChunkResult objects.
    # The tool always returns this type — unwrap it before any other checks.
    if hasattr(raw, "chunks"):
        return [
            ChunkDict(
                content=chunk.content,
                metadata={
                    **(chunk.metadata or {}),
                    "chunk_id": str(chunk.chunk_id),
                    "document_id": str(chunk.document_id),
                    "document_filename": chunk.document_filename,
                    "document_type": chunk.document_type,
                },
                score=chunk.similarity_score,
            )
            for chunk in raw.chunks
            if chunk.content
        ]
    if not isinstance(raw, list):
        return []
    out: list[ChunkDict] = []
    for item in raw:
        if isinstance(item, dict) and "content" in item:
            base_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if "chunk_id" in item:
                base_meta["chunk_id"] = str(item["chunk_id"])
            if "document_id" in item:
                base_meta["document_id"] = str(item["document_id"])
            out.append(
                ChunkDict(
                    content=str(item["content"]),
                    metadata=base_meta,
                    score=float(item.get("score", 0.0)),
                )
            )
    return out


def _dedup_chunks(chunks: list[ChunkDict]) -> list[ChunkDict]:
    seen: set[str] = set()
    out: list[ChunkDict] = []
    for chunk in chunks:
        key = chunk["content"]
        if key not in seen:
            seen.add(key)
            out.append(chunk)
    return out
