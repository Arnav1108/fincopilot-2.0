"""Query understanding: the rewriter step (agent-v2 spec R7-R11, R53; plan P3-4, decisions Q1, Q5, Q10).

One LLM call per retrieval call the executor is about to make, only when a ``QUERY_*``
flag is on. It returns up to three keyword queries and per-company filters; it never
answers the question. Any failure gives the empty result, and the executor then uses
the original query (R10).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any

import structlog

from app.config import settings
from app.models.document import DocumentType
from app.schemas.tools.document_retrieval import normalise_doc_type, normalise_ticker
from app.services.llm_params import chat_params
from app.services.openai_client import openai_client

MAX_KEYWORD_QUERIES = 3
MAX_ENTITIES = 4
MAX_QUERY_CHARS = 200
FISCAL_YEAR_RANGE = (1990, 2100)
_FORM_TYPES = {DocumentType.filing_10k: "10-K", DocumentType.filing_10q: "10-Q"}

_SYSTEM_PROMPT_REWRITER = """\
You are the query-understanding step of a search engine over financial filings (10-K and 10-Q). You receive a user's question, the search text the system would use today, and the companies that have documents in this conversation. You return better search text and filters. You never answer the question.

The input has these lines:
Question: the user's question
Search text: the text that would be searched today
Companies: comma-separated tickers that have documents here, or "none"
Filing types: comma-separated form types here, or "unknown"

Return one JSON object with exactly these keys:
{"keyword_queries": [string], "entities": [{"ticker": string or null, "fiscal_year": integer or null, "form_type": "10-K" or "10-Q" or null, "keyword_queries": [string]}]}

Rules:
1. keyword_queries: one to three search phrases, best first. Each is 3 to 12 words that would appear in the passage that answers the question. Use the filing's own vocabulary: line-item names and section words (for example "net sales", "goodwill impairment", "Item 1A risk factors"). Drop question words ("how many", "what was"), company names, tickers, years and period names, because filters handle them. Keep every word that tells one metric from another: "research and development expense" must not become "expense". Never copy more than 12 words from the question. Give a second or third phrase only when the filing could word the item differently (for example "merchandise inventories" and "inventories, net"); do not repeat a phrase with small changes.
2. entities: one entry per distinct company the question asks about, in the order the question mentions them; an empty list when no company is named.
   - ticker: copy it from the Companies list; if the company is not in that list, use null. Never invent or guess a ticker.
   - fiscal_year: set it only when the question states a fiscal year explicitly ("fiscal 2025", "FY2025"). For a calendar period ("the quarter ended March 31", "full-year 2024", "in 2024") or no period, use null. Never work out a company's fiscal calendar yourself.
   - form_type: "10-K" only when the question says 10-K, annual report or "for the year"; "10-Q" only when it says 10-Q, quarterly report or "for the quarter"; otherwise null.
   - keyword_queries: one to three phrases for this company alone (apply rule 1, leave out the other companies).
3. When the question compares companies, give one entity per company, each with the same metric words.
4. Output the JSON object only.

Example 1
Question: What was Walmart's operating income in fiscal 2025?
Search text: What was Walmart's operating income in fiscal 2025?
Companies: WMT, AMZN
Filing types: 10-K, 10-Q
{"keyword_queries":["operating income consolidated statements of income"],"entities":[{"ticker":"WMT","fiscal_year":2025,"form_type":null,"keyword_queries":["operating income consolidated statements of income"]}]}

Example 2
Question: Which had higher total revenue in the quarter ended March 31, 2026, Amazon or Intel?
Search text: total revenue quarter ended March 31, 2026 Amazon Intel
Companies: AMZN, INTC
Filing types: 10-Q
{"keyword_queries":["total net sales revenue quarter"],"entities":[{"ticker":"AMZN","fiscal_year":null,"form_type":null,"keyword_queries":["total net sales quarter"]},{"ticker":"INTC","fiscal_year":null,"form_type":null,"keyword_queries":["net revenue quarter"]}]}

Example 3
Question: What does the filing say about supply chain disruption?
Search text: supply chain disruption
Companies: none
Filing types: unknown
{"keyword_queries":["supply chain disruption suppliers risk factors","dependence on suppliers"],"entities":[]}"""


@dataclass(frozen=True)
class Entity:
    ticker: str | None
    fiscal_year: int | None
    form_type: str | None  # "10-K", "10-Q" or None
    keyword_queries: tuple[str, ...] = ()


@dataclass(frozen=True)
class Understanding:
    keyword_queries: tuple[str, ...] = ()
    entities: tuple[Entity, ...] = ()
    failed: bool = False


EMPTY = Understanding()


def _tickers(available_documents: list[dict] | None) -> list[str]:
    out: list[str] = []
    for doc in available_documents or []:
        ticker = normalise_ticker(doc.get("ticker"))
        if ticker and ticker not in out:
            out.append(ticker)
    return out


def _doc_types(available_documents: list[dict] | None) -> list[str]:
    out: list[str] = []
    for doc in available_documents or []:
        value = doc.get("doc_type")
        if value and str(value) not in out:
            out.append(str(value))
    return out


def build_user_message(question: str, search_text: str, available_documents: list[dict] | None) -> str:
    """The R8 input, four lines (no HyDE line, Q5). No document text, chunk or history (R11)."""
    tickers = _tickers(available_documents)
    types = _doc_types(available_documents)
    return (
        f"Question: {question}\n"
        f"Search text: {search_text}\n"
        f"Companies: {', '.join(tickers) if tickers else 'none'}\n"
        f"Filing types: {', '.join(types) if types else 'unknown'}"
    )


def _cut(text: str) -> str:
    """Trimmed; longer than 200 characters is cut at the last word boundary before 200."""
    text = " ".join(text.split())
    if len(text) <= MAX_QUERY_CHARS:
        return text
    head = text[:MAX_QUERY_CHARS]
    if text[MAX_QUERY_CHARS] != " " and " " in head:
        head = head.rsplit(" ", 1)[0]
    return head.strip()


def _queries(value: Any) -> tuple[str, ...]:
    """Validated keyword queries: strings, cut, no empties, no case-insensitive duplicates, <= 3."""
    if not isinstance(value, list):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = _cut(item)
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return tuple(out[:MAX_KEYWORD_QUERIES])


def _entity(raw: Any, allowed: set[str]) -> Entity | None:
    if not isinstance(raw, dict):
        return None
    ticker = normalise_ticker(raw.get("ticker")) if isinstance(raw.get("ticker"), str) else None
    year = raw.get("fiscal_year")
    valid_year = isinstance(year, int) and not isinstance(year, bool)
    valid_year = valid_year and FISCAL_YEAR_RANGE[0] <= year <= FISCAL_YEAR_RANGE[1]
    form = raw.get("form_type")
    form_type = _FORM_TYPES.get(normalise_doc_type(form)) if isinstance(form, str) else None
    return Entity(
        ticker=ticker if ticker in allowed else None,
        fiscal_year=year if valid_year else None,
        form_type=form_type,
        keyword_queries=_queries(raw.get("keyword_queries")),
    )


def parse_reply(content: str | None, available_documents: list[dict] | None) -> Understanding:
    """R9 as amended (Q10). Raises ValueError for a reply that is not a JSON object."""
    parsed = json.loads(content or "")
    if not isinstance(parsed, dict):
        raise ValueError("reply is not a JSON object")
    allowed = set(_tickers(available_documents))
    raw_entities = parsed.get("entities") if isinstance(parsed.get("entities"), list) else []
    if len(raw_entities) > MAX_ENTITIES:
        structlog.get_logger(__name__).warning("query_understanding_entities_truncated",
                                               entity_count=len(raw_entities), kept=MAX_ENTITIES)
    entities = [e for e in (_entity(r, allowed) for r in raw_entities[:MAX_ENTITIES]) if e is not None]
    return Understanding(keyword_queries=_queries(parsed.get("keyword_queries")), entities=tuple(entities))


# R49 / plan P3-4b: an eval-only injection point (run_answers --rewrite-cache), like
# retrieval._embed_query. Maps cache_key(...) to the raw reply text; production leaves it None.
_cache: MutableMapping[str, str] | None = None


def cache_key(question: str, search_text: str, available_documents: list[dict] | None) -> str:
    """sha256 of question, search text, tickers, prompt SHA, model and effort (no hyde part, Q5)."""
    prompt_sha = hashlib.sha256(_SYSTEM_PROMPT_REWRITER.encode("utf-8")).hexdigest()
    parts = (question, search_text, ",".join(_tickers(available_documents)), prompt_sha,
             settings.REWRITER_MODEL, settings.REWRITER_REASONING_EFFORT)
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


async def _reply(question: str, search_text: str, available_documents: list[dict] | None) -> str | None:
    response = await asyncio.wait_for(
        openai_client.chat.completions.create(
            **chat_params("rewriter"),
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT_REWRITER},
                {"role": "user", "content": build_user_message(question, search_text, available_documents)},
            ],
            response_format={"type": "json_object"},
        ),
        timeout=settings.QUERY_UNDERSTAND_TIMEOUT_S,
    )
    return response.choices[0].message.content


async def understand(question: str, search_text: str, available_documents: list[dict] | None) -> Understanding:
    """One rewriter call (R7-R10). Never raises; a failure logs a WARNING with the error type only.

    With ``_cache`` installed, a hit makes no call; a miss calls and stores the reply
    when it parses (a failed reply is not cached).
    """
    logger = structlog.get_logger(__name__)
    started = time.monotonic()
    cache = _cache
    key = cache_key(question, search_text, available_documents) if cache is not None else None
    hit = key is not None and key in cache
    logger.debug("query_understanding_started", cache_hit=hit)
    try:
        content = cache[key] if hit else await _reply(question, search_text, available_documents)
        result = parse_reply(content, available_documents)
        if cache is not None and not hit:
            cache[key] = content
    except Exception as exc:  # noqa: BLE001 - R10: the turn never fails because of this module
        logger.warning("query_understanding_failed", error_type=type(exc).__name__)
        return Understanding(failed=True)
    logger.debug(
        "query_understanding_completed",
        entity_count=len(result.entities),
        keyword_count=len(result.keyword_queries),
        latency_ms=round((time.monotonic() - started) * 1000.0, 1),
    )
    return result
