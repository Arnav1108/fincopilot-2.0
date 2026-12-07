"""Tests for RetrievalService.retrieve(return_trace=True) (spec tests 29-33).

DB-backed against fincopilot_test. The fixture helpers are copied from
test_retrieval_service.py, where they are private to that module.
"""
import random
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.services.retrieval import RetrievalTrace, retrieval_service

_base, _ = settings.DATABASE_URL.rsplit("/", 1)
_TEST_DB_URL = f"{_base}/fincopilot_test"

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
    assert trace.top_k == 3 and trace.candidate_k == 9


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
