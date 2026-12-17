"""Statement builders of retrieval v2 (plan S3-5, X7; spec reqs 35, 39-43, 104).

Runs on the parity corpus of ``test_retrieval_parity`` (no cosine, FTS or hybrid
ties). References are version-independent: leg orders come from SQL-computed scores,
the linear pool from the pure-Python replica of Phase 0's merge, and its head from the
recorded v1 fixture.
"""
import json
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.services import retrieval
from evals.fakes import _fake_vector
from tests.test_retrieval_parity import (  # noqa: F401  (parity_corpus is a fixture)
    CONVERSATION_ID,
    FIXTURE,
    QUERIES,
    TOP_KS,
    USER_ID,
    V1_POOL_MULTIPLIER,
    _leg_scores,
    _session,
    parity_corpus,
)


def _v1_pool(cosine: dict[uuid.UUID, float], fts: dict[uuid.UUID, float], top_k: int) -> list[tuple[uuid.UUID, float]]:
    """Phase 0's whole pre-rerank pool with its scores: the vector candidates when FTS
    is empty, else the alpha merge over the union, cut to ``top_k * 3``."""
    k = top_k * V1_POOL_MULTIPLIER
    vector = dict(sorted(cosine.items(), key=lambda kv: -kv[1])[:k])
    fts_pool = dict(sorted(fts.items(), key=lambda kv: -kv[1])[:k])
    if not fts_pool:
        return list(vector.items())
    lo, hi = min(fts_pool.values()), max(fts_pool.values())
    norm = {cid: 1.0 if hi == lo else (s - lo) / (hi - lo) for cid, s in fts_pool.items()}
    alpha = settings.HYBRID_SEARCH_ALPHA
    merged = {cid: alpha * vector.get(cid, 0.0) + (1 - alpha) * norm.get(cid, 0.0) for cid in {*vector, *fts_pool}}
    return sorted(merged.items(), key=lambda kv: -kv[1])[:k]


def _search(query: str, top_k: int, query_vec=None):
    k = top_k * V1_POOL_MULTIPLIER
    return retrieval._search_statement(
        USER_ID, CONVERSATION_ID, query, query_vec or _fake_vector(query), dense_k=k, fts_k=k, pool_k=k
    )


@pytest.mark.parametrize("case", sorted(QUERIES))
@pytest.mark.parametrize("top_k", TOP_KS)
async def test_linear_search_matches_v1(parity_corpus, case, top_k):
    query = QUERIES[case]
    expected_head = json.loads(FIXTURE.read_text(encoding="utf-8"))["ids"][case][str(top_k)]
    k = top_k * V1_POOL_MULTIPLIER
    async with _session() as db:
        cosine, fts = await _leg_scores(db, query)
        result = await retrieval._run_search(db, _search(query, top_k))

    # Dense leg = v1's vector stage: the top 3k chunks by cosine, in order.
    dense_ref = sorted(cosine.items(), key=lambda kv: -kv[1])[:k]
    assert [cid for cid, _ in result.dense] == [cid for cid, _ in dense_ref]
    assert [s for _, s in result.dense] == pytest.approx([s for _, s in dense_ref])
    # FTS leg = v1's FTS stage: the top 3k matches by raw ts_rank_cd.
    fts_ref = sorted(fts.items(), key=lambda kv: -kv[1])[:k]
    assert [cid for cid, _ in result.fts] == [cid for cid, _ in fts_ref]
    assert [s for _, s in result.fts] == pytest.approx([s for _, s in fts_ref])

    # Fused pool = v1's merged pool, in order and with v1's scores.
    pool_ref = _v1_pool(cosine, fts, top_k)
    rows = result.rows
    assert [r.chunk.id for r in rows] == [cid for cid, _ in pool_ref]
    assert [r.fusion_score for r in rows] == pytest.approx([s for _, s in pool_ref])
    assert [str(r.chunk.id) for r in rows[:top_k]] == expected_head
    assert [r.fusion_rank for r in rows] == list(range(1, len(rows) + 1))
    assert result.fused_pre_truncation_count == len({*dict(dense_ref), *dict(fts_ref)})

    dense_rank = {cid: i for i, (cid, _) in enumerate(result.dense, start=1)}
    fts_rank = {cid: i for i, (cid, _) in enumerate(result.fts, start=1)}
    for r in rows:
        assert r.dense_rank == dense_rank.get(r.chunk.id)
        assert r.fts_rank == fts_rank.get(r.chunk.id)
        assert r.cosine == pytest.approx(cosine[r.chunk.id])  # every row, FTS-only included (req 42)
        assert (r.fts_score is None) == (r.fts_norm is None) == (r.fts_rank is None)
        if r.fts_rank is not None:
            assert r.fts_score == pytest.approx(fts[r.chunk.id]) and 0.0 <= r.fts_norm <= 1.0
        assert r.document.id == r.chunk.document_id


@pytest.mark.parametrize("top_k", TOP_KS)
async def test_fts_empty_pool_is_dense_pool(parity_corpus, top_k):
    async with _session() as db:
        result = await retrieval._run_search(db, _search(QUERIES["fts_empty"], top_k))
    assert result.fts == []
    assert [(r.chunk.id, r.fusion_score) for r in result.rows] == pytest.approx(result.dense)
    assert all(r.fusion_score == r.cosine and r.fts_rank is None for r in result.rows)
    assert result.fused_pre_truncation_count == len(result.dense)


async def test_equal_fts_scores_normalise_to_one(parity_corpus):
    # "iphone" occurs once in each of the 7 matching chunks, so every ts_rank_cd is equal.
    async with _session() as db:
        result = await retrieval._run_search(db, _search("iphone", 10))
    assert len(result.fts) == 7 and len({s for _, s in result.fts}) == 1
    matched = [r for r in result.rows if r.fts_rank is not None]
    assert len(matched) == 7 and all(r.fts_norm == 1.0 for r in matched)
    alpha = settings.HYBRID_SEARCH_ALPHA
    for r in result.rows:
        dense = r.cosine if r.dense_rank is not None else 0.0
        assert r.fusion_score == pytest.approx(alpha * dense + (1 - alpha) * (r.fts_norm or 0.0))


async def test_empty_scope_returns_nothing(parity_corpus):
    statement = retrieval._search_statement(
        USER_ID, uuid.uuid4(), "iPhone", _fake_vector("iPhone"), dense_k=3, fts_k=3, pool_k=3
    )
    async with _session() as db:
        result = await retrieval._run_search(db, statement)
    assert result == retrieval.SearchResult(rows=[], dense=[], fts=[], fused_pre_truncation_count=0)


def test_query_text_is_bound_never_interpolated():
    query = "zebra' OR 1=1 --"
    statement = retrieval._search_statement(
        USER_ID, CONVERSATION_ID, query, _fake_vector(query), dense_k=3, fts_k=3, pool_k=3
    )
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "zebra" not in str(compiled) and str(USER_ID) not in str(compiled)
    assert query in compiled.params.values()


def test_unknown_fusion_or_fts_mode_rejected():
    with pytest.raises(ValueError, match="unsupported fusion/fts_mode"):
        retrieval._search_statement(
            USER_ID, CONVERSATION_ID, "q", [0.0] * 1536, dense_k=3, fts_k=3, pool_k=3, fts_mode="phrase"
        )


def test_or_terms_are_one_bind_parameter():
    # Req 54: to_tsquery over ' | '.join(terms), bound; never interpolated.
    statement = retrieval._search_statement(
        USER_ID, CONVERSATION_ID, "raw query text", [0.0] * 1536, dense_k=3, fts_k=3, pool_k=3,
        fts_mode="or", or_terms=["revenue", "margins"],
    )
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "to_tsquery" in str(compiled) and "websearch_to_tsquery" not in str(compiled)
    assert "revenue" not in str(compiled) and "raw query text" not in compiled.params.values()
    assert "revenue | margins" in compiled.params.values()
    empty = retrieval._search_statement(
        USER_ID, CONVERSATION_ID, "q", [0.0] * 1536, dense_k=3, fts_k=3, pool_k=3, fts_mode="or", or_terms=[],
    )
    assert "false" in str(empty.compile(dialect=postgresql.dialect())).lower()


async def test_dense_leg_is_v1_vector_stage(parity_corpus):
    # The dense leg = v1's vector stage: the top 3k chunks by cosine, in order.
    query = QUERIES["fts_match"]
    async with _session() as db:
        cosine, _ = await _leg_scores(db, query)
        rows = (await db.execute(
            retrieval.dense_leg_statement(USER_ID, CONVERSATION_ID, _fake_vector(query), limit=15)
        )).all()
    ref = sorted(cosine.items(), key=lambda kv: -kv[1])[:15]
    assert [r.id for r in rows] == [cid for cid, _ in ref]
    assert [1 - r.distance for r in rows] == pytest.approx([s for _, s in ref])


def test_ids_and_vector_are_bound_never_interpolated():
    vec = _fake_vector("anything")
    statements = [
        retrieval.dense_leg_statement(USER_ID, CONVERSATION_ID, vec, limit=3),
        retrieval._prelude_statement(USER_ID, CONVERSATION_ID, ef_search=100, iterative_scan=True),
    ]
    for statement in statements:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert str(USER_ID) not in sql and str(CONVERSATION_ID) not in sql
        assert repr(vec[0]) not in sql


@pytest.mark.parametrize("iterative_scan", [True, False])
async def test_prelude_sets_local_settings_and_reads_tickers(parity_corpus, iterative_scan):
    async with _session() as db:
        before = (await db.execute(text("SELECT current_setting('hnsw.iterative_scan', true)"))).scalar()
        await db.rollback()
        prelude = await retrieval._run_prelude(
            db, USER_ID, CONVERSATION_ID, ef_search=150, iterative_scan=iterative_scan
        )
        assert prelude.ef_search == 150
        assert prelude.tickers == ["aapl"]
        assert prelude.iterative_scan == ("strict_order" if iterative_scan else None)
        shown = (await db.execute(text("SELECT current_setting('hnsw.ef_search')"))).scalar()
        scan = (await db.execute(text("SELECT current_setting('hnsw.iterative_scan', true)"))).scalar()
        assert shown == "150"
        assert scan == ("strict_order" if iterative_scan else before)
        await db.rollback()
        # Transaction-local (req 36): gone once the caller's transaction ends.
        after = (await db.execute(text("SELECT current_setting('hnsw.ef_search', true)"))).scalar()
        assert after != "150"


async def test_prelude_without_tickers_still_returns_settings(parity_corpus):
    async with _session() as db:
        prelude = await retrieval._run_prelude(db, USER_ID, uuid.uuid4(), ef_search=100, iterative_scan=False)
    assert prelude == retrieval.PreludeResult(ef_search=100, iterative_scan=None, tickers=[])
