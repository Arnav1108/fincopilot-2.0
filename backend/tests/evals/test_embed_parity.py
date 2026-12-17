"""Tests for evals.embed_parity (plan S1-8, tests X13). Mocked embedder on the S1-5 corpus."""
import json
import math
import uuid

import pytest
from sqlalchemy import event, select

from app.models.document import DocumentChunk
from app.services import retrieval
from evals import embed_parity
from evals.fakes import fake_embed
from tests.evals.test_e2e_mocked import _chunk_text, session_factory, synthetic_corpus  # noqa: F401

PERTURBED_TEXT = _chunk_text(0, 0)  # chunk_index 0, so it is among the first 5 in (chunk_index, id) order


def _args(corpus, n=5):
    return embed_parity.build_parser().parse_args(["--n", str(n), "--manifest", str(corpus["manifest_path"])])


@pytest.fixture
def sql_spy(session_factory):  # noqa: F811
    statements: list[str] = []
    engine = session_factory.kw["bind"].sync_engine

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    yield statements
    event.remove(engine, "before_cursor_execute", record)


def _rotated(vec: list[float], cos: float) -> list[float]:
    """A unit vector at exactly ``cos`` to unit ``vec``: mix in an axis ``vec`` does not use."""
    axis = next(i for i, v in enumerate(vec) if v == 0.0)
    out = [cos * v for v in vec]
    out[axis] = math.sqrt(1 - cos * cos)
    return out


async def test_identical_vectors_exit_0(session_factory, synthetic_corpus, monkeypatch, capsys):  # noqa: F811
    calls = []

    async def same(text):
        calls.append(text)
        return await fake_embed(text)  # the corpus was embedded with fake_embed

    monkeypatch.setattr(retrieval, "_embed_query", same)
    assert await embed_parity.run(_args(synthetic_corpus), session_factory=session_factory) == 0
    assert len(calls) == 5
    assert "OK: all 5 cosines >= 0.999" in capsys.readouterr().out


async def test_perturbed_vector_exits_1_and_names_the_chunk(
    session_factory, synthetic_corpus, monkeypatch, capsys  # noqa: F811
):
    async def one_off(text):
        vec = await fake_embed(text)
        return _rotated(vec, 0.99) if text == PERTURBED_TEXT else vec

    monkeypatch.setattr(retrieval, "_embed_query", one_off)
    conversation_id = json.loads(synthetic_corpus["manifest_path"].read_text(encoding="utf-8"))["conversation_id"]
    async with session_factory() as db:
        chunk_id = (await db.execute(select(DocumentChunk.id).where(
            DocumentChunk.conversation_id == uuid.UUID(conversation_id), DocumentChunk.content == PERTURBED_TEXT,
        ))).scalar_one()
    assert await embed_parity.run(_args(synthetic_corpus), session_factory=session_factory) == 1
    out = capsys.readouterr().out
    assert f"{chunk_id}  cosine 0.990000  BELOW THRESHOLD" in out
    assert f"FAIL: 1 of 5 below 0.999: {chunk_id}" in out


async def test_wrong_length_vector_exits_2(session_factory, synthetic_corpus, monkeypatch):  # noqa: F811
    async def short(text):
        return [0.1] * 10

    monkeypatch.setattr(retrieval, "_embed_query", short)
    with pytest.raises(SystemExit) as exc:
        await embed_parity.run(_args(synthetic_corpus), session_factory=session_factory)
    assert exc.value.code == 2


async def test_parity_never_writes(session_factory, synthetic_corpus, monkeypatch, sql_spy):  # noqa: F811
    monkeypatch.setattr(retrieval, "_embed_query", fake_embed)
    assert await embed_parity.run(_args(synthetic_corpus), session_factory=session_factory) == 0
    assert sql_spy, "the spy saw no statement"
    verbs = {s.lstrip().split(None, 1)[0].upper() for s in sql_spy}
    assert verbs <= {"SELECT", "BEGIN", "COMMIT", "ROLLBACK"}, verbs


async def test_n_below_1_exits_2(session_factory, synthetic_corpus):  # noqa: F811
    with pytest.raises(SystemExit) as exc:
        await embed_parity.run(_args(synthetic_corpus, n=0), session_factory=session_factory)
    assert exc.value.code == 2
