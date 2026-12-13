"""Tests for evals.judge_external (plan J-1 X14a; J-2 X14b). DB-backed for chunk text; no network."""
import json
import uuid

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from evals import judge_external
from evals.evaluators import ABSTENTION_PROMPT, FAITHFULNESS_PROMPT, judge_prompt_sha256
from tests._db import TEST_DATABASE_URL

NAME = "MSFT_10-K_2024-06-30.htm"


def test_rubric_texts_equal_the_prompt_constants_and_record_their_sha():
    rubric = judge_external.load_rubric()
    assert rubric["rubric_id"] == "rag-judge-v1"
    texts = {name: entry["text"] for name, entry in rubric["rubrics"].items()}
    assert texts == {"faithfulness": FAITHFULNESS_PROMPT, "abstention": ABSTENTION_PROMPT}
    assert {name: entry["sha256"] for name, entry in rubric["rubrics"].items()} == judge_prompt_sha256()
    assert [rubric["rubrics"][n]["output_field"] for n in ("faithfulness", "abstention")] == ["faithfulness", "abstained"]


def test_tampered_rubric_exits_2(tmp_path):
    rubric = judge_external.load_rubric()
    rubric["rubrics"]["abstention"]["text"] += " Be lenient."
    path = tmp_path / "v1.json"
    path.write_text(json.dumps(rubric), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        judge_external.load_rubric(path)
    assert exc.value.code == 2


@pytest.fixture
async def session_factory():
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def chunks(session_factory):
    """Two chunks of one document; yields their ids and the document id."""
    async with session_factory() as db:
        user = User(clerk_user_id=f"test_{uuid.uuid4()}")
        db.add(user)
        await db.commit()
        conv = Conversation(user_id=user.id, title="judge export")
        db.add(conv)
        await db.commit()
        doc = Document(user_id=user.id, conversation_id=conv.id, filename=NAME, ticker="MSFT",
                       doc_type=DocumentType.filing_10k, status=DocumentStatus.ready, chunk_count=2)
        db.add(doc)
        await db.commit()
        rows = [DocumentChunk(document_id=doc.id, user_id=user.id, conversation_id=conv.id, chunk_index=i,
                              content=text) for i, text in enumerate(("Cloud revenue was 135 billion.", "Other text."))]
        db.add_all(rows)
        await db.commit()
        yield {"ids": [str(r.id) for r in rows], "doc": str(doc.id)}
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


def _phase0_answers(tmp_path, ids, doc):
    """A Phase 0-shaped (schema 1) answers file with the judge fields already filled."""
    def example(i, answerable, error=None, rag_used=True, chunk_ids=ids):
        return {"id": f"q{i:03d}", "category": "figure_text", "answerable": answerable, "question": f"Question {i}?",
                "final_output": f"Answer {i} [1].", "rag_used": rag_used, "error": error,
                "synth_chunks": [{"n": n, "chunk_id": c, "document_id": doc, "score": 0.5}
                                 for n, c in enumerate(chunk_ids, 1)],
                "scores": {"faithfulness": 1.0, "abstention_correct": True}, "abstained": False,
                "judge_raw": {"faithfulness": {"supported_claims": 1, "unsupported_claims": 0, "unsupported": []},
                              "abstention": {"abstained": False}}}
    examples = [example(1, True), example(2, True, error="RuntimeError: x"), example(3, False),
                example(4, True, rag_used=False, chunk_ids=[])]
    path = tmp_path / "answers-20261209T194854Z-409b11b.json"
    path.write_text(json.dumps({"kind": "answers", "schema_version": 1, "config": {"judge_model": "gpt-4o"},
                                "examples": examples}), encoding="utf-8")
    return path


async def test_export_phase0_file_rebuilds_the_synthesizer_context(session_factory, chunks, tmp_path):
    path = _phase0_answers(tmp_path, chunks["ids"], chunks["doc"])
    out = await judge_external.export(path, session_factory=session_factory)
    assert out.name == "answers-20261209T194854Z-409b11b-judge-input.jsonl"
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [line["id"] for line in lines] == ["q001", "q003", "q004"]  # the errored example is excluded
    q1, q3, q4 = lines
    assert q1["chunks"] == f"[1] [Source: {NAME}] Cloud revenue was 135 billion.\n\n[2] [Source: {NAME}] Other text."
    assert (q1["answer"], q1["question"], q1["answerable"]) == ("Answer 1 [1].", "Question 1?", True)
    assert [line["rubrics"] for line in lines] == [["faithfulness", "abstention"], ["abstention"], ["abstention"]]
    assert q4["chunks"] == ""


async def test_export_exits_2_on_a_chunk_missing_from_the_database(session_factory, chunks, tmp_path):
    path = _phase0_answers(tmp_path, [*chunks["ids"], str(uuid.uuid4())], chunks["doc"])
    with pytest.raises(SystemExit) as exc:
        await judge_external.export(path, session_factory=session_factory)
    assert exc.value.code == 2


async def test_export_exits_2_on_a_file_that_is_not_answers(session_factory, tmp_path):
    path = tmp_path / "retrieval.json"
    path.write_text(json.dumps({"kind": "retrieval"}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        await judge_external.export(path, session_factory=session_factory)
    assert exc.value.code == 2
