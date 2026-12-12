"""Statement builders of retrieval v2 (plan S3-5, X7; spec reqs 35, 39-43, 104).

Runs on the parity corpus of ``test_retrieval_parity`` (no cosine, FTS or hybrid
ties). References are version-independent: leg orders come from SQL-computed scores.
"""
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from app.services import retrieval
from evals.fakes import _fake_vector
from tests.test_retrieval_parity import (  # noqa: F401  (parity_corpus is a fixture)
    CONVERSATION_ID,
    QUERIES,
    USER_ID,
    _leg_scores,
    _session,
    parity_corpus,
)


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
