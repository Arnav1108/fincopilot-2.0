from __future__ import annotations

import asyncio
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
from sqlalchemy import Select, case, cast, column, func, literal, select, table, true
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.document import Document, DocumentChunk, DocumentType
from app.schemas.document import ChunkResult

logger = structlog.get_logger(__name__)

RerankMode = Literal["disabled", "applied", "fallback", "skipped_empty"]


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
    spec reqs 75-76; the rerank fields of req 77 arrive in S5).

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
    final: list[StageCandidate]  # score = similarity_score
    timings_ms: dict[str, float]


def _build_trace(
    *,
    top_k: int,
    leg_k: int,
    pool_k: int,
    vector: list[StageCandidate],
    fts: list[StageCandidate],
    merged: list[MergedCandidate],
    fused_pre_truncation_count: int,
    rerank_mode: RerankMode,
    final: list[StageCandidate],
    timings_ms: dict[str, float],
    fusion: Literal["linear", "rrf"] = "linear",
    fts_mode: Literal["and", "or"] = "and",
    hnsw_ef_search: int | None = None,
    hnsw_iterative_scan: str | None = None,
) -> RetrievalTrace:
    """Build the trace; ``leg_k`` limits both legs and ``pool_k`` the fused pool."""
    return RetrievalTrace(
        top_k=top_k,
        dense_k=leg_k,
        fts_k=leg_k,
        rrf_k=RRF_K,
        rerank_candidates=pool_k,
        fusion=fusion,
        fts_mode=fts_mode,
        vector=vector,
        fts=fts,
        fts_term_count=None,
        fts_terms_dropped=None,
        merged=merged,
        fused_pre_truncation_count=fused_pre_truncation_count,
        hnsw_ef_search=hnsw_ef_search,
        hnsw_iterative_scan=hnsw_iterative_scan,
        rerank_mode=rerank_mode,
        final=final,
        timings_ms=timings_ms,
    )


def _cosine(a: Any, b: Any) -> float:
    """Cosine similarity of two vectors (v1 code only: FTS-only rows have no SQL cosine)."""
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = sum(float(x) * float(x) for x in a) ** 0.5
    nb = sum(float(y) * float(y) for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000.0


# Module-level references so tests can patch the tracing library.
_trace = langsmith.trace
_tracing_enabled = langsmith.utils.tracing_is_enabled

async def _embed_query(query: str) -> list[float]:
    """Embed one query: the only embedding call in retrieval (D12 injection point).

    ``_retrieve`` looks this name up at call time, so ``evals.run_retrieval --offline``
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


def _span_error(error: str | None) -> str | None:
    """First line of an error, at most 300 characters. A SQLAlchemy error's later
    lines hold the statement and its parameters, which include the query text."""
    if error is None:
        return None
    return error.split("\n", 1)[0][:300]


def _ids_and_scores(pairs: list[tuple[uuid.UUID, float]]) -> dict[str, Any]:
    return {
        "count": len(pairs),
        "chunk_ids": [str(cid) for cid, _ in pairs],
        "scores": [float(score) for _, score in pairs],
    }


def _ranked(pairs: list[tuple[uuid.UUID, float]]) -> dict[str, Any]:
    """``_ids_and_scores`` plus 1-based ranks, for one stage of ``retrieval.search``."""
    return {**_ids_and_scores(pairs), "ranks": list(range(1, len(pairs) + 1))}

_CROSS_ENCODER_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"

# Retrieval v2 constants (req 28). With FUSION=rrf the legs are limited to DENSE_K /
# FTS_K; with FUSION=linear each leg and the fused pool are top_k * LINEAR_POOL_MULTIPLIER
# (Phase 0's pool, on purpose). hnsw.ef_search = max(HNSW_EF_SEARCH, dense leg limit).
DENSE_K = 100
FTS_K = 100
RRF_K = 60
HNSW_EF_SEARCH = 100
LINEAR_POOL_MULTIPLIER = 3

_cross_encoder = None
_cross_encoder_load_failed = False


def _get_cross_encoder():
    """Lazily load and cache the cross-encoder model on first use."""
    global _cross_encoder, _cross_encoder_load_failed
    if _cross_encoder is None and not _cross_encoder_load_failed:
        try:
            from sentence_transformers import CrossEncoder  # type: ignore[import-untyped]

            _cross_encoder = CrossEncoder(_CROSS_ENCODER_MODEL)
        except Exception as exc:
            _cross_encoder_load_failed = True
            logger.warning("reranker_load_failed", model=_CROSS_ENCODER_MODEL, error=str(exc))
    return _cross_encoder


def _rerank_sync(chunks: list[ChunkResult], query: str, top_k: int) -> list[ChunkResult]:
    """Score *chunks* against *query* with the cross-encoder and return top_k sorted results.

    Raises on any failure so the caller can catch and fall back.
    """
    cross_encoder = _get_cross_encoder()
    if cross_encoder is None:
        raise RuntimeError("reranker unavailable")
    pairs = [(query, c.content) for c in chunks]
    scores = cross_encoder.predict(pairs)
    ranked = sorted(zip(scores, chunks), key=lambda x: (-float(x[0]), x[1].chunk_id))
    return [c for _, c in ranked[:top_k]]


def _build_chunk_result(chunk: DocumentChunk, doc: Document, score: float) -> ChunkResult:
    return ChunkResult(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        similarity_score=score,
        content=chunk.content,
        metadata={
            **(chunk.chunk_metadata or {}),
            "doc_filename": doc.filename,
            "doc_ticker": doc.ticker,
            "doc_type": doc.doc_type.value if doc.doc_type else None,
            "doc_filing_date": doc.filing_date.isoformat() if doc.filing_date else None,
        },
        document_filename=doc.filename,
        document_type=doc.doc_type.value if doc.doc_type else None,
    )


# ── pgvector version (spec req 37) ─────────────────────────────────────────

ITERATIVE_SCAN_MIN_VERSION = (0, 8, 0)
_PG_EXTENSION = table("pg_extension", column("extname"), column("extversion"))
_pgvector_version: tuple[int, ...] | None = None


def _parse_version(text_version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text_version.split(".") if part.isdigit())


async def _iterative_scan_available(db: AsyncSession) -> bool:
    """Whether ``hnsw.iterative_scan`` exists (pgvector >= 0.8.0). The version is read
    once per process; the first ``retrieve`` that finds it unset reads it on ``db``."""
    global _pgvector_version
    if _pgvector_version is None:
        version = func.coalesce(func.max(_PG_EXTENSION.c.extversion), "0")
        found = (await db.execute(select(version).where(_PG_EXTENSION.c.extname == "vector"))).scalar_one()
        _pgvector_version = _parse_version(found)
    return _pgvector_version >= ITERATIVE_SCAN_MIN_VERSION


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
    fusion: Literal["linear"] = "linear",
    fts_mode: Literal["and"] = "and",
    filters: RetrievalFilters | None = None,
) -> Select:
    """Reqs 38-43: dense leg, FTS leg and fusion in one statement.

    Linear fusion (req 41a): ``alpha * cosine + (1 - alpha) * fts_norm`` with 0 for a
    side that did not find the chunk, ``fts_norm`` min-max over the FTS leg (1.0 when
    all values are equal), and the cosine alone when the FTS leg is empty. Ties break
    on the chunk id (D3). The first row also carries both legs as JSON (trace only).
    """
    if fusion != "linear" or fts_mode != "and":
        raise ValueError(f"unsupported fusion/fts_mode: {fusion}/{fts_mode}")
    dense_raw = dense_leg_statement(user_id, conversation_id, query_vec, limit=dense_k, filters=filters).subquery(
        "dense_raw"
    )
    dense = select(
        dense_raw.c.id,
        (1 - dense_raw.c.distance).label("cosine"),
        func.row_number().over(order_by=(dense_raw.c.distance, dense_raw.c.id)).label("dense_rank"),
    ).cte("dense")

    tsq = func.websearch_to_tsquery("english", query)
    fts_score = cast(func.ts_rank_cd(DocumentChunk.content_tsv, tsq), DOUBLE_PRECISION)
    fts_raw = (
        select(DocumentChunk.id.label("id"), fts_score.label("fts_score"))
        .where(*_scope_conditions(user_id, conversation_id, filters), DocumentChunk.content_tsv.op("@@")(tsq))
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

        When doc_ids is provided, restricts retrieval to chunks from those documents only.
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
            return await self._retrieve_v2(
                db, user_id, conversation_id, query, top_k, doc_ids, return_trace=return_trace, spans=spans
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
        doc_ids: list[uuid.UUID] | None,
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
            doc_ids_filter_count=len(doc_ids) if doc_ids else 0,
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
        leg_k = pool_k = top_k * LINEAR_POOL_MULTIPLIER
        ef_search = max(HNSW_EF_SEARCH, leg_k)
        filters = RetrievalFilters(doc_ids=tuple(doc_ids) if doc_ids else None)

        spans.open("retrieval.search")
        t_search = time.perf_counter()
        iterative = await _iterative_scan_available(db)
        prelude = await _run_prelude(db, user_id, conversation_id, ef_search=ef_search, iterative_scan=iterative)
        timings["prelude"] = _elapsed_ms(t_search)
        t_stage = time.perf_counter()
        search = await _run_search(db, _search_statement(
            user_id, conversation_id, query, query_vec, dense_k=leg_k, fts_k=leg_k, pool_k=pool_k,
            fusion=fusion, fts_mode=fts_mode, filters=filters,
        ))
        timings["search"] = _elapsed_ms(t_stage)
        candidates = [_build_chunk_result(r.chunk, r.document, r.cosine) for r in search.rows]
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
        results, rerank_mode = await self._rerank(candidates, query, min(top_k, settings.RERANK_MAX))
        timings["rerank"] = _elapsed_ms(t_stage)
        spans.close(
            "retrieval.rerank",
            lambda: {
                **_ids_and_scores([(c.chunk_id, c.similarity_score) for c in results]),
                "input_count": len(candidates),
                "rerank_mode": rerank_mode,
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
            fts_term_count=None,
            fused_count=len(search.rows),
            rerank_mode=rerank_mode,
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
            leg_k=leg_k,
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
            rerank_mode=rerank_mode,
            final=[StageCandidate(chunk_id=c.chunk_id, score=c.similarity_score) for c in results],
            timings_ms=timings,
            fusion=fusion,
            fts_mode=fts_mode,
            hnsw_ef_search=prelude.ef_search,
            hnsw_iterative_scan=prelude.iterative_scan,
        )

    async def _retrieve(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        query: str,
        top_k: int,
        doc_ids: list[uuid.UUID] | None,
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
            doc_ids_filter_count=len(doc_ids) if doc_ids else 0,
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

        # Fetch extra candidates so the reranker has a pool to work with.
        candidate_k = top_k * LINEAR_POOL_MULTIPLIER

        spans.open("retrieval.search")
        t_search = time.perf_counter()
        t_stage = t_search
        distance_expr = DocumentChunk.embedding.cosine_distance(query_vec).label("distance")

        conditions = [
            DocumentChunk.user_id == user_id,
            DocumentChunk.conversation_id == conversation_id,
            DocumentChunk.embedding.is_not(None),
        ]
        if doc_ids:
            conditions.append(DocumentChunk.document_id.in_(doc_ids))

        stmt = (
            select(DocumentChunk, Document, distance_expr)
            .join(Document, DocumentChunk.document_id == Document.id)
            .where(*conditions)
            .order_by(distance_expr)
            .limit(candidate_k)
        )
        result = await db.execute(stmt)
        rows = result.all()
        timings["vector"] = _elapsed_ms(t_stage)
        dense_pairs = [(chunk.id, float(1.0 - distance)) for chunk, _, distance in rows]

        if not rows:
            spans.close(
                "retrieval.search",
                lambda: {
                    "dense": _ranked(dense_pairs),
                    "fts": _ranked([]),
                    "fused": _ranked([]),
                    "fts_error": None,
                    "hnsw_ef_search_applied": None,
                    "latency_ms": _elapsed_ms(t_search),
                },
            )
            logger.debug(
                "retrieval_complete",
                user_id=str(user_id),
                conversation_id=str(conversation_id),
                results_count=0,
                top_score=0.0,
                hybrid_search_applied=False,
                fts_candidate_count=0,
            )
            spans.close(
                "retrieval",
                lambda: {
                    **_ids_and_scores([]),
                    "hybrid_search_applied": False,
                    "rerank_mode": "skipped_empty",
                    "latency_ms": _elapsed_ms(t_total),
                },
            )
            if return_trace:
                timings["total"] = _elapsed_ms(t_total)
                return [], _build_trace(
                    top_k=top_k, leg_k=candidate_k, pool_k=candidate_k, vector=[], fts=[], merged=[],
                    fused_pre_truncation_count=0, rerank_mode="skipped_empty", final=[], timings_ms=timings,
                )
            return []

        # Build vector_map: chunk_id → ChunkResult (cosine similarity score)
        vector_map: dict[uuid.UUID, ChunkResult] = {
            chunk.id: _build_chunk_result(chunk, doc, float(1.0 - distance))
            for chunk, doc, distance in rows
        }

        # FTS query — exception caught here; empty result triggers pure-vector fallback
        t_stage = time.perf_counter()
        fts_rows: list = []
        fts_error: str | None = None
        try:
            fts_rows = await self._fts_query(db, user_id, conversation_id, query, candidate_k, doc_ids)
        except Exception as exc:
            logger.warning("fts_query_failed", error=str(exc))
            fts_error = str(exc)
        timings["fts"] = _elapsed_ms(t_stage)

        t_stage = time.perf_counter()
        # chunk_id -> (vector_score, bm25_norm) as used in the hybrid score; trace only.
        merge_parts: dict[uuid.UUID, tuple[float, float]] | None = None
        if not fts_rows:
            candidates = list(vector_map.values())
            hybrid_search_applied = False
            fts_candidate_count = 0
            merged_pre_truncation_count = len(candidates)
        else:
            # Build fts_result_map: chunk_id → (ChunkResult, raw_fts_score)
            fts_result_map: dict[uuid.UUID, tuple[ChunkResult, float]] = {}
            for chunk, doc, fts_score in fts_rows:
                fts_result_map[chunk.id] = (_build_chunk_result(chunk, doc, 0.0), float(fts_score))

            # Min-max normalize FTS scores to [0, 1]
            raw_scores = [s for _, s in fts_result_map.values()]
            min_s = min(raw_scores)
            max_s = max(raw_scores)
            if max_s == min_s:
                bm25_norm: dict[uuid.UUID, float] = {cid: 1.0 for cid in fts_result_map}
            else:
                bm25_norm = {
                    cid: (s - min_s) / (max_s - min_s)
                    for cid, (_, s) in fts_result_map.items()
                }

            # Merge: union of both candidate sets; compute hybrid score for each
            alpha = settings.HYBRID_SEARCH_ALPHA
            merged: list[ChunkResult] = []
            merge_parts = {}
            for cid in set(vector_map) | set(fts_result_map):
                vec_score = vector_map[cid].similarity_score if cid in vector_map else 0.0
                bm25 = bm25_norm.get(cid, 0.0)
                hybrid_score = alpha * vec_score + (1.0 - alpha) * bm25
                merge_parts[cid] = (vec_score, bm25)
                base_cr = vector_map.get(cid) or fts_result_map[cid][0]
                merged.append(base_cr.model_copy(update={"similarity_score": hybrid_score}))

            merged_pre_truncation_count = len(merged)
            candidates = sorted(merged, key=lambda c: c.similarity_score, reverse=True)[:candidate_k]
            hybrid_search_applied = True
            fts_candidate_count = len(fts_rows)

            logger.debug(
                "hybrid_search_applied",
                fts_candidate_count=fts_candidate_count,
                vector_candidate_count=len(rows),
                merged_candidate_count=len(candidates),
            )
        timings["merge"] = _elapsed_ms(t_stage)
        spans.close(
            "retrieval.search",
            lambda: {
                "dense": _ranked(dense_pairs),
                "fts": _ranked([(chunk.id, float(score)) for chunk, _, score in fts_rows]),
                "fused": _ranked([(c.chunk_id, c.similarity_score) for c in candidates]),
                "fused_pre_truncation_count": merged_pre_truncation_count,
                "fts_error": _span_error(fts_error),
                "hnsw_ef_search_applied": None,  # set from S3-6 (v2 prelude)
                "latency_ms": _elapsed_ms(t_search),
            },
        )

        spans.open("retrieval.rerank")
        t_stage = time.perf_counter()
        results, rerank_mode = await self._rerank(candidates, query, top_k)
        timings["rerank"] = _elapsed_ms(t_stage)
        spans.close(
            "retrieval.rerank",
            lambda: {
                **_ids_and_scores([(c.chunk_id, c.similarity_score) for c in results]),
                "input_count": len(candidates),
                "rerank_mode": rerank_mode,
                "latency_ms": timings["rerank"],
            },
        )

        logger.debug(
            "retrieval_complete",
            user_id=str(user_id),
            conversation_id=str(conversation_id),
            results_count=len(results),
            top_score=results[0].similarity_score if results else 0.0,
            hybrid_search_applied=hybrid_search_applied,
            fts_candidate_count=fts_candidate_count,
        )
        spans.close(
            "retrieval",
            lambda: {
                **_ids_and_scores([(c.chunk_id, c.similarity_score) for c in results]),
                "hybrid_search_applied": hybrid_search_applied,
                "rerank_mode": rerank_mode,
                "fts_error": _span_error(fts_error),
                "latency_ms": _elapsed_ms(t_total),
            },
        )
        if not return_trace:
            return results

        timings["total"] = _elapsed_ms(t_total)
        dense_rank = {cid: i for i, (cid, _) in enumerate(dense_pairs, start=1)}
        fts_rank = {chunk.id: i for i, (chunk, _, _) in enumerate(fts_rows, start=1)}
        fts_raw = {chunk.id: float(score) for chunk, _, score in fts_rows}
        fts_vectors = {chunk.id: chunk.embedding for chunk, _, _ in fts_rows}
        merged_trace = []
        for rank, c in enumerate(candidates, start=1):
            cid = c.chunk_id
            if cid in vector_map:
                cosine = vector_map[cid].similarity_score
            else:
                cosine = _cosine(query_vec, fts_vectors[cid])
            merged_trace.append(MergedCandidate(
                chunk_id=cid,
                dense_rank=dense_rank.get(cid),
                fts_rank=fts_rank.get(cid),
                cosine=cosine,
                fts_score=fts_raw.get(cid),
                fts_norm=merge_parts[cid][1] if merge_parts is not None and cid in fts_raw else None,
                fusion_score=c.similarity_score,
                fusion_rank=rank,
            ))
        trace = _build_trace(
            top_k=top_k,
            leg_k=candidate_k,
            pool_k=candidate_k,
            vector=[StageCandidate(chunk_id=cid, score=score) for cid, score in dense_pairs],
            fts=[StageCandidate(chunk_id=chunk.id, score=float(score)) for chunk, _, score in fts_rows],
            merged=merged_trace,
            fused_pre_truncation_count=merged_pre_truncation_count,
            rerank_mode=rerank_mode,
            final=[StageCandidate(chunk_id=c.chunk_id, score=c.similarity_score) for c in results],
            timings_ms=timings,
        )
        return results, trace

    async def _fts_query(
        self,
        db: AsyncSession,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
        query: str,
        candidate_k: int,
        doc_ids: list[uuid.UUID] | None = None,
    ) -> list:
        """Run a full-text search query against content_tsv and return (chunk, doc, score) rows."""
        tsquery_expr = func.websearch_to_tsquery("english", query)
        fts_score_expr = func.ts_rank_cd(DocumentChunk.content_tsv, tsquery_expr).label("fts_score")

        conditions = [
            DocumentChunk.user_id == user_id,
            DocumentChunk.conversation_id == conversation_id,
            DocumentChunk.embedding.is_not(None),
            DocumentChunk.content_tsv.op("@@")(tsquery_expr),
        ]
        if doc_ids:
            conditions.append(DocumentChunk.document_id.in_(doc_ids))

        stmt = (
            select(DocumentChunk, Document, fts_score_expr)
            .join(Document, DocumentChunk.document_id == Document.id)
            .where(*conditions)
            .order_by(fts_score_expr.desc())
            .limit(candidate_k)
        )
        result = await db.execute(stmt)
        return result.all()

    async def _rerank(
        self, candidates: list[ChunkResult], query: str, top_k: int
    ) -> tuple[list[ChunkResult], RerankMode]:
        """Rerank *candidates* with the cross-encoder; fall back to cosine order on failure.

        Also returns which path was taken, for the trace.
        """
        if not candidates:
            return candidates[:top_k], "skipped_empty"

        # When disabled, skip the cross-encoder entirely (avoids importing torch,
        # which OOM-kills the API on a 1GB container) and keep hybrid-ranked order.
        if not settings.RERANK_ENABLED:
            return candidates[:top_k], "disabled"

        try:
            reranked = await asyncio.to_thread(_rerank_sync, candidates, query, top_k)
            logger.debug(
                "reranker_applied",
                query_preview=query[:50],
                input_count=len(candidates),
                output_count=len(reranked),
            )
            return reranked, "applied"
        except Exception as exc:
            logger.warning("reranker_failed", error=str(exc))
            return candidates[:top_k], "fallback"


retrieval_service = RetrievalService()
