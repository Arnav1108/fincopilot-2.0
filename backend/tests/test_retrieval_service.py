import random
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.config import settings
from app.services import retrieval
from app.services.retrieval import retrieval_service
from tests._db import TEST_DATABASE_URL

_TEST_DB_URL = TEST_DATABASE_URL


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


# ── Local fixture overrides ────────────────────────────────────────────────────

@pytest.fixture
async def db():
    async with _fresh_session() as session:
        yield session


@pytest.fixture
async def test_user(db: AsyncSession):
    user = User(clerk_user_id=f"test_{uuid.uuid4()}")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    user_id = user.id
    yield user
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()


@pytest.fixture
async def test_user_2(db: AsyncSession):
    user = User(clerk_user_id=f"test_{uuid.uuid4()}")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    user_id = user.id
    yield user
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()


# ── Helpers ───────────────────────────────────────────────────────────────────

async def make_conversation(db: AsyncSession, user_id: uuid.UUID) -> Conversation:
    conv = Conversation(user_id=user_id)
    db.add(conv)
    await db.commit()
    await db.refresh(conv)
    return conv


async def make_document(
    db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID
) -> Document:
    doc = Document(
        user_id=user_id,
        conversation_id=conversation_id,
        filename="test.pdf",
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


# ── Tests ─────────────────────────────────────────────────────────────────────

async def test_no_chunks_returns_empty(db: AsyncSession, test_user: User):
    conv = await make_conversation(db, test_user.id)
    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "revenue", top_k=5)
    assert results == []


async def test_returns_top_k(db: AsyncSession, test_user: User):
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    for i in range(10):
        emb = [random.random() for _ in range(1536)]
        await make_chunk(db, doc.id, test_user.id, conv.id, f"chunk {i}", emb, chunk_index=i)

    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "revenue", top_k=3)
    assert len(results) == 3


async def test_sorted_by_score(db: AsyncSession, test_user: User):
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    # query: unit vector along last dim → chunk_a (identical) scores 1.0,
    # chunk_b and chunk_c (orthogonal) score 0.0
    query_emb = [0.0] * 1535 + [1.0]
    chunk_a = await make_chunk(db, doc.id, test_user.id, conv.id, "best",  [0.0] * 1535 + [1.0],    chunk_index=0)
    await make_chunk(db, doc.id, test_user.id, conv.id,           "mid",  [0.0] * 1534 + [1.0, 0.0], chunk_index=1)
    await make_chunk(db, doc.id, test_user.id, conv.id,           "last", [1.0] + [0.0] * 1535,      chunk_index=2)

    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "best", top_k=3)

    assert results[0].chunk_id == chunk_a.id


async def test_user_isolation(
    db: AsyncSession, test_user: User, test_user_2: User
):
    conv1 = await make_conversation(db, test_user.id)
    conv2 = await make_conversation(db, test_user_2.id)
    doc1 = await make_document(db, test_user.id, conv1.id)
    doc2 = await make_document(db, test_user_2.id, conv2.id)
    emb = [0.0] * 1535 + [1.0]
    chunk1 = await make_chunk(db, doc1.id, test_user.id,   conv1.id, "user1", emb, chunk_index=0)
    chunk2 = await make_chunk(db, doc2.id, test_user_2.id, conv2.id, "user2", emb, chunk_index=0)

    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv1.id, "query", top_k=10)

    result_ids = {r.chunk_id for r in results}
    assert chunk1.id in result_ids
    assert chunk2.id not in result_ids


async def test_score_identical_vectors(db: AsyncSession, test_user: User):
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    emb = [0.0] * 1535 + [1.0]
    await make_chunk(db, doc.id, test_user.id, conv.id, "identical", emb, chunk_index=0)

    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(emb[:])):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "query", top_k=1)

    assert len(results) == 1
    assert abs(results[0].similarity_score - 1.0) < 1e-5


async def test_score_orthogonal_vectors(db: AsyncSession, test_user: User):
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    chunk_emb = [1.0] + [0.0] * 1535        # unit vector along dim 0
    query_emb  = [0.0, 1.0] + [0.0] * 1534  # unit vector along dim 1
    await make_chunk(db, doc.id, test_user.id, conv.id, "orthogonal", chunk_emb, chunk_index=0)

    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "query", top_k=1)

    assert len(results) == 1
    assert abs(results[0].similarity_score) < 1e-5


async def test_chunk_result_includes_document_filename(db: AsyncSession, test_user: User):
    """Every ChunkResult must carry document_filename from the parent Document row."""
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    emb = [0.0] * 1535 + [1.0]
    await make_chunk(db, doc.id, test_user.id, conv.id, "AI investment content", emb, chunk_index=0)

    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "AI", top_k=1)

    assert len(results) == 1
    assert results[0].document_filename == "test.pdf"
    assert results[0].document_type == DocumentType.other.value


async def test_chunk_result_multi_document_filenames(db: AsyncSession, test_user: User):
    """Chunks from two different documents must each carry their own filename."""
    conv = await make_conversation(db, test_user.id)

    doc_a = Document(
        user_id=test_user.id,
        conversation_id=conv.id,
        filename="Apple_2024_10K.pdf",
        doc_type=DocumentType.filing_10k,
        status=DocumentStatus.ready,
    )
    doc_b = Document(
        user_id=test_user.id,
        conversation_id=conv.id,
        filename="Apple_Q3_2024_earnings.pdf",
        doc_type=DocumentType.transcript,
        status=DocumentStatus.ready,
    )
    db.add(doc_a)
    db.add(doc_b)
    await db.commit()
    await db.refresh(doc_a)
    await db.refresh(doc_b)

    emb = [0.0] * 1535 + [1.0]
    await make_chunk(db, doc_a.id, test_user.id, conv.id, "10-K AI content", emb, chunk_index=0)
    await make_chunk(db, doc_b.id, test_user.id, conv.id, "earnings AI content", emb, chunk_index=0)

    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(rdb, test_user.id, conv.id, "AI", top_k=5)

    filenames = {r.document_filename for r in results}
    assert "Apple_2024_10K.pdf" in filenames
    assert "Apple_Q3_2024_earnings.pdf" in filenames


# ── doc_ids filter tests ───────────────────────────────────────────────────────

async def _make_two_doc_conversation(db: AsyncSession, user_id: uuid.UUID):
    """Create a conversation with two documents (A and B), one chunk each."""
    conv = await make_conversation(db, user_id)
    doc_a = Document(
        user_id=user_id,
        conversation_id=conv.id,
        filename="apple_q2_2024.pdf",
        doc_type=DocumentType.filing_10q,
        status=DocumentStatus.ready,
        ticker="AAPL",
    )
    doc_b = Document(
        user_id=user_id,
        conversation_id=conv.id,
        filename="apple_q3_2024.pdf",
        doc_type=DocumentType.filing_10q,
        status=DocumentStatus.ready,
        ticker="AAPL",
    )
    db.add(doc_a)
    db.add(doc_b)
    await db.commit()
    await db.refresh(doc_a)
    await db.refresh(doc_b)

    emb = [0.0] * 1535 + [1.0]
    await make_chunk(db, doc_a.id, user_id, conv.id, "Q2 revenue guidance content", emb, chunk_index=0)
    await make_chunk(db, doc_b.id, user_id, conv.id, "Q3 revenue guidance content", emb, chunk_index=0)
    return conv, doc_a, doc_b


async def test_doc_ids_filter_isolates_to_one_document(db: AsyncSession, test_user: User):
    """retrieve(doc_ids=[doc_a.id]) returns only chunks from doc_a."""
    conv, doc_a, doc_b = await _make_two_doc_conversation(db, test_user.id)
    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(
                rdb, test_user.id, conv.id, "revenue guidance", top_k=5, doc_ids=[doc_a.id]
            )

    assert len(results) == 1
    assert results[0].document_id == doc_a.id
    assert results[0].document_filename == "apple_q2_2024.pdf"


async def test_doc_ids_unknown_uuid_returns_empty(db: AsyncSession, test_user: User):
    """retrieve(doc_ids=[unknown_uuid]) returns [] without raising."""
    conv, _, _ = await _make_two_doc_conversation(db, test_user.id)
    unknown = uuid.uuid4()
    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(
                rdb, test_user.id, conv.id, "revenue guidance", top_k=5, doc_ids=[unknown]
            )

    assert results == []


async def test_doc_ids_none_returns_all_documents(db: AsyncSession, test_user: User):
    """retrieve(doc_ids=None) returns chunks from all documents (regression)."""
    conv, doc_a, doc_b = await _make_two_doc_conversation(db, test_user.id)
    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(
                rdb, test_user.id, conv.id, "revenue guidance", top_k=10, doc_ids=None
            )

    doc_ids_found = {r.document_id for r in results}
    assert doc_a.id in doc_ids_found
    assert doc_b.id in doc_ids_found


async def test_attribution_metadata_fields_present(db: AsyncSession, test_user: User):
    """ChunkResult.metadata must contain doc_filename, doc_ticker, doc_type, doc_filing_date."""
    conv, doc_a, _ = await _make_two_doc_conversation(db, test_user.id)
    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(
                rdb, test_user.id, conv.id, "revenue", top_k=5, doc_ids=[doc_a.id]
            )

    assert len(results) == 1
    meta = results[0].metadata
    assert meta is not None
    assert meta["doc_filename"] == "apple_q2_2024.pdf"
    assert meta["doc_ticker"] == "AAPL"
    assert meta["doc_type"] == "10-Q"
    assert meta["doc_filing_date"] is None  # not set in fixture


async def test_attribution_metadata_null_ticker(db: AsyncSession, test_user: User):
    """When Document.ticker is null, metadata['doc_ticker'] is None (not absent)."""
    conv = await make_conversation(db, test_user.id)
    doc = Document(
        user_id=test_user.id,
        conversation_id=conv.id,
        filename="generic_report.pdf",
        doc_type=DocumentType.other,
        status=DocumentStatus.ready,
        ticker=None,
    )
    db.add(doc)
    await db.commit()
    await db.refresh(doc)
    emb = [0.0] * 1535 + [1.0]
    await make_chunk(db, doc.id, test_user.id, conv.id, "some content", emb, chunk_index=0)

    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
            results = await retrieval_service.retrieve(
                rdb, test_user.id, conv.id, "content", top_k=1
            )

    assert len(results) == 1
    meta = results[0].metadata
    assert "doc_ticker" in meta
    assert meta["doc_ticker"] is None


# ── Retrieval v2: linear fusion and the single session (plan S3-7) ─────────────

QUERY_EMB = [0.0] * 1535 + [1.0]


def _with_cosine(c: float, dim: int) -> list[float]:
    """A unit vector whose cosine with QUERY_EMB is ``c``."""
    v = [0.0] * 1536
    v[dim], v[-1] = (1 - c * c) ** 0.5, c
    return v


async def _retrieve(db, user_id, conv_id, query, top_k, **kwargs):
    with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(QUERY_EMB)):
        return await retrieval_service.retrieve(db, user_id, conv_id, query, top_k=top_k, **kwargs)


async def test_linear_fusion_scores(db: AsyncSession, test_user: User):
    # Req 41a: alpha*cosine + (1-alpha)*fts_norm, 0 for a missing side; order by the
    # fusion score while similarity_score stays the cosine (D4).
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    a = await make_chunk(db, doc.id, test_user.id, conv.id, "operating margin", _with_cosine(0.9, 0), 0)
    b = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue revenue revenue", _with_cosine(0.5, 1), 1)
    c = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue and other words", _with_cosine(0.8, 2), 2)
    assert settings.HYBRID_SEARCH_ALPHA == 0.7
    results, trace = await _retrieve(db, test_user.id, conv.id, "revenue", 3, return_trace=True)
    # fts_norm: b = 1, c = 0 (min-max over the leg). a: 0.63, b: 0.35 + 0.3 = 0.65, c: 0.56.
    assert [r.chunk_id for r in results] == [b.id, a.id, c.id]
    assert [r.similarity_score for r in results] == pytest.approx([0.5, 0.9, 0.8], abs=1e-6)
    assert [m.fusion_score for m in trace.merged] == pytest.approx([0.65, 0.63, 0.56], abs=1e-6)
    assert [m.fts_norm for m in trace.merged] == pytest.approx([1.0, None, 0.0])
    assert [(m.dense_rank, m.fts_rank) for m in trace.merged] == [(3, 1), (1, None), (2, 2)]
    assert all(r.rrf_rank is None and r.rrf_score is None for r in results)


@pytest.mark.parametrize("version_known, expected", [(True, 2), (False, 3)])
async def test_single_session_used(db: AsyncSession, test_user: User, monkeypatch, version_known, expected):
    # Reqs 38, 104 (D1): the prelude and the search statement on the injected session,
    # plus the one-time pgvector version read when nothing detected it yet.
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    await make_chunk(db, doc.id, test_user.id, conv.id, "revenue grew", QUERY_EMB, 0)
    monkeypatch.setattr(retrieval, "_pgvector_version", (0, 8, 2) if version_known else None)
    statements: list[str] = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        with patch("app.database.AsyncSessionFactory", side_effect=AssertionError("second session opened")):
            results = await _retrieve(db, test_user.id, conv.id, "revenue", 5)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(results) == 1
    assert len(statements) == expected, statements
    assert "set_config" in statements[-2] and "websearch_to_tsquery" in statements[-1]
    assert retrieval._pgvector_version == (0, 8, 2)


# ── FUSION=rrf (plan S3-8; spec reqs 41, 43, 46) ───────────────────────────────

def _rrf(*ranks: int | None) -> float:
    return sum(1.0 / (60 + r) for r in ranks if r is not None)


async def test_rrf_scores_and_ranks(db: AsyncSession, test_user: User, monkeypatch):
    monkeypatch.setattr(settings, "FUSION", "rrf")
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    a = await make_chunk(db, doc.id, test_user.id, conv.id, "operating margin", _with_cosine(0.9, 0), 0)
    b = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue revenue revenue", _with_cosine(0.5, 1), 1)
    c = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue and other words", _with_cosine(0.8, 2), 2)
    results, trace = await _retrieve(db, test_user.id, conv.id, "revenue", 3, return_trace=True)
    # Dense ranks a=1, c=2, b=3; FTS ranks b=1, c=2.
    assert [r.chunk_id for r in results] == [b.id, c.id, a.id]
    assert [r.rrf_rank for r in results] == [1, 2, 3]
    assert [r.rrf_score for r in results] == pytest.approx([_rrf(3, 1), _rrf(2, 2), _rrf(1)], rel=1e-12)
    assert [r.similarity_score for r in results] == pytest.approx([0.5, 0.8, 0.9], abs=1e-6)  # D4
    assert (trace.fusion, trace.dense_k, trace.fts_k, trace.rerank_candidates) == ("rrf", 100, 100, 50)
    assert trace.hnsw_ef_search == 100
    assert all(m.fts_norm is None for m in trace.merged)
    assert [m.fusion_rank for m in trace.merged] == [1, 2, 3]


async def test_rrf_ties_broken_by_chunk_id(db: AsyncSession, test_user: User, monkeypatch):
    # x: dense 1, FTS 2; y: dense 2, FTS 1 -> equal RRF scores; the chunk id decides (D3).
    monkeypatch.setattr(settings, "FUSION", "rrf")
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    x = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue and more words", _with_cosine(0.9, 0), 0)
    y = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue revenue revenue", _with_cosine(0.8, 1), 1)
    results = await _retrieve(db, test_user.id, conv.id, "revenue", 2)
    assert results[0].rrf_score == results[1].rrf_score == _rrf(1, 2)
    assert [r.chunk_id for r in results] == sorted([x.id, y.id])


async def test_prefix_property(db: AsyncSession, test_user: User, monkeypatch):
    # Req 46: under rrf, top_k only cuts; results for a < b are a prefix.
    monkeypatch.setattr(settings, "FUSION", "rrf")
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    rng = random.Random(7)
    for i in range(14):
        text = "revenue growth" if i % 3 == 0 else f"note {i}"
        await make_chunk(db, doc.id, test_user.id, conv.id, text, _with_cosine(rng.uniform(0.1, 0.9), i), i)
    full = [r.chunk_id for r in await _retrieve(db, test_user.id, conv.id, "revenue", 10)]
    assert len(full) == 10
    for top_k in range(1, 10):
        assert [r.chunk_id for r in await _retrieve(db, test_user.id, conv.id, "revenue", top_k)] == full[:top_k]


async def test_cosine_for_fts_only_candidate(db: AsyncSession, test_user: User, monkeypatch):
    # Req 42: an FTS-only candidate still gets its real cosine (dense leg cut to 2 here).
    monkeypatch.setattr(settings, "FUSION", "rrf")
    monkeypatch.setattr(retrieval, "DENSE_K", 2)
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    for i, cos in enumerate((0.9, 0.8, 0.7)):
        await make_chunk(db, doc.id, test_user.id, conv.id, f"note {i}", _with_cosine(cos, i), i)
    lone = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue rose", _with_cosine(0.05, 10), 3)
    results, trace = await _retrieve(db, test_user.id, conv.id, "revenue", 5, return_trace=True)
    assert trace.dense_k == 2 and len(trace.vector) == 2
    (merged,) = [m for m in trace.merged if m.dense_rank is None]
    assert merged.chunk_id == lone.id and merged.fts_rank == 1
    assert merged.cosine == pytest.approx(0.05, abs=1e-6)
    by_id = {r.chunk_id: r for r in results}
    assert by_id[lone.id].similarity_score == pytest.approx(0.05, abs=1e-6)
    assert by_id[lone.id].rrf_score == pytest.approx(_rrf(None, 1))


# ── SQL filters (plan S3-10; spec reqs 29, 55) ─────────────────────────────────

async def test_filters_ticker_and_form_type(db: AsyncSession, test_user: User):
    conv = await make_conversation(db, test_user.id)
    chunks = {}
    for i, (ticker, form) in enumerate([
        ("AAPL", DocumentType.filing_10k), ("AAPL", DocumentType.filing_10q), ("MSFT", DocumentType.filing_10k),
    ]):
        doc = await make_document(db, test_user.id, conv.id)
        doc.ticker, doc.doc_type = ticker, form
        chunk = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue grew", _with_cosine(0.9 - i / 10, i), 0)
        chunk.ticker, chunk.form_type = ticker, form  # as ingestion writes them (req 70)
        await db.commit()
        chunks[(ticker, form)] = chunk.id

    async def ids(**filters):
        results, trace = await _retrieve(db, test_user.id, conv.id, "revenue", 10, return_trace=True, **filters)
        legs = {c.chunk_id for c in trace.vector} | {c.chunk_id for c in trace.fts}
        assert legs == {r.chunk_id for r in results}  # both legs are filtered, not the result
        return {r.chunk_id for r in results}

    k, q = DocumentType.filing_10k, DocumentType.filing_10q
    assert await ids() == set(chunks.values())
    assert await ids(ticker=" aapl ") == {chunks[("AAPL", k)], chunks[("AAPL", q)]}
    assert await ids(form_type=k) == {chunks[("AAPL", k)], chunks[("MSFT", k)]}
    assert await ids(ticker="AAPL", form_type=k) == {chunks[("AAPL", k)]}
    assert await ids(ticker="NVDA") == set()
    assert await ids(ticker="  ") == set(chunks.values())  # empty after stripping: no filter


# ── FTS_MODE=or (plan S4-2; spec reqs 41b, 54) ─────────────────────────────────

async def test_or_fts_matches_partial_terms(db: AsyncSession, test_user: User, monkeypatch):
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    rev = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue grew strongly", _with_cosine(0.3, 0), 0)
    mar = await make_chunk(db, doc.id, test_user.id, conv.id, "margins fell sharply", _with_cosine(0.2, 1), 1)
    await make_chunk(db, doc.id, test_user.id, conv.id, "dividend declared", _with_cosine(0.9, 2), 2)
    query = "revenue and margins guidance"
    _, trace = await _retrieve(db, test_user.id, conv.id, query, 3, return_trace=True)
    assert trace.fts == [] and trace.fts_term_count is None  # and: every term required
    monkeypatch.setattr(settings, "FTS_MODE", "or")
    _, trace = await _retrieve(db, test_user.id, conv.id, query, 3, return_trace=True)
    assert {c.chunk_id for c in trace.fts} == {rev.id, mar.id}
    assert (trace.fts_mode, trace.fts_term_count, trace.fts_terms_dropped) == ("or", 3, 0)


async def test_or_all_stopword_query_is_dense_only(db: AsyncSession, test_user: User, monkeypatch):
    monkeypatch.setattr(settings, "FTS_MODE", "or")
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    doc.ticker = "AAPL"
    await db.commit()
    await make_chunk(db, doc.id, test_user.id, conv.id, "what was the fiscal year", _with_cosine(0.9, 0), 0)
    await make_chunk(db, doc.id, test_user.id, conv.id, "aapl company filing", _with_cosine(0.5, 1), 1)
    # Every term is a stopword, a year, or the conversation's ticker (extra_stop).
    results, trace = await _retrieve(db, test_user.id, conv.id, "What was AAPL's fiscal 2025 year?", 5, return_trace=True)
    assert trace.fts_term_count == 0 and trace.fts == []
    assert [m.fusion_score for m in trace.merged] == pytest.approx([m.cosine for m in trace.merged])
    assert len(results) == 2


# ── Fiscal filter (ingestion v2 plan S7-1; reqs 42, 43) ───────────────────────

@pytest.mark.parametrize("mode, kept", [("off", {2026, 2025, None}), ("lenient", {2026, None}), ("strict", {2026})])
async def test_fiscal_filter_modes(db: AsyncSession, test_user: User, monkeypatch, mode, kept):
    from structlog.testing import capture_logs

    monkeypatch.setattr(settings, "FISCAL_FILTER", mode)
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    year_of = {}
    for i, fy in enumerate((2026, 2025, None)):
        chunk = await make_chunk(db, doc.id, test_user.id, conv.id, f"revenue guidance for the year, part {i}",
                                 [0.0] * 1535 + [1.0], chunk_index=i)
        chunk.fiscal_year = fy
        year_of[chunk.id] = fy
    await db.commit()
    query_emb = [0.0] * 1535 + [1.0]
    async with _fresh_session() as rdb:
        with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)), \
             capture_logs() as logs:
            results, trace = await retrieval_service.retrieve(
                rdb, test_user.id, conv.id, "revenue guidance", top_k=5, fiscal_year=2026, return_trace=True)
    assert {year_of[r.chunk_id] for r in results} == kept
    assert {year_of[c.chunk_id] for c in trace.vector} == kept  # dense leg filtered
    assert {year_of[c.chunk_id] for c in trace.fts} == kept  # FTS leg filtered
    ignored = [e for e in logs if e["event"] == "document_retrieval_filter_ignored"]
    assert ignored == ([{"event": "document_retrieval_filter_ignored", "filter": "fiscal_year",
                         "reason": "flag_off", "log_level": "info"}] if mode == "off" else [])

# ── Rerank header, rerank doc cap, v2 metadata (ingestion v2 plan S7-2; reqs 44, 45, Q3) ──

def _candidate(content: str, header: str | None) -> "retrieval.ChunkResult":
    return retrieval.ChunkResult(chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), similarity_score=0.5,
                                 content=content, metadata={"context_header": header})


async def _rerank_sent(monkeypatch, candidates, **flags):
    """Run _rerank with a fake provider; return (texts sent, step)."""
    from app.services.rerankers.base import RerankResult
    from app.services.rerankers.client import RerankOutcome

    for name, value in flags.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "RERANK_PROVIDER", "voyage")
    monkeypatch.setattr(retrieval, "get_reranker", lambda *a, **k: MagicMock(supports_instruction=False,
                                                                              spec=["supports_instruction"]))
    monkeypatch.setattr(retrieval, "effective_model", lambda s: "fake-model")
    sent = []

    async def fake(reranker, query, instruction, docs, top_n, timeout_s):
        sent.extend(d.text for d in docs)
        return RerankOutcome("applied", [RerankResult(d.chunk_id, 1.0 - i / 10) for i, d in enumerate(docs)], 1)

    monkeypatch.setattr(retrieval, "rerank_with_resilience", fake)
    step = await retrieval._rerank(candidates, "query", 5)
    return sent, step


@pytest.mark.parametrize("with_header", [True, False])
async def test_rerank_with_header(monkeypatch, with_header):
    v2, v1 = _candidate("Revenue rose.", "AAPL | 10-K | FY2026 | Item 7. MD&A"), _candidate("Old chunk.", None)
    sent, step = await _rerank_sent(monkeypatch, [v2, v1], RERANK_WITH_HEADER=with_header)
    assert sent == (["AAPL | 10-K | FY2026 | Item 7. MD&A\nRevenue rose.", "Old chunk."] if with_header
                    else ["Revenue rose.", "Old chunk."])
    assert step.header_sent is with_header and step.docs_truncated == 0
    assert [c.content for c in step.results] == ["Revenue rose.", "Old chunk."]  # content returned in full


async def test_rerank_doc_cap_cuts_at_the_limit_and_counts(monkeypatch):
    import tiktoken
    from structlog.testing import capture_logs

    enc = tiktoken.get_encoding("cl100k_base")
    long, short = _candidate("word " * 60, None), _candidate("short text", None)
    with capture_logs() as logs:
        sent, step = await _rerank_sent(monkeypatch, [long, short], RERANK_DOC_MAX_TOKENS=10)
    assert len(enc.encode(sent[0])) == 10 and sent[0] == enc.decode(enc.encode("word " * 60)[:10])
    assert sent[1] == "short text" and step.docs_truncated == 1
    assert step.results[0].content == "word " * 60  # the caller still gets the full content
    (event,) = [e for e in logs if e["event"] == "rerank_doc_truncated"]
    assert (event["count"], event["max_doc_tokens"]) == (1, 10) and "word" not in str(event)
    sent, step = await _rerank_sent(monkeypatch, [long], RERANK_DOC_MAX_TOKENS=0)  # 0: no cap
    assert sent == ["word " * 60] and step.docs_truncated == 0


async def test_v1_sized_chunks_are_never_truncated_at_the_default(monkeypatch):
    import tiktoken

    enc = tiktoken.get_encoding("cl100k_base")
    content = enc.decode(enc.encode("revenue margin guidance " * 400)[:800])  # a full v1 chunk
    assert settings.RERANK_DOC_MAX_TOKENS == 1500
    sent, step = await _rerank_sent(monkeypatch, [_candidate(content, None)])
    assert sent == [content] and step.docs_truncated == 0


def test_result_metadata_keys():
    new = {"section", "section_title", "chunk_type", "context_header", "fiscal_year", "fiscal_period",
           "chunker_version", "page"}
    old = {"page_numbers", "chunk_index", "source_filename", "file_type", "doc_filename", "doc_ticker",
           "doc_type", "doc_filing_date"}
    doc = Document(filename="f.htm", ticker="AAPL", doc_type=DocumentType.filing_10k)
    v1 = DocumentChunk(id=uuid.uuid4(), document_id=uuid.uuid4(), content="c", chunker_version=1, chunk_type="text",
                       chunk_metadata={"page_numbers": [0], "chunk_index": 0, "source_filename": "f.htm",
                                       "file_type": "html"})
    meta = retrieval._build_chunk_result(v1, doc, 0.5).metadata
    assert set(meta) == old | new and meta["chunker_version"] == 1 and meta["chunk_type"] == "text"
    assert all(meta[k] is None for k in new - {"chunker_version", "chunk_type"})
    v2 = DocumentChunk(id=uuid.uuid4(), document_id=uuid.uuid4(), content="c", chunker_version=2, chunk_type="table",
                       section="part2_item8", context_header="AAPL | 10-K | FY2026 | Item 8. Financial Statements",
                       fiscal_year=2026, fiscal_period="FY",
                       chunk_metadata={**v1.chunk_metadata, "section_title": "Item 8. Financial Statements",
                                       "raw_section_title": "ITEM 8.", "page": None, "table_title": "T",
                                       "table_part": "1/2", "chunker_version": 2})
    meta = retrieval._build_chunk_result(v2, doc, 0.5).metadata
    assert (meta["section"], meta["section_title"], meta["fiscal_year"], meta["fiscal_period"]) == (
        "part2_item8", "Item 8. Financial Statements", 2026, "FY")
    assert meta["context_header"].startswith("AAPL | 10-K") and meta["table_part"] == "1/2"
    assert meta["doc_ticker"] == "AAPL" and meta["doc_type"] == "10-K"  # existing keys unchanged