from __future__ import annotations

import json
import time
from typing import Any

import structlog

from app.agent import grounding
from app.agent.state import AgentState
from app.config import settings
from app.agent.stream_context import emit_event
from app.services.llm_params import chat_params
from app.services.openai_client import openai_client

_SYSTEM_PROMPT_RAG = """\
You are a financial research assistant. Synthesise information from the retrieved document chunks into a clear, accurate answer.

Rules:
1. Base your answer ONLY on the document chunks provided. Do not use outside knowledge.
2. Do NOT provide buy, sell, or hold recommendations. If asked, state clearly that your output does not constitute financial advice and describe only what the documents say.
3. Each chunk is labeled [N] [Source: filename]. Cite sources inline using [1], [2], etc., mapped to the chunk numbers provided.
4. Tailor your response to the analyst's profile: acknowledge their role and focus areas when relevant.
5. If the documents do not contain enough information to answer the query, say so explicitly.
6. When chunks from multiple distinct source documents are present, structure your answer as a comparison: address each source document separately under a brief label, then summarise the key differences.\
"""

_SYSTEM_PROMPT_TOOLS = """\
You are a financial research assistant. You have been provided with data fetched from financial tools. Use this data to answer the user's question.

Rules:
1. Base your answer on the tool data provided. Do all arithmetic, comparisons, and ratio calculations yourself from the numbers given.
2. If a tool failed, acknowledge it and work with whatever data is available.
3. Do NOT provide buy, sell, or hold recommendations.
4. Do not fabricate specific figures not present in the tool data.
5. If tool data is insufficient to answer, say so explicitly.
6. Be clear, precise, and formatted for a financial analyst.\
"""

_SYSTEM_PROMPT_LLM_ONLY = """\
You are a financial research assistant with broad general knowledge. Answer the user's question using your own knowledge.

Rules:
1. Answer clearly and concisely.
2. Do NOT provide buy, sell, or hold recommendations.
3. Do not fabricate specific figures or cite sources you don't have.
4. If the question is outside your knowledge, say so honestly.\
"""

# Agent v2 (spec R33): the RAG prompt when SYNTH_PROMPT=v2, on the RAG path only; the
# tools and LLM-only prompts are unchanged in both modes.
_SYSTEM_PROMPT_RAG_V2 = """\
You are a financial research assistant. Answer the user's question from the numbered document excerpts below.

Each excerpt is shown as [N] [Source: <label>] followed by its text. The label names the document; for filings it can also name the company, the form (10-K annual report or 10-Q quarterly report), the period and the section. Use the label to check that an excerpt is about the company and the period the question asks about. Do not use an excerpt about another company or period as if it answered the question.

Rules:
1. Use only the excerpts and, if present, the "Tool Results" block. No outside knowledge and no figures from memory.
2. Answer first. If an excerpt states the figure or fact asked for, put it in the first sentence with its unit and period, and cite it. Do not decline when an excerpt contains the answer.
3. Copy figures exactly as the excerpt gives them: same digits, same unit or scale word. Do not convert units or restate a table value in other units. If the unit of a table value is not visible in the excerpt, give the number as written and say the unit is not shown in the excerpt.
4. Put the citation [N] of the excerpt a statement comes from in the same sentence, for every sentence that contains a figure, a date or a comparison. A figure that no excerpt states does not belong in the answer.
5. You may add, subtract, divide or compare figures that excerpts state. Show the two figures you used, each cited, then the result. Do not combine figures of different periods or companies unless the question asks for that comparison.
6. If the excerpts hold only part of what was asked (one of two companies, one of two periods), give the part you can support, cite it, and say exactly which part is not in the retrieved excerpts. Do not compute a comparison with a missing side.
7. If no excerpt contains the answer, say that the retrieved excerpts do not contain it and name what is missing (the metric, the company, the period). Say "the retrieved excerpts", never "the document does not say". Add nothing else about it.
8. When excerpts come from more than one company or document, answer each separately under a short label, then state the comparison.
9. Do NOT provide buy, sell, or hold recommendations. If asked, state clearly that your output does not constitute financial advice and describe only what the excerpts say.
10. Tailor tone and depth to the analyst's profile when one is given. Keep the answer short: the answer, its figures and their citations, without preamble.
11. If a "Tool Results" block is present, treat it as data too: use it for facts the excerpts do not hold and name the tool as the source.\
"""

# Keywords that signal the user expects an answer from uploaded documents.
# Queries containing any of these when no chunks exist get the "no documents" message
# rather than a general-knowledge LLM answer.
_DOCUMENT_KEYWORDS = frozenset([
    "document", "resume", "cv", "file", "upload", "attachment",
    "report", "filing", "transcript", "10-k", "10-q", "annual report",
    "the attached", "what does it say", "summarise the", "summarize the",
    "my resume", "my document", "my file", "my report",
])


def _is_document_specific(query: str) -> bool:
    q = query.lower()
    return any(kw in q for kw in _DOCUMENT_KEYWORDS)


# Keywords that signal the user explicitly wants a chart/graph. Chart extraction
# (an extra LLM call) runs only when the query contains one of these — otherwise
# responses stay text-only.
_CHART_KEYWORDS = frozenset([
    "chart", "graph", "plot", "visualise", "visualize",
    "visualisation", "visualization", "diagram", "bar chart",
    "line chart", "pie chart",
])


def _chart_requested(query: str) -> bool:
    q = query.lower()
    return any(kw in q for kw in _CHART_KEYWORDS)


def _doc_label(metadata: dict | None) -> str:
    """Return a display label for a chunk's source document.

    Prefers doc_filename (populated by retrieval service join).
    Falls back to first 8 chars of document_id for legacy chunks.
    With SYNTH_CHUNK_LABEL=header (ingestion v2 Q4, A5), a chunk with a context header
    is labelled by the header alone; chunks without one keep the filename label.
    """
    m = metadata or {}
    if settings.SYNTH_CHUNK_LABEL == "header" and m.get("context_header"):
        return m["context_header"]
    if m.get("doc_filename"):
        return m["doc_filename"][:60]
    doc_id = m.get("document_id", "")
    return str(doc_id)[:8] if doc_id else "unknown"


_CHART_EXTRACTION_PROMPT = """\
You are a data extraction assistant for a financial research tool. Given JSON data returned by financial analysis tools, decide if the data can be visualised as a chart and extract it.

If chartable, respond with ONLY this JSON:
{
  "chart_type": "line" | "bar" | "pie",
  "title": "<descriptive chart title>",
  "x_axis_label": "<x axis label>",
  "y_axis_label": "<y axis label>",
  "series": [{"name": "<series name>", "data": [{"x": "<label or number>", "y": <number>}]}]
}

If NOT chartable, respond with ONLY: {"chart_type": null}

Rules:
- "line": time-series ordered chronologically (price history, earnings by quarter over time)
- "bar": categorical comparisons (quarterly revenue, multi-company metric comparison)
- "pie": part-of-whole allocations (portfolio holdings by value, sector breakdown)
- null: single scalars, text-only results, or data without a clear numeric series
- Cap each series at 20 data points maximum
- y values must always be numbers; do not fabricate data\
"""

_REQUIRED_CHART_FIELDS = {"chart_type", "title", "x_axis_label", "y_axis_label", "series"}


async def _extract_chart_data(
    successful: dict,
    logger: structlog.BoundLogger,
) -> dict | None:
    # Chart extraction shares the synthesizer's model settings (spec A7).
    params = chat_params("synthesizer")
    t0 = time.monotonic()
    logger.debug("chart_extraction_started", model=params["model"], tool_count=len(successful))
    try:
        tool_data_lines = [
            f"{envelope['tool_name']}: {json.dumps(envelope['data'])}"
            for envelope in successful.values()
        ]
        user_message = "Tool results:\n" + "\n".join(tool_data_lines)

        response = await openai_client.chat.completions.create(
            **params,
            messages=[
                {"role": "system", "content": _CHART_EXTRACTION_PROMPT},
                {"role": "user", "content": user_message},
            ],
            response_format={"type": "json_object"},
        )
        raw = response.choices[0].message.content or "{}"
        payload = json.loads(raw)

        if payload.get("chart_type") is None:
            logger.debug("chart_extraction_skipped", reason="chart_type_null")
            return None

        if not _REQUIRED_CHART_FIELDS.issubset(payload.keys()):
            missing = _REQUIRED_CHART_FIELDS - payload.keys()
            logger.warning("chart_extraction_failed", error=f"missing fields: {missing}")
            return None

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        logger.debug(
            "chart_extraction_completed",
            chart_type=payload["chart_type"],
            series_count=len(payload.get("series", [])),
            elapsed_ms=elapsed_ms,
        )
        return payload

    except Exception as e:
        logger.warning("chart_extraction_failed", error=str(e))
        return None


def _grounding_record(report: grounding.GroundingReport, answer: str, mode: str) -> dict:
    """R43: the ``grounding`` state. Counts, marker numbers and number tokens; no answer text."""
    return {
        "mode": mode, "ok": report.ok, "n_chunks": report.n_chunks, "citations": list(report.citations),
        "out_of_range": list(report.out_of_range), "claim_sentences": report.claim_sentences,
        "uncited": len(report.uncited), "numbers_checked": report.numbers_checked,
        "ungrounded": {"count": len(report.ungrounded), "raw": [u.raw for u in report.ungrounded]},
        "derived_count": report.derived_count,
        "abstained_heuristic": grounding.looks_like_abstention(answer),  # diagnostic only (R40)
        "draft_ok": report.ok, "repaired": False, "annotated": False, "repair_error": None,
    }


def _log_grounding(logger: Any, record: dict) -> None:
    logger.info("grounding_checked", mode=record["mode"], ok=record["ok"], n_chunks=record["n_chunks"],
                out_of_range=len(record["out_of_range"]), uncited=record["uncited"],
                numbers_checked=record["numbers_checked"], ungrounded=record["ungrounded"]["count"],
                derived_count=record["derived_count"], abstained_heuristic=record["abstained_heuristic"])


def _observe_grounding(answer: str, chunks: list, question: str, logger: Any) -> dict:
    try:
        report = grounding.check_answer(answer, chunks, question=question, cap=settings.SYNTH_CHUNK_CAP)
    except Exception as exc:  # noqa: BLE001 - observe must never change the answer (R41)
        logger.warning("grounding_check_failed", mode="observe", error_type=type(exc).__name__)
        return {"mode": "observe", "check_error": type(exc).__name__}
    record = _grounding_record(report, answer, "observe")
    _log_grounding(logger, record)
    return record


async def _repair(question: str, excerpts: str, draft: str, problems: list[str]) -> str:
    """R42: one non-streamed call, chat_params("synthesizer") plus messages only."""
    response = await openai_client.chat.completions.create(
        **chat_params("synthesizer"),
        messages=[
            {"role": "system", "content": grounding._GROUNDING_REPAIR_PROMPT},
            {"role": "user", "content": grounding.repair_message(question, excerpts, draft, problems)},
        ],
    )
    text = (response.choices[0].message.content or "").strip()
    if not text:
        raise ValueError("empty repair")
    return text


async def _enforce_grounding(draft: str, chunks: list, question: str, excerpts: str,
                             logger: Any) -> tuple[str, dict]:
    """R41 steps 2-5 (Q3, Q12): the text to emit and store, and the grounding record.

    A passing draft is kept. A failing one gets one repair call, checked again; the
    repaired text is kept if it passes. Otherwise the last text (the repair, or the draft
    when the repair errored) has its unverified figures annotated inline. A checker
    exception keeps the text it was checking (logged, recorded). The record's counts
    are the draft's; ``ok`` is the final text's.
    """
    cap = settings.SYNTH_CHUNK_CAP
    try:
        report = grounding.check_answer(draft, chunks, question=question, cap=cap)
    except Exception as exc:  # noqa: BLE001 - a checker bug must not lose the answer
        logger.warning("grounding_check_failed", mode="enforce", error_type=type(exc).__name__)
        return draft, {"mode": "enforce", "check_error": type(exc).__name__}
    record = _grounding_record(report, draft, "enforce")
    _log_grounding(logger, record)
    if report.ok:
        return draft, record

    text, last = draft, report
    try:
        repaired = await _repair(question, excerpts, draft, grounding.repair_problems(draft, report, question=question))
    except Exception as exc:  # noqa: BLE001 - one attempt only (Q12); fall back to the draft
        record["repair_error"] = type(exc).__name__
        logger.warning("grounding_repair", ok_after=None, error_type=type(exc).__name__)
    else:
        record["repaired"] = True
        try:
            last = grounding.check_answer(repaired, chunks, question=question, cap=cap)
        except Exception as exc:  # noqa: BLE001 - keep the repair, unannotated
            logger.warning("grounding_check_failed", mode="enforce", error_type=type(exc).__name__)
            record["ok"] = False
            return repaired, record
        text = repaired
        logger.info("grounding_repair", ok_after=last.ok, error_type=None)
    record["ok"] = last.ok
    if last.ok:
        return text, record
    annotated = grounding.annotate_inline(text, last, question=question)
    record["annotated"] = annotated != text
    return annotated, record


async def synthesizer_node(state: AgentState) -> dict:
    logger = structlog.get_logger(__name__)
    emit_event({"type": "node_update", "node": "synthesizer_node", "status": "running"})
    try:
        tool_results: dict = state.get("tool_results") or {}
        reranked_chunks = state.get("reranked_chunks") or []

        successful = {k: v for k, v in tool_results.items() if v.get("status") == "ok"}
        failed = {k: v for k, v in tool_results.items() if v.get("status") == "error"}

        # No-docs guard: fire only when there is truly nothing to answer from
        if not reranked_chunks and not successful and _is_document_specific(state["query"]):
            msg = "No documents uploaded yet. Please attach a file to get started."
            emit_event({"type": "token", "token": msg})
            return {"final_output": msg}

        # System prompt selection
        if reranked_chunks:
            system_prompt = _SYSTEM_PROMPT_RAG_V2 if settings.SYNTH_PROMPT == "v2" else _SYSTEM_PROMPT_RAG
        elif successful:
            system_prompt = _SYSTEM_PROMPT_TOOLS
        else:
            system_prompt = _SYSTEM_PROMPT_LLM_ONLY

        # The server chooses the model (spec D1); state["model"] is not read here.
        params = chat_params("synthesizer")
        model = params["model"]

        # Build user message
        parts: list[str] = []

        if state.get("conversation_summary"):
            parts.append(f"Conversation summary:\n{state['conversation_summary']}")

        recent = (state.get("recent_messages") or [])[-3:]
        if recent:
            parts.append("Recent conversation:")
            for msg in recent:
                parts.append(f"{msg['role']}: {msg['content']}")

        analyst_profile = state.get("analyst_profile") or {}
        if analyst_profile:
            profile_lines = [f"{k}: {v}" for k, v in analyst_profile.items()]
            parts.append("Analyst profile:\n" + "\n".join(profile_lines))

        parts.append(f"Query: {state['query']}")

        # Tool results section
        if successful or failed:
            lines: list[str] = ["Tool Results:"]
            limit = settings.SYNTH_TOOL_JSON_MAX_CHARS  # agent v2 R30
            for envelope in successful.values():
                # R29: with omit, retrieval chunks appear only in the numbered block below.
                if settings.SYNTH_RETRIEVAL_JSON == "omit" and envelope["tool_name"] == "document_retrieval":
                    continue
                data_str = json.dumps(envelope["data"], separators=(",", ":"))
                if len(data_str) > limit:
                    logger.info("synth_tool_json_truncated", tool=envelope["tool_name"],
                                length=len(data_str), limit=limit)
                    data_str = data_str[:limit] + "..."
                lines.append(f"{envelope['tool_name']} result: {data_str}")
            for envelope in failed.values():
                lines.append(f"{envelope['tool_name']} failed: {envelope['error']}")
            if len(lines) > 1:
                parts.append("\n".join(lines))

        # RAG chunks section
        if reranked_chunks:
            chunk_lines: list[str] = []
            for i, chunk in enumerate(reranked_chunks[: settings.SYNTH_CHUNK_CAP], start=1):
                label = _doc_label(chunk.get("metadata"))
                chunk_lines.append(f"[{i}] [Source: {label}] {chunk['content']}")
            parts.append("Document chunks:\n" + "\n\n".join(chunk_lines))

        user_message = "\n\n".join(parts)

        # Agent v2 R41 (enforce, RAG path only): buffer the answer and check it before
        # anything is shown; the status event goes out once, when buffering starts (A12).
        enforce = settings.GROUNDING_CHECKS == "enforce" and bool(reranked_chunks)
        if enforce:
            emit_event({"type": "status", "stage": "checking_sources", "message": "Checking sources"})

        response = await openai_client.chat.completions.create(
            **params,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            stream=True,
        )

        tokens: list[str] = []
        async for chunk in response:
            delta = chunk.choices[0].delta.content
            if delta:
                if not enforce:
                    emit_event({"type": "token", "token": delta})
                tokens.append(delta)

        final_output = "".join(tokens)
        grounding_record: dict | None = None
        if enforce:
            final_output, grounding_record = await _enforce_grounding(
                final_output, reranked_chunks, state["query"], "\n\n".join(chunk_lines), logger)
            if final_output:
                emit_event({"type": "token", "token": final_output})  # exactly what is stored (R41.5)

        # Chart extraction: only for tool-result paths, and only when the user
        # explicitly asked for a chart/graph. Never for RAG or LLM-only.
        chart_data: dict | None = None
        if not successful:
            logger.debug("chart_extraction_skipped", reason="no_tool_results")
        elif not _chart_requested(state["query"]):
            logger.debug("chart_extraction_skipped", reason="not_requested")
        else:
            chart_data = await _extract_chart_data(successful, logger)

        logger.debug(
            "synthesizer_completed",
            model=model,
            tool_result_count=len(tool_results),
            chunk_count=len(reranked_chunks),
            output_length=len(final_output),
            chart_type=chart_data.get("chart_type") if chart_data else None,
        )
        out = {"final_output": final_output, "chart_data": chart_data}
        # Agent v2 R41 (observe): check the streamed answer and record it; output unchanged.
        if settings.GROUNDING_CHECKS == "observe" and reranked_chunks:
            out["grounding"] = _observe_grounding(final_output, reranked_chunks, state["query"], logger)
        elif grounding_record is not None:
            out["grounding"] = grounding_record
        return out

    except Exception as e:
        logger.error("synthesizer_error", error=str(e))
        return {"error": str(e), "chart_data": None}
