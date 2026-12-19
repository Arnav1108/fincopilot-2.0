"""Tests for RetrievalService.retrieve(return_trace=True) (spec tests 29-33).

DB-backed against fincopilot_test. The fixture helpers are copied from
test_retrieval_service.py, where they are private to that module.
"""
import json
import random
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import langsmith
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.services import retrieval
from app.services.rerankers import client as rerank_client
from app.services.rerankers import registry as rerank_registry
from app.services.retrieval import RetrievalTrace, retrieval_service
from evals.fakes import fake_rerank_transport
from tests._db import TEST_DATABASE_URL

_TEST_DB_URL = TEST_DATABASE_URL

TIMING_KEYS = {"embed", "prelude", "search", "rerank", "total"}


@pytest.fixture(autouse=True)
def _fresh_rerank_state():
    rerank_client.reset_breakers()
    rerank_registry.clear_reranker_cache()
    yield
    rerank_client.reset_breakers()
    rerank_registry.clear_reranker_cache()


def _use_vendor(monkeypatch, behaviour, model="rerank-2.5", timeout_s=1.5):
    """RERANK_PROVIDER=voyage over the fake transport (req 91c); rerank-2.5 takes the instruction."""
    monkeypatch.setattr(settings, "RERANK_PROVIDER", "voyage")
    monkeypatch.setattr(settings, "RERANK_MODEL", model)
    monkeypatch.setattr(settings, "VOYAGE_API_KEY", "dummy-voyage")
    monkeypatch.setattr(settings, "RERANK_TIMEOUT_S", timeout_s)
    monkeypatch.setattr(retrieval, "_rerank_transport", fake_rerank_transport(behaviour))


@asynccontextmanager
async def _fresh_session():
    """Open a brand-new NullPool connection, independent of all fixture sessions."""
    engine = create_async_engine(_TEST_DB_URL, echo=False, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


# ── Local fixture overrides (as in test_retrieval_service.py) ──────────────

@pytest.fixture
async def db():
    async with _fresh_session() as session:
        yield session


async def _make_user(db: AsyncSession) -> User:
    user = User(clerk_user_id=f"test_{uuid.uuid4()}")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest.fixture
async def test_user(db: AsyncSession):
    user = await _make_user(db)
    user_id = user.id
    yield user
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()


@pytest.fixture
async def test_user_2(db: AsyncSession):
    user = await _make_user(db)
    user_id = user.id
    yield user
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()


# ── Helpers (copied from test_retrieval_service.py) ────────────────────────

async def make_conversation(db: AsyncSession, user_id: uuid.UUID) -> Conversation:
    conv = Conversation(user_id=user_id)
    db.add(conv)
    await db.commit()
    await db.refresh(conv)
    return conv


async def make_document(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID, filename: str = "test.pdf"
) -> Document:
    doc = Document(
        user_id=user_id,
        conversation_id=conversation_id,
        filename=filename,
        doc_type=DocumentType.other,
        status=DocumentStatus.ready,
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    return doc


async def make_chunk(
    db: AsyncSession,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    content: str,
    embedding: list[float],
    chunk_index: int = 0,
) -> DocumentChunk:
    chunk = DocumentChunk(
        document_id=document_id,
        user_id=user_id,
        conversation_id=conversation_id,
        chunk_index=chunk_index,
        content=content,
        embedding=embedding,
    )
    db.add(chunk)
    await db.commit()
    await db.refresh(chunk)
    return chunk


def _mock_openai(query_embedding: list[float]) -> MagicMock:
    mock_response = MagicMock()
    mock_response.data = [MagicMock(embedding=query_embedding)]
    mock_instance = MagicMock()
    mock_instance.embeddings.create = AsyncMock(return_value=mock_response)
    return mock_instance


def _rand_emb(seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.random() for _ in range(1536)]


QUERY_EMB = [0.0] * 1535 + [1.0]


async def _retrieve(user_id, conv_id, query, top_k, doc_ids=None, *, return_trace=False):
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(QUERY_EMB)):
            return await retrieval_service.retrieve(
                rdb, user_id, conv_id, query, top_k=top_k, doc_ids=doc_ids, return_trace=return_trace
            )


async def _both(user_id, conv_id, query, top_k, doc_ids=None):
    """Run the default and the traced call; return (default, traced_results, trace)."""
    default = await _retrieve(user_id, conv_id, query, top_k, doc_ids)
    traced, trace = await _retrieve(user_id, conv_id, query, top_k, doc_ids, return_trace=True)
    assert isinstance(default, list)
    assert isinstance(trace, RetrievalTrace)
    return default, traced, trace


def _key(results):
    return [(r.chunk_id, r.similarity_score) for r in results]


# ── Scenarios ──────────────────────────────────────────────────────────────

async def _ten_random_chunks(db, user):
    conv = await make_conversation(db, user.id)
    doc = await make_document(db, user.id, conv.id)
    for i in range(10):
        await make_chunk(db, doc.id, user.id, conv.id, f"chunk {i}", _rand_emb(i), chunk_index=i)
    return conv


async def _fts_corpus(db, user):
    """Chunks where 'revenue' matches some contents and not others, with distinct vectors."""
    conv = await make_conversation(db, user.id)
    doc = await make_document(db, user.id, conv.id)
    contents = [
        "Total revenue grew strongly; revenue from services rose.",
        "Revenue declined in the hardware segment.",
        "Operating expenses increased due to research.",
        "The board declared a dividend.",
        "Revenue recognition policy for subscriptions.",
        "Cash and equivalents at year end.",
    ]
    chunks = []
    for i, text in enumerate(contents):
        chunks.append(await make_chunk(db, doc.id, user.id, conv.id, text, _rand_emb(100 + i), chunk_index=i))
    return conv, chunks


# ── Test 29: the traced call returns the default call's results ────────────

async def test_parity_top_k(db, test_user):
    conv = await _ten_random_chunks(db, test_user)
    default, traced, trace = await _both(test_user.id, conv.id, "zzqx", 3)
    assert len(default) == 3
    assert _key(traced) == _key(default)
    assert trace.top_k == 3 and trace.dense_k == trace.fts_k == trace.rerank_candidates == 9
    assert (trace.fusion, trace.fts_mode, trace.rrf_k) == ("linear", "and", 60)


async def test_parity_sorting(db, test_user):
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    best = await make_chunk(db, doc.id, test_user.id, conv.id, "best", [0.0] * 1535 + [1.0], 0)
    await make_chunk(db, doc.id, test_user.id, conv.id, "mid", [0.0] * 1534 + [1.0, 0.0], 1)
    await make_chunk(db, doc.id, test_user.id, conv.id, "last", [1.0] + [0.0] * 1535, 2)
    default, traced, _ = await _both(test_user.id, conv.id, "best", 3)
    assert default[0].chunk_id == best.id
    assert _key(traced) == _key(default)


async def test_parity_user_isolation(db, test_user, test_user_2):
    conv1 = await make_conversation(db, test_user.id)
    conv2 = await make_conversation(db, test_user_2.id)
    doc1 = await make_document(db, test_user.id, conv1.id)
    doc2 = await make_document(db, test_user_2.id, conv2.id)
    mine = await make_chunk(db, doc1.id, test_user.id, conv1.id, "user1", QUERY_EMB, 0)
    theirs = await make_chunk(db, doc2.id, test_user_2.id, conv2.id, "user2", QUERY_EMB, 0)
    default, traced, _ = await _both(test_user.id, conv1.id, "query", 10)
    assert {r.chunk_id for r in default} == {mine.id}
    assert theirs.id not in {r.chunk_id for r in traced}
    assert _key(traced) == _key(default)


async def test_parity_doc_ids_filter(db, test_user):
    conv = await make_conversation(db, test_user.id)
    doc_a = await make_document(db, test_user.id, conv.id, "a.pdf")
    doc_b = await make_document(db, test_user.id, conv.id, "b.pdf")
    await make_chunk(db, doc_a.id, test_user.id, conv.id, "Q2 revenue guidance", QUERY_EMB, 0)
    await make_chunk(db, doc_b.id, test_user.id, conv.id, "Q3 revenue guidance", QUERY_EMB, 0)
    default, traced, _ = await _both(test_user.id, conv.id, "revenue guidance", 5, [doc_a.id])
    assert [r.document_id for r in default] == [doc_a.id]
    assert _key(traced) == _key(default)


async def test_parity_empty_conversation(db, test_user):
    conv = await make_conversation(db, test_user.id)
    default, traced, _ = await _both(test_user.id, conv.id, "revenue", 5)
    assert default == traced == []


async def test_parity_fts_match(db, test_user):
    conv, _ = await _fts_corpus(db, test_user)
    default, traced, _ = await _both(test_user.id, conv.id, "revenue", 2)
    assert len(default) == 2
    assert _key(traced) == _key(default)


async def test_parity_fts_no_match(db, test_user):
    conv, _ = await _fts_corpus(db, test_user)
    default, traced, _ = await _both(test_user.id, conv.id, "zebra", 2)
    assert len(default) == 2
    assert _key(traced) == _key(default)


# ── Test 30: trace contents ────────────────────────────────────────────────

async def test_trace_empty_conversation(db, test_user):
    conv = await make_conversation(db, test_user.id)
    _, _, trace = await _both(test_user.id, conv.id, "revenue", 5)
    # Empty stages and the skipped_empty mode; the prelude still ran (test DB: pgvector 0.8.2).
    assert trace.rerank_mode == "skipped_empty"
    assert trace.vector == trace.fts == trace.merged == trace.final == []
    assert trace.fused_pre_truncation_count == 0
    assert trace.fts_term_count is None and trace.fts_terms_dropped is None
    assert trace.hnsw_ef_search == 100 and trace.hnsw_iterative_scan == "strict_order"
    assert set(trace.timings_ms) == TIMING_KEYS


async def test_trace_fts_match(db, test_user):
    conv, _ = await _fts_corpus(db, test_user)
    default, _, trace = await _both(test_user.id, conv.id, "revenue", 2)
    # Linear fusion with an FTS match: fusion_score = alpha*cosine + (1-alpha)*fts_norm,
    # 0 for a side that did not find the chunk (req 41a).
    assert len(trace.fts) == 3
    assert any(c.fts_rank is not None for c in trace.merged)
    assert trace.fused_pre_truncation_count >= len(trace.merged)
    assert len(trace.merged) <= trace.rerank_candidates
    alpha = settings.HYBRID_SEARCH_ALPHA
    fts_ids = [c.chunk_id for c in trace.fts]
    for c in trace.merged:
        dense = c.cosine if c.dense_rank is not None else 0.0
        assert (c.fts_score is None) == (c.fts_norm is None) == (c.fts_rank is None)
        if c.fts_rank is not None:
            assert fts_ids[c.fts_rank - 1] == c.chunk_id and 0.0 <= c.fts_norm <= 1.0
        assert c.fusion_score == pytest.approx(alpha * dense + (1 - alpha) * (c.fts_norm or 0.0))
    assert [c.fusion_rank for c in trace.merged] == list(range(1, len(trace.merged) + 1))
    fused = [c.fusion_score for c in trace.merged]
    assert fused == sorted(fused, reverse=True)
    # The default provider is passthrough, so the final list is the head of the pool.
    assert trace.rerank_mode == "passthrough" and trace.rerank_attempts == 0 and trace.rerank_scores == []
    assert [c.chunk_id for c in trace.final] == [c.chunk_id for c in trace.merged[:2]]
    assert _key(default) == [(c.chunk_id, c.score) for c in trace.final]


async def test_trace_fts_no_match_pool_is_vector(db, test_user):
    conv, _ = await _fts_corpus(db, test_user)
    _, _, trace = await _both(test_user.id, conv.id, "zebra", 2)
    # Plan A12 / O1: the pool is the vector candidates, in order.
    assert trace.fts == []
    assert [c.chunk_id for c in trace.merged] == [c.chunk_id for c in trace.vector]
    for rank, (merged, vector) in enumerate(zip(trace.merged, trace.vector), start=1):
        assert merged.dense_rank == merged.fusion_rank == rank and merged.fts_rank is None
        assert merged.fts_score is None and merged.fts_norm is None
        assert merged.cosine == pytest.approx(vector.score)
        assert merged.fusion_score == pytest.approx(vector.score)
    assert trace.fused_pre_truncation_count == len(trace.vector)


async def test_trace_stages_respect_scope(db, test_user, test_user_2):
    conv1 = await make_conversation(db, test_user.id)
    conv2 = await make_conversation(db, test_user_2.id)
    doc1 = await make_document(db, test_user.id, conv1.id)
    doc2 = await make_document(db, test_user_2.id, conv2.id)
    mine = await make_chunk(db, doc1.id, test_user.id, conv1.id, "user1", QUERY_EMB, 0)
    theirs = await make_chunk(db, doc2.id, test_user_2.id, conv2.id, "user2", QUERY_EMB, 0)
    _, _, trace = await _both(test_user.id, conv1.id, "query", 10)
    stage_ids = {c.chunk_id for stage in (trace.vector, trace.fts, trace.merged, trace.final) for c in stage}
    assert stage_ids == {mine.id}
    assert theirs.id not in stage_ids

async def test_search_error_propagates(db, test_user):
    # Req 49: no FTS-only or dense-only fallback; the statement error reaches the caller.
    conv, _ = await _fts_corpus(db, test_user)
    boom = AsyncMock(side_effect=RuntimeError("tsquery boom"))
    with patch.object(retrieval, "_run_search", boom):
        with pytest.raises(RuntimeError, match="tsquery boom"):
            await _retrieve(test_user.id, conv.id, "revenue", 2)
        with pytest.raises(RuntimeError, match="tsquery boom"):
            await _retrieve(test_user.id, conv.id, "revenue", 2, return_trace=True)


async def test_result_count_rules(db, test_user):
    # Req 30: min(top_k, RERANK_MAX, fused candidates).
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    for i in range(15):
        await make_chunk(db, doc.id, test_user.id, conv.id, f"chunk {i}", _rand_emb(i), chunk_index=i)
    assert settings.RERANK_MAX == 10
    assert len(await _retrieve(test_user.id, conv.id, "zzqx", 20)) == 10
    assert len(await _retrieve(test_user.id, conv.id, "zzqx", 1)) == 1
    _, trace = await _retrieve(test_user.id, conv.id, "zzqx", 20, return_trace=True)
    assert len(trace.final) == 10 and len(trace.merged) == 15
    assert (trace.floor, trace.floor_dropped) == (None, 0)


async def _floor_run(test_user, conv, monkeypatch, floor, top_k, behaviour="overlap"):
    _use_vendor(monkeypatch, behaviour, model="rerank-3")  # no instruction: the fake scores the bare query
    monkeypatch.setattr(settings, "RERANK_FLOOR", floor)
    return await _retrieve(test_user.id, conv.id, "chunk 3", top_k, return_trace=True)


async def test_result_count_rules_with_floor(db, test_user, monkeypatch):
    # Reqs 30, 32, 33. Overlap scores: "chunk 3" 1.0, every other "chunk i" 1/3.
    conv = await _ten_random_chunks(db, test_user)
    results, trace = await _floor_run(test_user, conv, monkeypatch, 0.5, 10)
    assert trace.rerank_mode == "applied" and trace.floor == 0.5
    # Below the floor are dropped, but the first RERANK_MIN (3) reranked chunks stay.
    assert len(results) == 3 and trace.floor_dropped == 7
    assert [r.chunk_id for r in results] == [s.chunk_id for s in trace.rerank_scores[:3]]
    assert len(trace.rerank_scores) == 10  # every score, before the floor
    results, trace = await _floor_run(test_user, conv, monkeypatch, 0.3, 10)
    assert len(results) == 10 and trace.floor_dropped == 0  # 1/3 >= 0.3
    results, trace = await _floor_run(test_user, conv, monkeypatch, 0.99, 2)
    assert len(results) == 2 and trace.floor_dropped == 0  # min(top_k, RERANK_MIN)
    results, trace = await _floor_run(test_user, conv, monkeypatch, 0.0, 10)
    assert len(results) == 10 and trace.floor_dropped == 0


async def test_floor_ignored_on_fallback(db, test_user, monkeypatch):
    conv = await _ten_random_chunks(db, test_user)
    results, trace = await _floor_run(test_user, conv, monkeypatch, 0.99, 10, behaviour="http_503")
    assert trace.rerank_mode == "fallback" and (trace.floor, trace.floor_dropped) == (None, 0)
    assert [r.chunk_id for r in results] == [c.chunk_id for c in trace.merged[:10]]


async def test_vector_stage_sorted_and_timings_complete(db, test_user):
    conv = await _ten_random_chunks(db, test_user)
    _, _, trace = await _both(test_user.id, conv.id, "zzqx", 2)
    scores = [c.score for c in trace.vector]
    assert len(scores) == 6
    assert scores == sorted(scores, reverse=True)
    assert set(trace.timings_ms) == TIMING_KEYS
    assert all(v >= 0 for v in trace.timings_ms.values())
    assert trace.timings_ms["total"] >= trace.timings_ms["search"]


async def test_rerank_modes(db, test_user, monkeypatch):
    # Reqs 31, 34, 62, 77: applied = reranker order with rerank_score; every other mode
    # keeps fused order with rerank_score None.
    conv, chunks = await _fts_corpus(db, test_user)
    _, passthrough, trace = await _both(test_user.id, conv.id, "revenue services", 3)
    assert (trace.rerank_mode, trace.rerank_provider, trace.rerank_docs_sent) == ("passthrough", "passthrough", 0)
    fused_head = [c.chunk_id for c in trace.merged[:3]]

    _use_vendor(monkeypatch, "overlap")
    default, results, trace = await _both(test_user.id, conv.id, "revenue services", 3)
    assert (trace.rerank_mode, trace.rerank_provider, trace.rerank_model) == ("applied", "voyage", "rerank-2.5")
    assert trace.rerank_instruction_sent and trace.rerank_attempts == 1 and trace.rerank_error is None
    assert trace.rerank_docs_sent == len(trace.merged) == 6
    assert len(trace.rerank_scores) == min(settings.RERANK_MAX, 6)
    assert [r.chunk_id for r in results] == [s.chunk_id for s in trace.rerank_scores[:3]]
    assert [r.rerank_score for r in results] == [s.score for s in trace.rerank_scores[:3]]
    assert _key(default) == _key(results)

    for behaviour, error in (("http_401", "http_4xx"), ("invalid", "invalid_response")):
        _use_vendor(monkeypatch, behaviour)
        _, results, trace = await _both(test_user.id, conv.id, "revenue services", 3)
        assert (trace.rerank_mode, trace.rerank_error, trace.rerank_attempts) == ("fallback", error, 1)
        assert [r.chunk_id for r in results] == fused_head and all(r.rerank_score is None for r in results)
        assert trace.rerank_scores == []

    _use_vendor(monkeypatch, "overlap", model="rerank-3")
    _, _, trace = await _both(test_user.id, conv.id, "revenue services", 3)
    assert trace.rerank_mode == "applied" and not trace.rerank_instruction_sent


async def test_forced_timeout_falls_back_and_traces(db, test_user, monkeypatch):
    # Edge case 145, req 107: one attempt, no retry, fused order, no rerank_score.
    conv, _ = await _fts_corpus(db, test_user)
    _use_vendor(monkeypatch, "timeout", timeout_s=0.2)
    results, trace = await _retrieve(test_user.id, conv.id, "revenue", 4, return_trace=True)
    assert (trace.rerank_mode, trace.rerank_error, trace.rerank_attempts) == ("fallback", "timeout", 1)
    assert [c.chunk_id for c in trace.final] == [c.chunk_id for c in trace.merged[: len(trace.final)]]
    assert all(r.rerank_score is None for r in results) and trace.timings_ms["rerank"] < 200 + 150


async def test_circuit_open_mode(db, test_user, monkeypatch):
    # Edge case 149: five failed calls open the breaker; the sixth makes no provider call.
    conv, _ = await _fts_corpus(db, test_user)
    _use_vendor(monkeypatch, "http_401")
    for _ in range(5):
        _, trace = await _retrieve(test_user.id, conv.id, "revenue", 2, return_trace=True)
        assert trace.rerank_mode == "fallback"
    _use_vendor(monkeypatch, "overlap")
    results, trace = await _retrieve(test_user.id, conv.id, "revenue", 2, return_trace=True)
    assert (trace.rerank_mode, trace.rerank_attempts, trace.rerank_error) == ("circuit_open", 0, None)
    assert [c.chunk_id for c in trace.final] == [c.chunk_id for c in trace.merged[:2]]
    assert not trace.rerank_instruction_sent and all(r.rerank_score is None for r in results)


async def test_trace_holds_no_content_or_query(db, test_user, monkeypatch):
    # Req 78: no chunk content, query text, FTS terms or query vector, v2 and rerank
    # fields included (an applied rerank, whose request carried text and query).
    conv, chunks = await _fts_corpus(db, test_user)
    _use_vendor(monkeypatch, "overlap")
    _, _, trace = await _both(test_user.id, conv.id, "revenue services", 2)
    assert trace.rerank_mode == "applied" and trace.rerank_scores
    payload = trace.model_dump(mode="json")
    dumped = json.dumps(payload)
    assert "revenue" not in dumped.lower() and "services" not in dumped.lower()
    for chunk in chunks:
        assert chunk.content not in dumped
    assert str(chunks[0].id) in dumped or str(chunks[1].id) in dumped
    assert not any(isinstance(v, list) and len(v) == 1536 for v in payload.values())


def test_trace_v2_fields():
    # Reqs 75-77.
    assert set(RetrievalTrace.model_fields) == {
        "top_k", "dense_k", "fts_k", "rrf_k", "rerank_candidates", "fusion", "fts_mode", "vector", "fts",
        "fts_term_count", "fts_terms_dropped", "merged", "fused_pre_truncation_count", "hnsw_ef_search",
        "hnsw_iterative_scan", "rerank_mode", "rerank_provider", "rerank_model", "rerank_instruction_sent",
        "rerank_attempts", "rerank_error", "rerank_docs_sent", "rerank_header_sent", "rerank_docs_truncated",
        "rerank_scores", "floor", "floor_dropped",
        "final", "timings_ms",
    }
    assert set(retrieval.MergedCandidate.model_fields) == {
        "chunk_id", "dense_rank", "fts_rank", "cosine", "fts_score", "fts_norm", "fusion_score", "fusion_rank",
    }


def _with_cosine(c: float, dim: int) -> list[float]:
    """A unit vector whose cosine with QUERY_EMB (e_1535) is ``c``."""
    v = [0.0] * 1536
    v[dim], v[-1] = (1 - c * c) ** 0.5, c
    return v


async def test_cosine_set_for_fts_only_candidates(db, test_user):
    # top_k=1: legs and pool of 3. Dense leg: cosines 0.9, 0.8, 0.3 (0.2 is cut). The
    # "revenue" chunk (cosine 0.05) is FTS-only; its hybrid 0.3 beats 0.7*0.3, so it is
    # in the pool, and req 76 still gives it its real cosine.
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    for i, c in enumerate((0.9, 0.8, 0.3, 0.2)):
        await make_chunk(db, doc.id, test_user.id, conv.id, f"operating note {i}", _with_cosine(c, i), i)
    lone = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue rose", _with_cosine(0.05, 10), 4)
    _, _, trace = await _both(test_user.id, conv.id, "revenue", 1)
    (fts_only,) = [c for c in trace.merged if c.dense_rank is None]
    assert fts_only.chunk_id == lone.id and fts_only.fts_rank == 1 and fts_only.fusion_rank == 3
    assert fts_only.cosine == pytest.approx(0.05, abs=1e-5)


# ── Tests 31-33: metadata-only LangSmith spans ─────────────────────────────

SPAN_NAMES = {"retrieval", "retrieval.embed", "retrieval.search", "retrieval.rerank"}
SPAN_QUERY = "revenue OR quokka"


def _mock_ls_client() -> MagicMock:
    return MagicMock(spec=langsmith.Client)


def _runs(client: MagicMock, method: str) -> list[dict]:
    return [call.kwargs for call in getattr(client, method).call_args_list]


def _walk_lists(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _walk_lists(v)
    elif isinstance(value, (list, tuple)):
        yield value
        for v in value:
            yield from _walk_lists(v)


async def _traced_retrieve(client, user_id, conv_id, query=SPAN_QUERY, top_k=2):
    with langsmith.tracing_context(enabled=True, client=client):
        results = await _retrieve(user_id, conv_id, query, top_k)
        assert langsmith.get_current_run_tree() is None
    return results


async def test_spans_parent_and_three_children_metadata_only(db, test_user):
    conv, chunks = await _fts_corpus(db, test_user)
    client = _mock_ls_client()
    results = await _traced_retrieve(client, test_user.id, conv.id)
    assert len(results) == 2

    created = _runs(client, "create_run")
    updated = _runs(client, "update_run")
    assert sorted(r["name"] for r in created) == sorted(SPAN_NAMES)
    assert sorted(r["name"] for r in updated) == sorted(SPAN_NAMES)
    by_name = {r["name"]: r for r in created}
    parent = by_name["retrieval"]
    for name in SPAN_NAMES - {"retrieval"}:
        assert by_name[name]["parent_run_id"] == parent["id"]
        assert by_name[name]["run_type"] == "chain"
        assert by_name[name]["inputs"] == {}
    assert parent["inputs"] == {
        "top_k": 2, "candidate_k": 6, "query_length": len(SPAN_QUERY), "doc_ids_count": 0,
    }

    outputs = {r["name"]: r["outputs"] for r in updated}
    assert outputs["retrieval.embed"]["model"] == settings.EMBEDDING_MODEL_ID == "text-embedding-3-small"
    assert outputs["retrieval.embed"]["dims"] == 1536
    search = outputs["retrieval.search"]
    assert set(search) == {
        "dense", "fts", "fused", "fused_pre_truncation_count", "hnsw_ef_search_applied", "latency_ms",
    }
    assert search["dense"]["count"] == 6 and search["fts"]["count"] == 3
    for stage in ("dense", "fts", "fused"):
        assert set(search[stage]) == {"count", "chunk_ids", "scores", "ranks"}
        assert search[stage]["ranks"] == list(range(1, search[stage]["count"] + 1))
    assert search["fused"]["count"] == 6 and search["fused_pre_truncation_count"] >= 6
    assert search["hnsw_ef_search_applied"] == 100  # max(HNSW_EF_SEARCH, 2 * 3)
    rerank_out = outputs["retrieval.rerank"]
    assert rerank_out["rerank_mode"] == "passthrough" and rerank_out["provider"] == "passthrough"
    assert set(rerank_out) == {
        "count", "chunk_ids", "scores", "input_count", "docs_sent", "provider", "model", "rerank_mode", "error",
        "attempts", "floor_dropped", "latency_ms",
    }
    assert outputs["retrieval"]["chunk_ids"] == [str(r.chunk_id) for r in results]
    assert outputs["retrieval"]["scores"] == [r.similarity_score for r in results]
    for out in outputs.values():
        assert out["latency_ms"] >= 0

    payloads = created + updated
    dumped = json.dumps(payloads, default=str)
    assert SPAN_QUERY not in dumped and "quokka" not in dumped
    for chunk in chunks:
        assert chunk.content not in dumped
    assert "AsyncSession" not in dumped
    assert not any(len(lst) == 1536 for p in payloads for lst in _walk_lists(p))


async def test_spans_closed_on_early_return(db, test_user):
    conv = await make_conversation(db, test_user.id)
    client = _mock_ls_client()
    assert await _traced_retrieve(client, test_user.id, conv.id) == []
    names = SPAN_NAMES  # one statement path: the rerank span runs too (skipped_empty)
    assert {r["name"] for r in _runs(client, "create_run")} == names
    updated = {r["name"]: r for r in _runs(client, "update_run")}
    assert set(updated) == names
    assert updated["retrieval"]["outputs"]["rerank_mode"] == "skipped_empty"
    search = updated["retrieval.search"]["outputs"]
    assert search["dense"]["count"] == 0 and search["fts"]["count"] == 0 and search["fused"]["count"] == 0


async def test_spans_closed_when_retrieve_raises(db, test_user):
    conv, _ = await _fts_corpus(db, test_user)
    client = _mock_ls_client()
    failing = MagicMock()
    failing.embeddings.create = AsyncMock(side_effect=RuntimeError("openai down for " + SPAN_QUERY))
    with langsmith.tracing_context(enabled=True, client=client):
        async with _fresh_session() as rdb:
            with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=failing):
                with pytest.raises(RuntimeError, match="openai down"):
                    await retrieval_service.retrieve(rdb, test_user.id, conv.id, SPAN_QUERY, top_k=2)
        assert langsmith.get_current_run_tree() is None
    updated = {r["name"]: r for r in _runs(client, "update_run")}
    assert set(updated) == {"retrieval", "retrieval.embed"}
    assert all(r["error"] == "RuntimeError" for r in updated.values())
    assert SPAN_QUERY not in json.dumps(_runs(client, "create_run") + list(updated.values()), default=str)


# Tests 32-33: tracing disabled, and tracing failures.

async def test_no_client_calls_with_tracing_disabled(db, test_user, monkeypatch):
    conv, _ = await _fts_corpus(db, test_user)
    client = _mock_ls_client()
    trace_spy = MagicMock(side_effect=AssertionError("span opened with tracing off"))
    monkeypatch.setattr(retrieval, "_trace", trace_spy)
    with langsmith.tracing_context(enabled=False, client=client):
        results = await _retrieve(test_user.id, conv.id, SPAN_QUERY, 2)
    assert len(results) == 2
    assert client.mock_calls == []
    trace_spy.assert_not_called()


@pytest.mark.parametrize("broken", ["_trace", "_tracing_enabled"])
async def test_tracing_failure_is_swallowed_and_logged_once(db, test_user, monkeypatch, broken):
    conv, _ = await _fts_corpus(db, test_user)
    expected = await _retrieve(test_user.id, conv.id, SPAN_QUERY, 2)

    def boom(*args, **kwargs):
        raise RuntimeError("langsmith exploded")

    monkeypatch.setattr(retrieval, broken, boom)
    log = MagicMock()
    monkeypatch.setattr(retrieval, "logger", log)
    with langsmith.tracing_context(enabled=True, client=_mock_ls_client()):
        results = await _retrieve(test_user.id, conv.id, SPAN_QUERY, 2)
    assert _key(results) == _key(expected)
    failures = [c for c in log.warning.call_args_list if c.args and c.args[0] == "retrieval_span_failed"]
    assert len(failures) == 1
    assert failures[0].kwargs == {"error": "langsmith exploded"}
