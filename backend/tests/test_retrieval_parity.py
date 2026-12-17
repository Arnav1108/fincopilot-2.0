"""Ranking parity with the Phase 0 (v1) retrieval code (spec req 5, plan S3-1).

A fixed corpus (fixed UUIDs, ``fake_embed`` vectors, no cosine, FTS or hybrid ties)
is retrieved with the default flags for ``top_k`` 1, 5 and 10, once with a query whose
FTS leg matches and once with a query whose FTS leg is empty. ``RECORD_PARITY=1``
records v1's ordered chunk ids into ``tests/fixtures/retrieval_v1_parity.json``;
otherwise the test compares the current code against that file. The fixture is
recorded once, on the v1 code, and never re-recorded after v2 lands.

Version-independent self-checks run in both modes: the corpus has no ties, the FTS
leg matches (or not) as designed, and a pure-Python replica of v1's alpha merge
reproduces the recorded order.
"""
import json
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.services.retrieval import retrieval_service
from evals.fakes import _fake_vector, fake_embed
from tests._db import TEST_DATABASE_URL

FIXTURE = Path(__file__).parent / "fixtures" / "retrieval_v1_parity.json"
TOP_KS = (1, 5, 10)
QUERIES = {"fts_match": "iPhone net sales growth", "fts_empty": "zebra net sales growth dividend"}
V1_POOL_MULTIPLIER = 3  # Phase 0's _RERANK_CANDIDATE_MULTIPLIER
MIN_GAP = 1e-6  # well above float4 rounding of the stored vectors

_NS = uuid.UUID("5e1f0c3a-6d2b-4c1e-9a7f-0b8d2e4f6a10")
USER_ID = uuid.uuid5(_NS, "user")
CONVERSATION_ID = uuid.uuid5(_NS, "conversation")
DOCUMENT_ID = uuid.uuid5(_NS, "document")
CLERK_ID = "parity_v1_fixture"

FILLER = (
    "amber basalt cedar delta ember fjord granite harbor indigo juniper kelp lagoon meadow "
    "nickel orchid pebble quartz raven sierra timber umber velvet willow xenon yarrow zinc "
    "anchor bramble cobalt dune egret falcon garnet heron iris jasper kestrel lotus marble "
    "nutmeg onyx pine"
).split()


def chunk_text(i: int) -> str:
    """Chunk i has 2i+1 distinct filler words, so every chunk has its own norm. Every
    third chunk holds all four ``fts_match`` terms, with i//3 fillers between "iphone"
    and "net" so their ts_rank_cd values differ."""
    words = FILLER[: 2 * i + 1]
    if i % 3 == 0:
        gap = i // 3
        return " ".join(["iphone", *words[:gap], "net", "sales", *words[gap:], "growth"])
    return " ".join(["net", "sales", *words])


CHUNKS = [(uuid.uuid5(_NS, f"chunk-{i}"), chunk_text(i)) for i in range(20)]


@asynccontextmanager
async def _session():
    engine = create_async_engine(TEST_DATABASE_URL, echo=False, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.fixture
async def parity_corpus():
    async with _session() as db:
        await db.execute(delete(User).where(User.clerk_user_id == CLERK_ID))
        db.add(User(id=USER_ID, clerk_user_id=CLERK_ID))
        db.add(Conversation(id=CONVERSATION_ID, user_id=USER_ID))
        db.add(Document(
            id=DOCUMENT_ID, user_id=USER_ID, conversation_id=CONVERSATION_ID, filename="parity.htm",
            doc_type=DocumentType.filing_10k, ticker="AAPL", status=DocumentStatus.ready,
        ))
        await db.flush()
        for i, (chunk_id, content) in enumerate(CHUNKS):
            db.add(DocumentChunk(
                id=chunk_id, document_id=DOCUMENT_ID, user_id=USER_ID, conversation_id=CONVERSATION_ID,
                chunk_index=i, content=content, embedding=_fake_vector(content),
            ))
        await db.commit()
    try:
        yield
    finally:
        async with _session() as db:
            await db.execute(delete(User).where(User.id == USER_ID))
            await db.commit()


async def _leg_scores(db: AsyncSession, query: str) -> tuple[dict[uuid.UUID, float], dict[uuid.UUID, float]]:
    """Cosine for every chunk and raw ts_rank_cd for every FTS match, both from SQL."""
    qvec = "[" + ",".join(repr(v) for v in _fake_vector(query)) + "]"
    rows = (await db.execute(
        text(
            "SELECT id, 1 - (embedding <=> CAST(:q AS vector)) AS cos, "
            "CASE WHEN content_tsv @@ websearch_to_tsquery('english', :t) "
            "THEN ts_rank_cd(content_tsv, websearch_to_tsquery('english', :t)) END AS fts "
            "FROM document_chunks WHERE conversation_id = :c"
        ),
        {"q": qvec, "t": query, "c": CONVERSATION_ID},
    )).all()
    cosine = {r.id: float(r.cos) for r in rows}
    fts = {r.id: float(r.fts) for r in rows if r.fts is not None}
    return cosine, fts


def _assert_no_ties(values: list[float], what: str) -> None:
    ordered = sorted(values, reverse=True)
    gaps = [a - b for a, b in zip(ordered, ordered[1:])]
    assert not gaps or min(gaps) > MIN_GAP, f"{what} has a tie (min gap {min(gaps):.2e})"


def _v1_replica(cosine: dict[uuid.UUID, float], fts: dict[uuid.UUID, float], top_k: int) -> list[str]:
    """Phase 0's ranking in pure Python: top 3k by cosine, top 3k FTS rows min-max
    normalised, alpha-merged over the union (0 for a missing side), cut to top_k."""
    k = top_k * V1_POOL_MULTIPLIER
    vector = dict(sorted(cosine.items(), key=lambda kv: -kv[1])[:k])
    fts_pool = dict(sorted(fts.items(), key=lambda kv: -kv[1])[:k])
    if not fts_pool:
        merged = vector
    else:
        lo, hi = min(fts_pool.values()), max(fts_pool.values())
        norm = {cid: 1.0 if hi == lo else (s - lo) / (hi - lo) for cid, s in fts_pool.items()}
        alpha = settings.HYBRID_SEARCH_ALPHA
        merged = {
            cid: alpha * vector.get(cid, 0.0) + (1 - alpha) * norm.get(cid, 0.0)
            for cid in [*vector, *(c for c in fts_pool if c not in vector)]
        }
        _assert_no_ties(list(merged.values()), f"hybrid score (top_k={top_k})")
    return [str(cid) for cid, _ in sorted(merged.items(), key=lambda kv: -kv[1])[:top_k]]


async def test_linear_and_passthrough_parity_with_v1(parity_corpus):
    assert settings.HYBRID_SEARCH_ALPHA == 0.7  # the defaults are the Phase 0 rung
    recorded: dict[str, dict[str, list[str]]] = {}
    async with _session() as db:
        for case, query in QUERIES.items():
            cosine, fts = await _leg_scores(db, query)
            assert len(cosine) == len(CHUNKS)
            _assert_no_ties(list(cosine.values()), f"{case} cosine")
            _assert_no_ties(list(fts.values()), f"{case} ts_rank_cd")
            if case == "fts_match":
                assert len(fts) == 7  # chunks 0, 3, ..., 18
            else:
                assert fts == {}
            recorded[case] = {}
            for top_k in TOP_KS:
                with patch("app.services.retrieval._embed_query", fake_embed):
                    results = await retrieval_service.retrieve(db, USER_ID, CONVERSATION_ID, query, top_k=top_k)
                ids = [str(r.chunk_id) for r in results]
                assert ids == _v1_replica(cosine, fts, top_k), f"{case} top_k={top_k}"
                recorded[case][str(top_k)] = ids

    if os.environ.get("RECORD_PARITY") == "1":
        FIXTURE.parent.mkdir(exist_ok=True)
        FIXTURE.write_text(
            json.dumps({"queries": QUERIES, "top_ks": list(TOP_KS), "ids": recorded}, indent=2) + "\n",
            encoding="utf-8",
        )
        return
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert expected["queries"] == QUERIES and expected["top_ks"] == list(TOP_KS)
    assert recorded == expected["ids"]
