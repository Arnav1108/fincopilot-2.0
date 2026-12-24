from __future__ import annotations

import json

import structlog
from pydantic import ValidationError

from app.agent.state import AgentState
from app.agent.stream_context import emit_event
from app.config import settings
from app.services.llm_params import chat_params
from app.services.openai_client import openai_client
from app.schemas.tools.company_comparator import CompanyComparatorInput
from app.schemas.tools.document_finder import DocumentFinderInput
from app.schemas.tools.document_retrieval import DocumentRetrievalInput
from app.schemas.tools.financial_data import FinancialDataInput
from app.schemas.tools.portfolio_analysis import PortfolioAnalysisInput
from app.schemas.tools.web_search import WebSearchInput
from app.tools import TOOL_REGISTRY

_TOOL_INPUT_MODELS = {
    "company_comparator": CompanyComparatorInput,
    "document_finder": DocumentFinderInput,
    "document_retrieval": DocumentRetrievalInput,
    "financial_data": FinancialDataInput,
    "portfolio_analysis": PortfolioAnalysisInput,
    "web_search": WebSearchInput,
}

_SYSTEM_PROMPT = """\
You are a tool selector for a financial research assistant. Given the user's query, select the single most appropriate tool to answer it, or return null if no tool is needed.

Available tools:
- document_retrieval: Search through the user's ingested documents using semantic search. Input: {"query": str, "doc_ids": ["<uuid>"] (optional)}. Use this when the user asks about content in their uploaded documents. Accepts an optional "doc_ids" list to target one specific document when the user's question refers to a named document from [available_documents]. If a comparison requires two targeted retrievals, do not select this tool — the query must be routed as complex.
- financial_data: Fetch live stock price, income statement, balance sheet, and cash flow for a single ticker. Input: {"ticker": str} (uppercase, e.g. "AAPL"). Use for single-company financial lookups.
- web_search: Search the web for current news, market data, or analyst commentary. Input: {"query": str, "search_type": "news"|"general"|"financial", "max_results": int (1-10, default 5)}.
- company_comparator: Compare financial metrics side-by-side for multiple tickers. Input: {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue", "pe_ratio"]}. Use when comparing metrics across 2+ companies (but only one category of metrics).
- document_finder: Fetch and ingest an SEC filing or web document into this conversation. Input: {"ticker": str, "filing_type": "10-K"|"10-Q"|"transcript"|"presentation"|"other", "year": int (optional, e.g. 2021 — omit for latest)}. Note: user_id and conversation_id are injected automatically.
- portfolio_analysis: Fetch the user's portfolio holdings from the database and retrieve current prices via yfinance. Returns total portfolio value, per-holding breakdown (ticker, shares, current price, gain/loss), and top gainers/losers. Input: {} (user context is injected automatically — never pass user_id). Use when the user asks about their portfolio, holdings, portfolio performance, or which stocks they own.

Rules:
- Select exactly ONE tool, or null if no tool is needed.
- Return null for: pure definitions ("what is a P/E ratio?"), conceptual explanations, general financial knowledge, or questions the model can answer from its own knowledge without live data.
- When the context includes [has_documents: true], PREFER document_retrieval for questions about the document content.
- Do NOT select financial_calculator — it does not exist.
- Do NOT select multiple tools — only one.
- Do NOT include user_id or conversation_id in the input object — they are injected automatically.

Return a JSON object with exactly these two keys:
{"tool_name": <one of the six tool names, or null>, "input": <structured input object, or {} if null>}

Examples:
Query: "What is Apple's current stock price?" → {"tool_name": "financial_data", "input": {"ticker": "AAPL"}}
Query: "Explain what a P/E ratio is" → {"tool_name": null, "input": {}}
Query: "What happened to Tesla this week?" → {"tool_name": "web_search", "input": {"query": "Tesla stock news this week", "search_type": "news", "max_results": 5}}
Query: "[has_documents: true]\\nWhat does the document say about risks?" → {"tool_name": "document_retrieval", "input": {"query": "risks"}}
Query: "[has_documents: true]\\n[available_documents: [{\"id\":\"uuid-q2\",\"filename\":\"apple_q2.pdf\",...},...]]\\nWhat does the Q2 filing say about iPhone margins?" → {"tool_name": "document_retrieval", "input": {"query": "iPhone margins", "doc_ids": ["uuid-q2"]}}
Query: "Get Apple's latest 10-K" → {"tool_name": "document_finder", "input": {"ticker": "AAPL", "filing_type": "10-K"}}
Query: "Fetch Apple 10-K 2021" → {"tool_name": "document_finder", "input": {"ticker": "AAPL", "filing_type": "10-K", "year": 2021}}
Query: "How is my portfolio doing?" → {"tool_name": "portfolio_analysis", "input": {}}
Query: "Which of my holdings is performing best?" → {"tool_name": "portfolio_analysis", "input": {}}
Query: "What is my total portfolio value?" → {"tool_name": "portfolio_analysis", "input": {}}\
"""

# Agent v2 (spec R24; plan A8 and Appendix C): v1 with the document_retrieval line
# replaced, its comparison sentence replaced by one rule, and two examples appended.
# Chosen by AGENT_PROMPTS=v2 at call time; v1 above is unchanged.
_SYSTEM_PROMPT_V2 = """\
You are a tool selector for a financial research assistant. Given the user's query, select the single most appropriate tool to answer it, or return null if no tool is needed.

Available tools:
- document_retrieval: Search through the user's ingested documents. Input: {"query": str, "doc_ids": ["<uuid>"] (optional), "ticker": str (optional), "doc_type": "10-K"|"10-Q" (optional), "fiscal_year": int (optional), "top_k": int (optional, 1-10, default 5)}. Use this when the user asks about content in their uploaded or ingested documents. "query" is a keyword search phrase of 3-12 words in the vocabulary of the filing (line-item and section names such as "net sales" or "research and development expense"), not the question; leave company names, tickers and years out of it. "doc_ids" targets one document named in the question from [available_documents]. "ticker" (upper-case, only a ticker listed in [available_documents]) restricts the search to one company. "doc_type" only when the question names the form. "fiscal_year" only when the question says "fiscal" or "FY" with a year; never for a calendar period; never work out a company's fiscal calendar. Leave "top_k" out.
- financial_data: Fetch live stock price, income statement, balance sheet, and cash flow for a single ticker. Input: {"ticker": str} (uppercase, e.g. "AAPL"). Use for single-company financial lookups.
- web_search: Search the web for current news, market data, or analyst commentary. Input: {"query": str, "search_type": "news"|"general"|"financial", "max_results": int (1-10, default 5)}.
- company_comparator: Compare financial metrics side-by-side for multiple tickers. Input: {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue", "pe_ratio"]}. Use when comparing metrics across 2+ companies (but only one category of metrics).
- document_finder: Fetch and ingest an SEC filing or web document into this conversation. Input: {"ticker": str, "filing_type": "10-K"|"10-Q"|"transcript"|"presentation"|"other", "year": int (optional, e.g. 2021 — omit for latest)}. Note: user_id and conversation_id are injected automatically.
- portfolio_analysis: Fetch the user's portfolio holdings from the database and retrieve current prices via yfinance. Returns total portfolio value, per-holding breakdown (ticker, shares, current price, gain/loss), and top gainers/losers. Input: {} (user context is injected automatically — never pass user_id). Use when the user asks about their portfolio, holdings, portfolio performance, or which stocks they own.

Rules:
- Select exactly ONE tool, or null if no tool is needed.
- Return null for: pure definitions ("what is a P/E ratio?"), conceptual explanations, general financial knowledge, or questions the model can answer from its own knowledge without live data.
- When the context includes [has_documents: true], PREFER document_retrieval for questions about the document content.
- If the question compares two or more companies, still select document_retrieval once, with the metric words in "query" and no "ticker"; the system searches each company separately.
- Do NOT select financial_calculator — it does not exist.
- Do NOT select multiple tools — only one.
- Do NOT include user_id or conversation_id in the input object — they are injected automatically.

Return a JSON object with exactly these two keys:
{"tool_name": <one of the six tool names, or null>, "input": <structured input object, or {} if null>}

Examples:
Query: "What is Apple's current stock price?" → {"tool_name": "financial_data", "input": {"ticker": "AAPL"}}
Query: "Explain what a P/E ratio is" → {"tool_name": null, "input": {}}
Query: "What happened to Tesla this week?" → {"tool_name": "web_search", "input": {"query": "Tesla stock news this week", "search_type": "news", "max_results": 5}}
Query: "[has_documents: true]\\nWhat does the document say about risks?" → {"tool_name": "document_retrieval", "input": {"query": "risks"}}
Query: "[has_documents: true]\\n[available_documents: [{\"id\":\"uuid-q2\",\"filename\":\"apple_q2.pdf\",...},...]]\\nWhat does the Q2 filing say about iPhone margins?" → {"tool_name": "document_retrieval", "input": {"query": "iPhone margins", "doc_ids": ["uuid-q2"]}}
Query: "Get Apple's latest 10-K" → {"tool_name": "document_finder", "input": {"ticker": "AAPL", "filing_type": "10-K"}}
Query: "Fetch Apple 10-K 2021" → {"tool_name": "document_finder", "input": {"ticker": "AAPL", "filing_type": "10-K", "year": 2021}}
Query: "How is my portfolio doing?" → {"tool_name": "portfolio_analysis", "input": {}}
Query: "Which of my holdings is performing best?" → {"tool_name": "portfolio_analysis", "input": {}}
Query: "What is my total portfolio value?" → {"tool_name": "portfolio_analysis", "input": {}}
Query: "[has_documents: true]\\n[available_documents: [{\"id\":\"u1\",\"filename\":\"WMT_10-K.htm\",\"ticker\":\"WMT\",...},{\"id\":\"u2\",\"filename\":\"AMZN_10-K.htm\",\"ticker\":\"AMZN\",...}]]\\nWhat was Walmart's inventory balance at the end of fiscal 2025?" → {"tool_name": "document_retrieval", "input": {"query": "merchandise inventories balance sheet", "ticker": "WMT", "fiscal_year": 2025}}
Query: "[has_documents: true]\\n[available_documents: [...]]\\nWhich had higher operating income, Walmart or Amazon?" → {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income"}}\
"""


def _system_prompt() -> str:
    """R24: AGENT_PROMPTS chooses the selector prompt at call time."""
    return _SYSTEM_PROMPT_V2 if settings.AGENT_PROMPTS == "v2" else _SYSTEM_PROMPT


async def tool_selector_node(state: AgentState) -> dict:
    logger = structlog.get_logger(__name__).bind(
        conversation_id=state.get("conversation_id"),
    )
    emit_event({"type": "node_update", "node": "tool_selector_node", "status": "running"})
    try:
        if state["classification"] != "simple":
            return {"plan": []}

        user_message = state["query"]
        if state.get("has_uploaded_documents"):
            available_docs = state.get("available_documents") or []
            if available_docs:
                docs_json = json.dumps(available_docs, separators=(",", ":"))
                user_message = (
                    f"[has_documents: true]\n"
                    f"[available_documents: {docs_json}]\n"
                    f"{state['query']}"
                )
            else:
                user_message = f"[has_documents: true]\n{state['query']}"

        response = await openai_client.chat.completions.create(
            **chat_params("tool_selector"),
            messages=[
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": user_message},
            ],
            response_format={"type": "json_object"},
        )

        raw_content = response.choices[0].message.content or "{}"
        parsed = json.loads(raw_content)

        tool_name = parsed.get("tool_name") or None
        tool_input: dict = parsed.get("input") or {}

        if not tool_name:
            logger.debug("tool_selector_no_tool", query_length=len(state["query"]))
            return {"plan": []}

        if tool_name not in TOOL_REGISTRY:
            logger.warning("tool_selector_invalid_tool", tool_name=tool_name)
            return {"plan": []}

        if tool_name in ("document_retrieval", "document_finder"):
            tool_input["user_id"] = state["user_id"]
            tool_input["conversation_id"] = state["conversation_id"]
        if tool_name == "portfolio_analysis":
            tool_input["user_id"] = state["user_id"]

        try:
            validated = _TOOL_INPUT_MODELS[tool_name].model_validate(tool_input)
        except ValidationError as e:
            logger.warning("tool_selector_input_invalid", tool_name=tool_name, error=str(e))
            return {"plan": []}

        logger.debug("tool_selector_selected", tool_name=tool_name)
        return {"plan": [{"tool_name": tool_name, "input": validated.model_dump(mode="json")}]}

    except Exception as e:
        logger.error("tool_selector_error", error=str(e))
        return {"error": str(e)}
