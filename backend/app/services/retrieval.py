from __future__ import annotations

import functools
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, overload

import langsmith
import langsmith.utils
import openai
import structlog
from pydantic import BaseModel
from sqlalchemy import Select, case, cast, column, false, func, literal, or_, select, table, true
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.document import Document, DocumentChunk, DocumentType
from app.schemas.document import ChunkResult
from app.schemas.tools.document_retrieval import normalise_ticker
from app.services.fts_terms import fts_terms as build_or_terms
from app.services.rerankers import RERANK_INSTRUCTION, RerankDoc, get_reranker
from app.services.rerankers.client import rerank_with_resilience
from app.services.rerankers.registry import effective_model

logger = structlog.get_logger(__name__)

RerankMode = Literal["passthrough", "applied", "fallback", "circuit_open", "skipped_empty"]
RerankErrorName = Literal["timeout", "http_429", "http_5xx", "http_4xx", "connection", "invalid_response"]

# Test and offline-mode injection point (req 91c): an httpx transport for the provider.
_rerank_transport: Any = None


class StageCandidate(BaseModel):
    """One candidate at one retrieval stage: its chunk id and that stage's score."""

    chunk_id: uuid.UUID
    score: float


class MergedCandidate(BaseModel):
    """One candidate of the fused pool, with the scores and ranks that placed it
    (spec req 76).

    ``dense_rank``/``fts_rank`` are the 1-based leg ranks (None when that leg did not
    find the chunk). ``cosine`` is set for every row, FTS-only rows included.
    ``fts_score`` is the raw ``ts_rank_cd``; ``fts_norm`` its min-max value over the
    FTS leg (``linear`` only). ``fusion_score`` is the linear hybrid score (the cosine
    when the FTS leg is empty) or the RRF sum; ``fusion_rank`` is the 1-based position
    in the fused pool.
    """

    chunk_id: uuid.UUID
    dense_rank: int | None
    fts_rank: int | None
    cosine: float
    fts_score: float | None
    fts_norm: float | None
    fusion_score: float
    fusion_rank: int


class RetrievalTrace(BaseModel):
    """Stage-by-stage record of one ``retrieve`` call (``return_trace=True`` only;
    spec reqs 75-77).

    Holds ids, scores, ranks, counts and timings only: never chunk content, the query
    text, FTS terms or the query vector.
    """

    top_k: int
    dense_k: int  # dense leg limit
    fts_k: int  # FTS leg limit
    rrf_k: int
    rerank_candidates: int  # fused pool size
    fusion: Literal["linear", "rrf"]
    fts_mode: Literal["and", "or"]
    vector: list[StageCandidate]  # dense leg in dense_rank order; score = cosine
    fts: list[StageCandidate]  # FTS leg in fts_rank order; score = raw ts_rank_cd
    fts_term_count: int | None  # None under FTS_MODE=and
    fts_terms_dropped: int | None  # None under FTS_MODE=and
    merged: list[MergedCandidate]  # the fused pool, in fusion_rank order
    fused_pre_truncation_count: int
    hnsw_ef_search: int | None  # the ef_search the prelude applied
    hnsw_iterative_scan: str | None  # "strict_order" when the prelude set it
    rerank_mode: RerankMode
    rerank_provider: str
    rerank_model: str
    rerank_instruction_sent: bool
    rerank_attempts: int
    rerank_error: RerankErrorName | None
    rerank_docs_sent: int
    rerank_header_sent: bool = False  # ingestion v2 req 44: a header went with at least one document
    rerank_docs_truncated: int = 0  # documents cut to RERANK_DOC_MAX_TOKENS (Q3)
    rerank_scores: list[StageCandidate]  # every score the provider returned, before the floor
    floor: float | None  # RERANK_FLOOR when it applied (applied mode only), else None
    floor_dropped: int
    final: list[StageCandidate]  # score = similarity_score
    timings_ms: dict[str, float]


@dataclass(frozen=True)
class RerankStep:
    """What the rerank step did (req 77), for the trace, the span and the log."""

    results: list[ChunkResult]
    mode: RerankMode
    provider: str
    model: str
    instruction_sent: bool = False
    attempts: int = 0
    error: RerankErrorName | None = None
    docs_sent: int = 0
    header_sent: bool = False
    docs_truncated: int = 0
    scores: tuple[StageCandidate, ...] = ()
    floor: float | None = None
    floor_dropped: int = 0


def _build_trace(
    *,
    top_k: int,
    dense_k: int,
    fts_k: int,
    pool_k: int,
    vector: list[StageCandidate],
    fts: list[StageCandidate],
    merged: list[MergedCandidate],
    fused_pre_truncation_count: int,
    rerank: RerankStep,
    final: list[StageCandidate],
    timings_ms: dict[str, float],
    fusion: Literal["linear", "rrf"],
    fts_mode: Literal["and", "or"],
    hnsw_ef_search: int,
    hnsw_iterative_scan: str | None,
    fts_term_count: int | None = None,
    fts_terms_dropped: int | None = None,
) -> RetrievalTrace:
    """Build the trace from the values the call used."""
    return RetrievalTrace(
        top_k=top_k,
        dense_k=dense_k,
        fts_k=fts_k,
        rrf_k=RRF_K,
        rerank_candidates=pool_k,
        fusion=fusion,
        fts_mode=fts_mode,
        vector=vector,
        fts=fts,
        fts_term_count=fts_term_count,
        fts_terms_dropped=fts_terms_dropped,
        merged=merged,
        fused_pre_truncation_count=fused_pre_truncation_count,
        hnsw_ef_search=hnsw_ef_search,
        hnsw_iterative_scan=hnsw_iterative_scan,
        rerank_mode=rerank.mode,
        rerank_provider=rerank.provider,
        rerank_model=rerank.model,
        rerank_instruction_sent=rerank.instruction_sent,
        rerank_attempts=rerank.attempts,
        rerank_error=rerank.error,
        rerank_docs_sent=rerank.docs_sent,
        rerank_header_sent=rerank.header_sent,
        rerank_docs_truncated=rerank.docs_truncated,
        rerank_scores=list(rerank.scores),
        floor=rerank.floor,
        floor_dropped=rerank.floor_dropped,
        final=final,
        timings_ms=timings_ms,
    )


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000.0


# Module-level references so tests can patch the tracing library.
_trace = langsmith.trace
_tracing_enabled = langsmith.utils.tracing_is_enabled

async def _embed_query(query: str) -> list[float]:
    """Embed one query: the only embedding call in retrieval (D12 injection point).

    ``_retrieve_v2`` looks this name up at call time, so ``evals.run_retrieval --offline``
    can replace it with ``evals.fakes.fake_embed``. Endpoint, key and model come from
    the ``EMBEDDING_*`` settings, read at call time (req 48 as amended by plan A22).
    """
    client = openai.AsyncOpenAI(**settings.embedding_client_kwargs())
    response = await client.embeddings.create(model=settings.EMBEDDING_MODEL_ID, input=[query])
    return response.data[0].embedding


class _RetrievalSpans:
    """Metadata-only LangSmith spans for one ``retrieve`` call.

    A parent ``retrieval`` span with children ``retrieval.embed``, ``retrieval.search``
    and ``retrieval.rerank`` (spec req 111). ``retrieval.search`` covers the dense leg,
    the FTS leg and the fusion; its outputs are the dense, FTS and fused counts, ids,
    scores and ranks, ``hnsw_ef_search_applied`` and ``latency_ms``. Inputs hold only
    ``top_k``, ``candidate_k``, ``query_length`` and ``doc_ids_count``; outputs hold
    only counts, chunk ids, scores, ranks, latencies and flags. Never the query text,
    chunk content, the query vector or the session.

    Does nothing (and makes no LangSmith call) unless tracing is enabled. Any error
    from the tracing library, or from building span payloads, is swallowed and logged
    once per call as ``retrieval_span_failed``; it never changes the retrieval result.
    """

    def __init__(self) -> None:
        self._failed = False
        self._open: list[tuple[str, Any, Any]] = []  # (name, context manager, run)
        self.enabled = bool(self._guard(_tracing_enabled, default=False))

    def _guard(self, fn: Callable[[], Any], default: Any = None) -> Any:
        try:
            return fn()
        except Exception as exc:
            if not self._failed:
                self._failed = True
                logger.warning("retrieval_span_failed", error=str(exc))
            return default

    def open(
        self, name: str, inputs: dict[str, Any] | None = None, metadata: dict[str, Any] | None = None
    ) -> None:
        if not self.enabled:
            return

        def _open() -> None:
            cm = _trace(name, run_type="chain", inputs=inputs or {}, metadata=metadata or {})
            run = cm.__enter__()
            self._open.append((name, cm, run))

        self._guard(_open)

    def close(self, name: str, outputs: Callable[[], dict[str, Any]] | None = None) -> None:
        """End the innermost open span if it is ``name``; ``outputs`` is built lazily."""
        if not self._open or self._open[-1][0] != name:
            return
        _, cm, run = self._open.pop()

        def _close() -> None:
            try:
                run.end(outputs=outputs() if outputs else {})
            finally:
                cm.__exit__(None, None, None)

        self._guard(_close)

    def abort(self, exc: BaseException) -> None:
        """End every open span after ``exc``. Records only the exception type, since
        a DB error's message can carry statement parameters (the query text)."""
        while self._open:
            _, cm, run = self._open.pop()

            def _close() -> None:
                try:
                    run.end(error=type(exc).__name__)
                finally:
                    cm.__exit__(None, None, None)

            self._guard(_close)


def _ids_and_scores(pairs: list[tuple[uuid.UUID, float]]) -> dict[str, Any]:
    return {
        "count": len(pairs),
        "chunk_ids": [str(cid) for cid, _ in pairs],
        "scores": [float(score) for _, score in pairs],
    }


def _ranked(pairs: list[tuple[uuid.UUID, float]]) -> dict[str, Any]:
    """``_ids_and_scores`` plus 1-based ranks, for one stage of ``retrieval.search``."""
    return {**_ids_and_scores(pairs), "ranks": list(range(1, len(pairs) + 1))}


# Retrieval v2 constants (req 28). With FUSION=rrf the legs are limited to DENSE_K /
# FTS_K; with FUSION=linear each leg and the fused pool are top_k * LINEAR_POOL_MULTIPLIER
# (Phase 0's pool, on purpose). hnsw.ef_search = max(HNSW_EF_SEARCH, dense leg limit).
DENSE_K = 100
FTS_K = 100
RRF_K = 60
HNSW_EF_SEARCH = 100
LINEAR_POOL_MULTIPLIER = 3

def _build_chunk_result(chunk: DocumentChunk, doc: Document, score: float) -> ChunkResult:
    stored = chunk.chunk_metadata or {}
    return ChunkResult(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        similarity_score=score,
        content=chunk.content,
        metadata={
            **stored,
            "doc_filename": doc.filename,
            "doc_ticker": doc.ticker,
            "doc_type": doc.doc_type.value if doc.doc_type else None,
            "doc_filing_date": doc.filing_date.isoformat() if doc.filing_date else None,
            # Ingestion v2 req 45: chunker fields, null when absent (v1 chunks).
            "section": chunk.section,
            "section_title": stored.get("section_title"),
            "chunk_type": chunk.chunk_type,
            "context_header": chunk.context_header,
            "fiscal_year": chunk.fiscal_year,
            "fiscal_period": chunk.fiscal_period,
            "chunker_version": chunk.chunker_version,
            "page": stored.get("page"),
        },
        document_filename=doc.filename,
        document_type=doc.doc_type.value if doc.doc_type else None,
    )


# ── pgvector version (spec req 37) ─────────────────────────────────────────

ITERATIVE_SCAN_MIN_VERSION = (0, 8, 0)
_PG_EXTENSION = table("pg_extension", column("extname"), column("extversion"))
_pgvector_version: tuple[int, ...] | None = None
_iterative_scan_warned = False


def _parse_version(text_version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text_version.split(".") if part.isdigit())


async def detect_pgvector(db: AsyncSession) -> tuple[int, ...]:
    """Read pgvector's version on *db* and cache it for the process (spec req 37, R9).

    Called at startup (API lifespan, eval runners); logs ``pgvector_version_detected``,
    and WARNING ``hnsw_iterative_scan_unavailable`` once per process when the version
    is below 0.8.0 (only ``hnsw.ef_search`` is set then).
    """
    global _pgvector_version, _iterative_scan_warned
    version = func.coalesce(func.max(_PG_EXTENSION.c.extversion), "0")
    found = (await db.execute(select(version).where(_PG_EXTENSION.c.extname == "vector"))).scalar_one()
    _pgvector_version = _parse_version(found)
    available = _pgvector_version >= ITERATIVE_SCAN_MIN_VERSION
    logger.info("pgvector_version_detected", version=found, iterative_scan=available)
    if not available and not _iterative_scan_warned:
        _iterative_scan_warned = True
        logger.warning("hnsw_iterative_scan_unavailable", version=found, required="0.8.0")
    return _pgvector_version


async def _iterative_scan_available(db: AsyncSession) -> bool:
    """Whether ``hnsw.iterative_scan`` exists (pgvector >= 0.8.0). When nothing detected
    the version yet (tests, a failed startup check), it is detected once on ``db``."""
    version = _pgvector_version if _pgvector_version is not None else await detect_pgvector(db)
    return version >= ITERATIVE_SCAN_MIN_VERSION


# ── Statement builders (spec reqs 35, 39-43; D1) ──────────────────────────
#
# Everything the caller supplies (ids, the query vector, the query text, filters) is a
# bind parameter. The only Python-side choice is which fixed fragments to include.


@dataclass(frozen=True)
class RetrievalFilters:
    """SQL filters applied to both legs (req 55). ``ticker`` is compared as given:
    callers pass it upper-cased and stripped."""

    doc_ids: tuple[uuid.UUID, ...] | None = None
    ticker: str | None = None
    form_type: DocumentType | None = None
    fiscal_year: int | None = None  # ingestion v2 req 42; set only when FISCAL_FILTER is not off
    fiscal_mode: str = "off"  # "lenient" keeps chunks with no fiscal year; "strict" does not


@dataclass(frozen=True)
class PreludeResult:
    ef_search: int
    iterative_scan: str | None  # "strict_order", or None when not set
    tickers: list[str]  # distinct lower-cased tickers of the conversation, sorted


@dataclass(frozen=True)
class SearchRow:
    """One fused-pool row of the search statement, in ``fusion_rank`` order."""

    chunk: DocumentChunk
    document: Document
    dense_rank: int | None
    fts_rank: int | None
    cosine: float  # 1 - cosine distance, for every row (req 42)
    fts_score: float | None  # raw ts_rank_cd
    fts_norm: float | None
    fusion_score: float
    fusion_rank: int


@dataclass(frozen=True)
class SearchResult:
    rows: list[SearchRow]
    dense: list[tuple[uuid.UUID, float]]  # dense leg in dense_rank order; cosine
    fts: list[tuple[uuid.UUID, float]]  # FTS leg in fts_rank order; raw ts_rank_cd
    fused_pre_truncation_count: int


def _scope_conditions(user_id: uuid.UUID, conversation_id: uuid.UUID, filters: RetrievalFilters | None) -> list:
    """The scope both legs share: user, conversation, an embedding, and the filters."""
    conditions = [
        DocumentChunk.user_id == user_id,
        DocumentChunk.conversation_id == conversation_id,
        DocumentChunk.embedding.is_not(None),
    ]
    if filters is not None:
        if filters.doc_ids:
            conditions.append(DocumentChunk.document_id.in_(list(filters.doc_ids)))
        if filters.ticker is not None:
            conditions.append(DocumentChunk.ticker == filters.ticker)
        if filters.form_type is not None:
            conditions.append(DocumentChunk.form_type == filters.form_type)
        if filters.fiscal_year is not None and filters.fiscal_mode == "strict":
            conditions.append(DocumentChunk.fiscal_year == filters.fiscal_year)
        elif filters.fiscal_year is not None and filters.fiscal_mode == "lenient":
            conditions.append(or_(DocumentChunk.fiscal_year == filters.fiscal_year,
                                  DocumentChunk.fiscal_year.is_(None)))
    return conditions


def _prelude_statement(
    user_id: uuid.UUID, conversation_id: uuid.UUID, *, ef_search: int, iterative_scan: bool
) -> Select:
    """Req 35: transaction-local HNSW settings plus the conversation's tickers, in one
    round trip. Always returns at least one row (``ticker`` NULL when there are none)."""
    settings_cols = [func.set_config("hnsw.ef_search", str(ef_search), True).label("ef_search")]
    if iterative_scan:
        settings_cols.append(func.set_config("hnsw.iterative_scan", "strict_order", True).label("iterative_scan"))
    cfg = select(*settings_cols).cte("cfg")
    tickers = (
        select(func.lower(Document.ticker).label("ticker"))
        .where(
            Document.user_id == user_id,
            Document.conversation_id == conversation_id,
            Document.ticker.is_not(None),
        )
        .distinct()
        .subquery("tickers")
    )
    return select(cfg, tickers.c.ticker).select_from(cfg.outerjoin(tickers, true()))


def dense_leg_statement(
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    query_vec: list[float],
    *,
    limit: int,
    filters: RetrievalFilters | None = None,
) -> Select:
    """Req 39: the dense leg, ordered by the distance alone so the HNSW index can serve
    it. Public: the harness EXPLAINs exactly this statement."""
    distance = DocumentChunk.embedding.cosine_distance(query_vec)
    return (
        select(DocumentChunk.id.label("id"), distance.label("distance"))
        .where(*_scope_conditions(user_id, conversation_id, filters))
        .order_by(distance)
        .limit(limit)
    )


def _search_statement(
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    query: str,
    query_vec: list[float],
    *,
    dense_k: int,
    fts_k: int,
    pool_k: int,
    fusion: Literal["linear", "rrf"] = "linear",
    fts_mode: Literal["and", "or"] = "and",
    filters: RetrievalFilters | None = None,
    or_terms: list[str] | None = None,
) -> Select:
    """Reqs 38-43: dense leg, FTS leg and fusion in one statement.

    Linear fusion (req 41a): ``alpha * cosine + (1 - alpha) * fts_norm`` with 0 for a
    side that did not find the chunk, ``fts_norm`` min-max over the FTS leg (1.0 when
    all values are equal), and the cosine alone when the FTS leg is empty. RRF (req
    41): ``1/(RRF_K + dense_rank) + 1/(RRF_K + fts_rank)``, 0 for a missing side;
    ``fts_norm`` is NULL. Ties break on the chunk id (D3). The first row also carries
    both legs as JSON (trace only).

    FTS query (req 41b): ``and`` is ``websearch_to_tsquery('english', :query)``; ``or``
    is ``to_tsquery('english', :tsq_text)`` over ``' | '.join(or_terms)`` (req 54), and
    an empty term list makes the FTS leg ``WHERE false`` (same statement shape, req 40).
    """
    if fusion not in ("linear", "rrf") or fts_mode not in ("and", "or"):
        raise ValueError(f"unsupported fusion/fts_mode: {fusion}/{fts_mode}")
    dense_raw = dense_leg_statement(user_id, conversation_id, query_vec, limit=dense_k, filters=filters).subquery(
        "dense_raw"
    )
    dense = select(
        dense_raw.c.id,
        (1 - dense_raw.c.distance).label("cosine"),
        func.row_number().over(order_by=(dense_raw.c.distance, dense_raw.c.id)).label("dense_rank"),
    ).cte("dense")

    fts_conditions = list(_scope_conditions(user_id, conversation_id, filters))
    if fts_mode == "or":
        tsq = func.to_tsquery("english", " | ".join(or_terms or []))
        if not or_terms:
            fts_conditions.append(false())
    else:
        tsq = func.websearch_to_tsquery("english", query)
    fts_score = cast(func.ts_rank_cd(DocumentChunk.content_tsv, tsq), DOUBLE_PRECISION)
    fts_raw = (
        select(DocumentChunk.id.label("id"), fts_score.label("fts_score"))
        .where(*fts_conditions, DocumentChunk.content_tsv.op("@@")(tsq))
        .order_by(fts_score.desc(), DocumentChunk.id)
        .limit(fts_k)
        .subquery("fts_raw")
    )
    fts = select(
        fts_raw.c.id,
        fts_raw.c.fts_score,
        func.row_number().over(order_by=(fts_raw.c.fts_score.desc(), fts_raw.c.id)).label("fts_rank"),
        func.min(fts_raw.c.fts_score).over().label("lo"),
        func.max(fts_raw.c.fts_score).over().label("hi"),
    ).cte("fts")

    if fusion == "rrf":
        one = literal(1.0, DOUBLE_PRECISION)
        fts_norm = literal(None, DOUBLE_PRECISION)
        fusion_score = func.coalesce(one / (RRF_K + dense.c.dense_rank), 0.0) + func.coalesce(
            one / (RRF_K + fts.c.fts_rank), 0.0
        )
    else:
        alpha = float(settings.HYBRID_SEARCH_ALPHA)
        fts_norm = case(
            (fts.c.id.is_(None), None),
            (fts.c.hi == fts.c.lo, literal(1.0, DOUBLE_PRECISION)),
            else_=(fts.c.fts_score - fts.c.lo) / (fts.c.hi - fts.c.lo),
        )
        fts_empty = select(func.count()).select_from(fts).scalar_subquery() == 0
        fusion_score = case(
            (fts_empty, dense.c.cosine),
            else_=literal(alpha, DOUBLE_PRECISION) * func.coalesce(dense.c.cosine, 0.0)
            + literal(1.0 - alpha, DOUBLE_PRECISION) * func.coalesce(fts_norm, 0.0),
        )
    scored = (
        select(
            func.coalesce(dense.c.id, fts.c.id).label("id"),
            dense.c.dense_rank,
            fts.c.fts_rank,
            fts.c.fts_score,
            fts_norm.label("fts_norm"),
            fusion_score.label("fusion_score"),
        )
        .select_from(dense.join(fts, dense.c.id == fts.c.id, full=True))
        .cte("scored")
    )
    pool = (
        select(
            scored,
            func.row_number().over(order_by=(scored.c.fusion_score.desc(), scored.c.id)).label("fusion_rank"),
            func.count().over().label("pre_count"),
        )
        .order_by(scored.c.fusion_score.desc(), scored.c.id)
        .limit(pool_k)
        .cte("pool")
    )

    dense_json = select(
        func.json_agg(aggregate_order_by(func.json_build_array(dense.c.id, dense.c.cosine), dense.c.dense_rank))
    ).scalar_subquery()
    fts_json = select(
        func.json_agg(aggregate_order_by(func.json_build_array(fts.c.id, fts.c.fts_score), fts.c.fts_rank))
    ).scalar_subquery()
    first = pool.c.fusion_rank == 1
    return (
        select(
            DocumentChunk,
            Document,
            pool.c.dense_rank,
            pool.c.fts_rank,
            (1 - DocumentChunk.embedding.cosine_distance(query_vec)).label("cosine"),
            pool.c.fts_score,
            pool.c.fts_norm,
            pool.c.fusion_score,
            pool.c.fusion_rank,
            pool.c.pre_count,
            case((first, dense_json), else_=None).label("dense_leg"),
            case((first, fts_json), else_=None).label("fts_leg"),
        )
        .select_from(pool)
        .join(DocumentChunk, DocumentChunk.id == pool.c.id)
        .join(Document, Document.id == DocumentChunk.document_id)
        .order_by(pool.c.fusion_rank)
    )


def _leg(value: Any) -> list[tuple[uuid.UUID, float]]:
    if value is None:
        return []
    items = json.loads(value) if isinstance(value, str) else value
    return [(uuid.UUID(cid), float(score)) for cid, score in items]


async def _run_prelude(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID, *, ef_search: int, iterative_scan: bool
) -> PreludeResult:
    rows = (
        await db.execute(_prelude_statement(user_id, conversation_id, ef_search=ef_search, iterative_scan=iterative_scan))
    ).all()
    first = rows[0]
    return PreludeResult(
        ef_search=int(first.ef_search),
        iterative_scan=first.iterative_scan if iterative_scan else None,
        tickers=sorted(r.ticker for r in rows if r.ticker is not None),
    )


async def _run_search(db: AsyncSession, statement: Select) -> SearchResult:
    rows = (await db.execute(statement)).all()
    if not rows:
        return SearchResult(rows=[], dense=[], fts=[], fused_pre_truncation_count=0)
    return SearchResult(
        rows=[
            SearchRow(
                chunk=r.DocumentChunk,
                document=r.Document,
                dense_rank=r.dense_rank,
                fts_rank=r.fts_rank,
                cosine=float(r.cosine),
                fts_score=None if r.fts_score is None else float(r.fts_score),
                fts_norm=None if r.fts_norm is None else float(r.fts_norm),
                fusion_score=float(r.fusion_score),
                fusion_rank=int(r.fusion_rank),
            )
            for r in rows
        ],
        dense=_leg(rows[0].dense_leg),
        fts=_leg(rows[0].fts_leg),
        fused_pre_truncation_count=int(rows[0].pre_count),
    )


class RetrievalService:
    @overload
    async def retrieve(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        query: str,
        top_k: int = 5,
        doc_ids: list[uuid.UUID] | None = None,
        *,
        ticker: str | None = None,
        form_type: DocumentType | None = None,
        fiscal_year: int | None = None,
        return_trace: Literal[False] = False,
    ) -> list[ChunkResult]: ...

    @overload
    async def retrieve(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        query: str,
        top_k: int = 5,
        doc_ids: list[uuid.UUID] | None = None,
        *,
        ticker: str | None = None,
        form_type: DocumentType | None = None,
        fiscal_year: int | None = None,
        return_trace: Literal[True],
    ) -> tuple[list[ChunkResult], RetrievalTrace]: ...

    async def retrieve(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        query: str,
        top_k: int = 5,
        doc_ids: list[uuid.UUID] | None = None,
        *,
        ticker: str | None = None,
        form_type: DocumentType | None = None,
        fiscal_year: int | None = None,
        return_trace: bool = False,
    ) -> list[ChunkResult] | tuple[list[ChunkResult], RetrievalTrace]:
        """Return up to ``min(top_k, RERANK_MAX)`` chunks for *query* scoped to a single
        conversation (spec reqs 29-30).

        Two statements run on *db*: a prelude that sets ``hnsw.ef_search`` (and
        ``hnsw.iterative_scan`` on pgvector >= 0.8.0) with ``set_config(..., true)``,
        then one search statement for the dense leg, the FTS leg and the fusion
        (``FUSION=linear``: ``alpha * cosine + (1 - alpha) * fts_norm``, the cosine
        alone when FTS finds nothing). The settings are transaction-local: they stay in
        effect on the caller's session until its transaction ends. Errors propagate.
        ``similarity_score`` is the cosine (D4); order is the fused order, or the
        cross-encoder's when it is enabled and succeeds.

        ``doc_ids``, ``ticker`` (stripped, upper-cased) and ``form_type`` restrict both
        legs in SQL (req 55). ``fiscal_year`` (ingestion v2 req 42) does too under
        ``FISCAL_FILTER``: ``lenient`` keeps the year's chunks and those with no year,
        ``strict`` only the year's; ``off`` ignores it and logs that.
        The Document table is always joined to populate attribution metadata on each chunk.

        With return_trace=True, returns (results, RetrievalTrace). The results are the
        same as with the default, which returns the list alone.

        When LangSmith tracing is enabled, the call is recorded as metadata-only spans
        (see _RetrievalSpans); tracing never changes the result.
        """
        spans = _RetrievalSpans()
        spans.open(
            "retrieval",
            inputs={
                "top_k": top_k,
                "candidate_k": top_k * LINEAR_POOL_MULTIPLIER,
                "query_length": len(query),
                "doc_ids_count": len(doc_ids) if doc_ids else 0,
            },
        )
        try:
            fiscal_mode = settings.FISCAL_FILTER
            if fiscal_year is not None and fiscal_mode == "off":
                logger.info("document_retrieval_filter_ignored", filter="fiscal_year", reason="flag_off")
            filters = RetrievalFilters(
                doc_ids=tuple(doc_ids) if doc_ids else None, ticker=normalise_ticker(ticker), form_type=form_type,
                fiscal_year=fiscal_year if fiscal_mode != "off" else None, fiscal_mode=fiscal_mode,
            )
            return await self._retrieve_v2(
                db, user_id, conversation_id, query, top_k, filters, return_trace=return_trace, spans=spans
            )
        except BaseException as exc:
            spans.abort(exc)
            raise

    async def _retrieve_v2(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        query: str,
        top_k: int,
        filters: RetrievalFilters,
        *,
        return_trace: bool,
        spans: _RetrievalSpans,
    ) -> list[ChunkResult] | tuple[list[ChunkResult], RetrievalTrace]:
        """The body of ``retrieve``; closes its spans on every normal return."""
        t_total = time.perf_counter()
        timings: dict[str, float] = {}
        logger.debug(
            "retrieval_called",
            user_id=str(user_id),
            conversation_id=str(conversation_id),
            query_length=len(query),
            top_k=top_k,
            doc_ids_filter_count=len(filters.doc_ids) if filters.doc_ids else 0,
            ticker_filter=filters.ticker is not None,
            form_type_filter=filters.form_type is not None,
            fiscal_year_filter=filters.fiscal_mode if filters.fiscal_year is not None else None,
        )

        embedding_model = settings.EMBEDDING_MODEL_ID
        spans.open("retrieval.embed", metadata={"model": embedding_model})
        t_stage = time.perf_counter()
        query_vec: list[float] = await _embed_query(query)
        timings["embed"] = _elapsed_ms(t_stage)
        spans.close(
            "retrieval.embed",
            lambda: {"model": embedding_model, "dims": len(query_vec), "latency_ms": timings["embed"]},
        )

        fusion, fts_mode = settings.FUSION, settings.FTS_MODE
        if fusion == "rrf":  # req 46: top_k affects only the final cut
            dense_k, fts_k, pool_k = DENSE_K, FTS_K, settings.RERANK_CANDIDATES
        else:  # req 28: Phase 0's pool, which depends on top_k
            dense_k = fts_k = pool_k = top_k * LINEAR_POOL_MULTIPLIER
        ef_search = max(HNSW_EF_SEARCH, dense_k)

        spans.open("retrieval.search")
        t_search = time.perf_counter()
        iterative = await _iterative_scan_available(db)
        prelude = await _run_prelude(db, user_id, conversation_id, ef_search=ef_search, iterative_scan=iterative)
        timings["prelude"] = _elapsed_ms(t_search)
        or_terms: list[str] | None = None
        fts_terms_dropped: int | None = None
        if fts_mode == "or":  # req 53: the conversation's tickers are extra stopwords
            or_terms, fts_terms_dropped = build_or_terms(query, set(prelude.tickers))
        t_stage = time.perf_counter()
        search = await _run_search(db, _search_statement(
            user_id, conversation_id, query, query_vec, dense_k=dense_k, fts_k=fts_k, pool_k=pool_k,
            fusion=fusion, fts_mode=fts_mode, filters=filters, or_terms=or_terms,
        ))
        timings["search"] = _elapsed_ms(t_stage)
        candidates = [_build_chunk_result(r.chunk, r.document, r.cosine) for r in search.rows]
        if fusion == "rrf":
            candidates = [
                c.model_copy(update={"rrf_rank": r.fusion_rank, "rrf_score": r.fusion_score})
                for c, r in zip(candidates, search.rows)
            ]
        spans.close(
            "retrieval.search",
            lambda: {
                "dense": _ranked(search.dense),
                "fts": _ranked(search.fts),
                "fused": _ranked([(r.chunk.id, r.fusion_score) for r in search.rows]),
                "fused_pre_truncation_count": search.fused_pre_truncation_count,
                "hnsw_ef_search_applied": prelude.ef_search,
                "latency_ms": _elapsed_ms(t_search),
            },
        )

        spans.open("retrieval.rerank")
        t_stage = time.perf_counter()
        rerank = await _rerank(candidates, query, min(top_k, settings.RERANK_MAX))
        results, rerank_mode = rerank.results, rerank.mode
        timings["rerank"] = _elapsed_ms(t_stage)
        spans.close(  # req 100: metadata only, never document or query text
            "retrieval.rerank",
            lambda: {
                **_ids_and_scores([(s.chunk_id, s.score) for s in rerank.scores]),
                "input_count": len(candidates),
                "docs_sent": rerank.docs_sent,
                "provider": rerank.provider,
                "model": rerank.model,
                "rerank_mode": rerank_mode,
                "error": rerank.error,
                "attempts": rerank.attempts,
                "floor_dropped": rerank.floor_dropped,
                "latency_ms": timings["rerank"],
            },
        )

        timings["total"] = _elapsed_ms(t_total)
        logger.debug(
            "retrieval_complete",
            user_id=str(user_id),
            conversation_id=str(conversation_id),
            results_count=len(results),
            dense_count=len(search.dense),
            fts_count=len(search.fts),
            fts_term_count=None if or_terms is None else len(or_terms),
            fused_count=len(search.rows),
            rerank_mode=rerank_mode,
            rerank_provider=rerank.provider,
            latency_ms=timings["total"],
        )
        spans.close(
            "retrieval",
            lambda: {
                **_ids_and_scores([(c.chunk_id, c.similarity_score) for c in results]),
                "rerank_mode": rerank_mode,
                "latency_ms": timings["total"],
            },
        )
        if not return_trace:
            return results
        return results, _build_trace(
            top_k=top_k,
            dense_k=dense_k,
            fts_k=fts_k,
            pool_k=pool_k,
            vector=[StageCandidate(chunk_id=cid, score=score) for cid, score in search.dense],
            fts=[StageCandidate(chunk_id=cid, score=score) for cid, score in search.fts],
            merged=[
                MergedCandidate(
                    chunk_id=r.chunk.id, dense_rank=r.dense_rank, fts_rank=r.fts_rank, cosine=r.cosine,
                    fts_score=r.fts_score, fts_norm=r.fts_norm, fusion_score=r.fusion_score,
                    fusion_rank=r.fusion_rank,
                )
                for r in search.rows
            ],
            fused_pre_truncation_count=search.fused_pre_truncation_count,
            rerank=rerank,
            final=[StageCandidate(chunk_id=c.chunk_id, score=c.similarity_score) for c in results],
            timings_ms=timings,
            fusion=fusion,
            fts_mode=fts_mode,
            hnsw_ef_search=prelude.ef_search,
            hnsw_iterative_scan=prelude.iterative_scan,
            fts_term_count=None if or_terms is None else len(or_terms),
            fts_terms_dropped=fts_terms_dropped,
        )



def _rerank_text(chunk: ChunkResult) -> tuple[str, bool, bool]:
    """The text the reranker sees for *chunk*, whether a header was added, whether it was cut.

    With ``RERANK_WITH_HEADER`` a chunk with a header is sent as ``header + "\n" + content``
    (ingestion v2 req 44); with ``RERANK_DOC_MAX_TOKENS > 0`` the text is cut to that many
    cl100k tokens, head kept (Q3). The chunk itself, returned to the caller, is unchanged.
    """
    header = chunk.metadata.get("context_header") if settings.RERANK_WITH_HEADER else None
    text = f"{header}\n{chunk.content}" if header else chunk.content
    limit = settings.RERANK_DOC_MAX_TOKENS
    if limit > 0:
        tokens = _rerank_encoding().encode(text, disallowed_special=())
        if len(tokens) > limit:
            return _rerank_encoding().decode(tokens[:limit]), bool(header), True
    return text, bool(header), False


@functools.lru_cache(maxsize=1)
def _rerank_encoding():
    import tiktoken

    return tiktoken.get_encoding("cl100k_base")


async def _rerank(candidates: list[ChunkResult], query: str, cut: int) -> RerankStep:
    """Rerank the fused candidates (reqs 31, 34, 45, 50; edge cases 136, 145-149).

    ``passthrough`` never calls a provider. Others get the candidates in fused order with
    ``top_n = min(RERANK_MAX, n)`` through the resilience wrapper; on any failure or an
    open circuit the fused order stands. ``rerank_score`` is set only when applied.
    ``RERANK_FLOOR`` trims applied results only, never below the first ``RERANK_MIN``
    (reqs 30, 32, 33).
    """
    provider, model = settings.RERANK_PROVIDER, effective_model(settings)
    if not candidates:
        return RerankStep([], "skipped_empty", provider, model)
    if provider == "passthrough":
        return RerankStep(candidates[:cut], "passthrough", provider, model)
    reranker = get_reranker(settings, transport=_rerank_transport)
    docs_sent_fn = getattr(reranker, "docs_sent", None)
    docs_sent = docs_sent_fn(len(candidates)) if docs_sent_fn else len(candidates)
    texts = [_rerank_text(c) for c in candidates[:docs_sent]]
    docs = [RerankDoc(c.chunk_id, text) for c, (text, _, _) in zip(candidates, texts)]
    header_sent, truncated = any(h for _, h, _ in texts), sum(t for *_, t in texts)
    if truncated:
        logger.info("rerank_doc_truncated", count=truncated, max_doc_tokens=settings.RERANK_DOC_MAX_TOKENS)
    try:
        outcome = await rerank_with_resilience(
            reranker, query, RERANK_INSTRUCTION, docs, min(settings.RERANK_MAX, docs_sent),
            timeout_s=settings.RERANK_TIMEOUT_S,
        )
    finally:
        if _rerank_transport is not None and hasattr(reranker, "aclose"):
            await reranker.aclose()  # an injected transport gets a fresh, uncached provider
    step = dict(provider=provider, model=model, attempts=outcome.attempts, error=outcome.error, docs_sent=docs_sent,
                instruction_sent=bool(outcome.attempts and reranker.supports_instruction),
                header_sent=header_sent, docs_truncated=truncated)
    if outcome.mode != "applied" or outcome.results is None:
        if outcome.mode == "fallback":
            logger.warning("rerank_fallback", provider=provider, model=model, error=outcome.error,
                           attempts=outcome.attempts)
        return RerankStep(candidates[:cut], outcome.mode, **step)
    by_id = {c.chunk_id: c for c in candidates}
    ranked = [by_id[r.chunk_id].model_copy(update={"rerank_score": r.score}) for r in outcome.results]
    scores = tuple(StageCandidate(chunk_id=r.chunk_id, score=r.score) for r in outcome.results)
    results, floor = ranked[:cut], settings.RERANK_FLOOR
    if floor is None:
        return RerankStep(results, "applied", scores=scores, **step)
    keep = min(settings.RERANK_MIN, len(results))
    kept = results[:keep] + [c for c in results[keep:] if c.rerank_score >= floor]
    return RerankStep(kept, "applied", scores=scores, floor=floor, floor_dropped=len(results) - len(kept), **step)


retrieval_service = RetrievalService()
