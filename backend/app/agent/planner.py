from __future__ import annotations

import json
from typing import Any

import structlog

from app.agent.state import AgentState, PlanStep
from app.agent.stream_context import emit_event
from app.config import settings
from app.services.llm_params import chat_params
from app.services.openai_client import openai_client
from app.tools import TOOL_REGISTRY

_PLAN_STEP_KEYS = {"tool_name", "input"}

_SYSTEM_PROMPT = """\
You are a research planner for a financial analysis assistant. Decompose the user's query into an ordered list of independent tool calls.

Available tools:
- document_retrieval: Search the user's ingested documents using semantic search. Input: {"query": str, "doc_ids": ["<uuid>"] (optional)}. Provide a focused search phrase (50-200 chars), not full instructions or file names. When comparing two specific documents, issue one step per document, each with "doc_ids": ["<that-document-uuid>"] to target it directly.
- financial_data: Fetch live stock price, income statement, balance sheet, and cash flow for a single ticker. Input: {"ticker": str} (uppercase, e.g. "AAPL").
- web_search: Search the web for current news, market data, or analyst commentary. Input: {"query": str, "search_type": "news"|"general"|"financial", "max_results": int (1-10, default 5)}.
- company_comparator: Compare financial metrics side-by-side for multiple tickers. Input: {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue", "pe_ratio", "debt_to_equity"]}.
- document_finder: Fetch and ingest an SEC filing or web document into this conversation. Input: {"ticker": str, "filing_type": "10-K"|"10-Q"|"transcript"|"presentation"|"other", "year": int (optional, e.g. 2021 — omit for latest)}. Note: user_id and conversation_id are injected automatically.
- portfolio_analysis: Fetch the user's portfolio holdings and current prices. Input: {} (user_id is injected automatically — never include it). Use when the user asks about their portfolio performance or holdings.

IMPORTANT rules:
- All tools are independent data-fetchers. No tool depends on another tool's output. Do not reference other steps.
- Use the fewest steps needed to answer the query. Maximum 6 steps.
- Do NOT include financial_calculator — it does not exist.
- Do NOT use id, dependencies, or input_template fields — they do not exist in this format.
- When [has_documents: true] is in the context, include document_retrieval as the FIRST step in the plan.
- Do NOT include user_id or conversation_id in any input — they are injected automatically.
- When [available_documents: ...] lists multiple documents and the query compares two of them by name or period, issue one document_retrieval step per document, each with the matching "doc_ids": ["<uuid>"].

Return a JSON object with a single key "steps" whose value is an ordered list of tool call objects.
Each object must have exactly two keys:
- "tool_name": one of the six tool names listed above
- "input": the structured input object for that tool

Example for "Compare Apple and Microsoft revenue and latest news":
{
  "steps": [
    {"tool_name": "company_comparator", "input": {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue"]}},
    {"tool_name": "web_search", "input": {"query": "Apple Microsoft revenue comparison analyst views", "search_type": "news", "max_results": 5}}
  ]
}

Example for "How did revenue guidance change between Q2 and Q3?" with [available_documents: [{"id":"uuid-q2","filename":"apple_q2_2024.pdf",...},{"id":"uuid-q3","filename":"apple_q3_2024.pdf",...}]]:
{
  "steps": [
    {"tool_name": "document_retrieval", "input": {"query": "revenue guidance", "doc_ids": ["uuid-q2"]}},
    {"tool_name": "document_retrieval", "input": {"query": "revenue guidance", "doc_ids": ["uuid-q3"]}}
  ]
}\
"""

# Agent v2 (spec R24, R26; plan A8 and Appendix C): v1 with the document_retrieval line
# replaced by the filter and keyword-query rules, one comparison rule and a third example.
# Chosen by AGENT_PROMPTS=v2 at call time; v1 above is unchanged.
_SYSTEM_PROMPT_V2 = """\
You are a research planner for a financial analysis assistant. Decompose the user's query into an ordered list of independent tool calls.

Available tools:
- document_retrieval: Search the user's ingested documents (filings and uploads). Input: {"query": str, "doc_ids": ["<uuid>"] (optional), "ticker": str (optional), "doc_type": "10-K"|"10-Q" (optional), "fiscal_year": int (optional), "top_k": int (optional, 1-10, default 5)}.
  - "query" is a keyword search phrase of 3-12 words in the vocabulary of the filing (line-item and section names such as "net sales", "research and development expense", "goodwill impairment"). It is not the question, not an instruction, and not a file name. Leave out company names, tickers and years: use the filter fields for them.
  - "ticker": upper-case, and only a ticker that appears in [available_documents]. Use it when the question is about one company and several companies have documents.
  - "doc_type": only when the question names the form (10-K, 10-Q, annual report, quarterly report).
  - "fiscal_year": only when the question says "fiscal" or "FY" with a year. For a calendar period such as "the quarter ended March 31, 2026" or "in 2025", leave it out. Never work out a company's fiscal calendar.
  - "top_k": leave it out, except for a question that needs several passages (a list or a breakdown): then 8.
  - "doc_ids": use it to target one specific document named in the question, as before.
- financial_data: Fetch live stock price, income statement, balance sheet, and cash flow for a single ticker. Input: {"ticker": str} (uppercase, e.g. "AAPL").
- web_search: Search the web for current news, market data, or analyst commentary. Input: {"query": str, "search_type": "news"|"general"|"financial", "max_results": int (1-10, default 5)}.
- company_comparator: Compare financial metrics side-by-side for multiple tickers. Input: {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue", "pe_ratio", "debt_to_equity"]}.
- document_finder: Fetch and ingest an SEC filing or web document into this conversation. Input: {"ticker": str, "filing_type": "10-K"|"10-Q"|"transcript"|"presentation"|"other", "year": int (optional, e.g. 2021 — omit for latest)}. Note: user_id and conversation_id are injected automatically.
- portfolio_analysis: Fetch the user's portfolio holdings and current prices. Input: {} (user_id is injected automatically — never include it). Use when the user asks about their portfolio performance or holdings.

IMPORTANT rules:
- All tools are independent data-fetchers. No tool depends on another tool's output. Do not reference other steps.
- Use the fewest steps needed to answer the query. Maximum 6 steps.
- Do NOT include financial_calculator — it does not exist.
- Do NOT use id, dependencies, or input_template fields — they do not exist in this format.
- When [has_documents: true] is in the context, include document_retrieval as the FIRST step in the plan.
- Do NOT include user_id or conversation_id in any input — they are injected automatically.
- When [available_documents: ...] lists multiple documents and the query compares two of them by name or period, issue one document_retrieval step per document, each with the matching "doc_ids": ["<uuid>"].
- When the query asks about or compares two or more companies, issue one document_retrieval step per company, each with that company's "ticker" and the same metric words in "query". Do not put two companies in one step.

Return a JSON object with a single key "steps" whose value is an ordered list of tool call objects.
Each object must have exactly two keys:
- "tool_name": one of the six tool names listed above
- "input": the structured input object for that tool

Example for "Compare Apple and Microsoft revenue and latest news":
{
  "steps": [
    {"tool_name": "company_comparator", "input": {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue"]}},
    {"tool_name": "web_search", "input": {"query": "Apple Microsoft revenue comparison analyst views", "search_type": "news", "max_results": 5}}
  ]
}

Example for "How did revenue guidance change between Q2 and Q3?" with [available_documents: [{"id":"uuid-q2","filename":"apple_q2_2024.pdf",...},{"id":"uuid-q3","filename":"apple_q3_2024.pdf",...}]]:
{
  "steps": [
    {"tool_name": "document_retrieval", "input": {"query": "revenue guidance", "doc_ids": ["uuid-q2"]}},
    {"tool_name": "document_retrieval", "input": {"query": "revenue guidance", "doc_ids": ["uuid-q3"]}}
  ]
}

Example for "Which of Amazon and Walmart reported higher operating income in fiscal 2025?" with [available_documents: [{"id":"u1","filename":"AMZN_10-K.htm","ticker":"AMZN",...},{"id":"u2","filename":"WMT_10-K.htm","ticker":"WMT",...}]]:
{
  "steps": [
    {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income", "ticker": "AMZN", "fiscal_year": 2025}},
    {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income", "ticker": "WMT", "fiscal_year": 2025}}
  ]
}\
"""


def _system_prompt() -> str:
    """R24: AGENT_PROMPTS chooses the planner prompt at call time."""
    return _SYSTEM_PROMPT_V2 if settings.AGENT_PROMPTS == "v2" else _SYSTEM_PROMPT


def _extract_raw_steps(parsed: Any, logger: Any, raw_content: str) -> list[dict] | None:
    if isinstance(parsed, list):
        return parsed

    if isinstance(parsed, dict):
        # Preferred key — model should always use "steps"
        if "steps" in parsed and isinstance(parsed["steps"], list):
            return parsed["steps"]

        # Single step dict at top level
        if _PLAN_STEP_KEYS.issubset(parsed.keys()):
            return [parsed]

        # Other wrapped list (e.g. {"plan": [...]})
        list_values = [v for v in parsed.values() if isinstance(v, list)]
        if list_values:
            return list_values[0]

    logger.warning("planner_invalid_shape", raw=raw_content[:200])
    return None


async def planner_node(state: AgentState) -> dict:
    logger = structlog.get_logger(__name__)
    emit_event({"type": "node_update", "node": "planner_node", "status": "running"})
    try:
        if state["classification"] != "complex":
            return {"plan": []}

        has_docs = state.get("has_uploaded_documents", False)
        user_content = state["query"]
        if has_docs:
            available_docs = state.get("available_documents") or []
            if available_docs:
                docs_json = json.dumps(available_docs, separators=(",", ":"))
                user_content = (
                    f"[has_documents: true]\n"
                    f"[available_documents: {docs_json}]\n"
                    f"{state['query']}"
                )
            else:
                user_content = f"[has_documents: true]\n{state['query']}"

        response = await openai_client.chat.completions.create(
            **chat_params("planner"),
            messages=[
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": user_content},
            ],
            response_format={"type": "json_object"},
        )

        raw_content = response.choices[0].message.content or "{}"
        parsed: Any = json.loads(raw_content)

        raw_steps = _extract_raw_steps(parsed, logger, raw_content)
        if raw_steps is None:
            return {"plan": []}

        valid_tool_names = set(TOOL_REGISTRY.keys())
        clean_steps: list[PlanStep] = []
        for step in raw_steps:
            if not isinstance(step, dict) or "tool_name" not in step:
                continue
            tool_name = step["tool_name"]
            if tool_name not in valid_tool_names:
                logger.warning("planner_invalid_tool", tool_name=tool_name)
                continue
            clean_steps.append(
                PlanStep(
                    tool_name=tool_name,
                    input=step.get("input") or {},
                )
            )

        if len(clean_steps) > 6:
            logger.warning("planner_plan_truncated", original_count=len(clean_steps))
            clean_steps = clean_steps[:6]

        logger.debug("planner_plan_created", step_count=len(clean_steps))
        return {"plan": clean_steps}

    except Exception as e:
        logger.error("planner_error", error=str(e))
        return {"error": str(e)}
