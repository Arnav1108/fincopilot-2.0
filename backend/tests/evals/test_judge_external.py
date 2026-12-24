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
from evals import judge_external, run_answers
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
    assert [line["faithfulness_applies"] for line in lines] == [True, False, False]  # A37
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


# ── J-2: ingest (X14b) ─────────────────────────────────────────────────────

def _example(i, *, answerable=True, rag_used=True, faith=0.75, abstained=False, error=None, category="figure_text",
             no_claims=False):
    judged = error is None
    faith = None if no_claims else faith
    return {
        "id": f"q{i:03d}", "category": category, "answerable": answerable, "question": f"Question {i}?",
        "classification": "simple", "router_override_hit": False, "plan": [], "retrieval_queries": [],
        "filters_used": False, "tools_called": [], "stubbed_tool_calls": {},
        "retrieval_outcome": "retrieval_hit" if answerable and judged else None, "rag_used": rag_used,
        "synth_chunks": [], "final_output": f"Answer {i}.", "citations": [], "citations_out_of_range": 0,
        "error": error, "latency_ms": 1.0,
        "scores": {"figure_match": None, "figure_recall": None,
                   "faithfulness": faith if answerable and rag_used and judged else None,
                   "abstention_correct": (abstained if not answerable else not abstained) if judged else None,
                   "citations_out_of_range": 0},
        "judge_raw": {"faithfulness": {"supported_claims": 0, "unsupported_claims": 0, "unsupported": []}
                      if no_claims else None, "abstention": None}, "judge_errors": {},
        "abstained": abstained if judged else None,
    }


def _answers(tmp_path):
    """A Phase 0-shaped (schema 1) answers file with recorded internal judge scores."""
    examples = [_example(1), _example(2, faith=0.5, abstained=True), _example(4, rag_used=False),
                _example(3, answerable=False, abstained=True, category="unanswerable"),
                _example(5, error="RuntimeError: x"), _example(6, no_claims=True)]  # q006: the q022 pattern
    out = run_answers.build_output(run_id="r", config={"judge_model": "gpt-4o", "live_tools": False},
                                   examples=examples, duration_s=1.0, partial=False,
                                   langsmith={"dataset": None, "experiment_name": None, "url": None})
    out["schema_version"] = 1
    if tmp_path is None:
        return None, out
    path = tmp_path / "answers-20261209T194854Z-409b11b.json"
    path.write_text(json.dumps(out), encoding="utf-8")
    return path, out


def _recorded(out):
    """Judge output equal to the recorded scores: records q001, q002, q004, q003, q006 (r[0]..r[4])."""
    return judge_external.recorded_judge_output(out, "rag-judge-v1")


def test_recorded_output_marks_only_zero_claim_answers():
    records = _recorded(_answers_shape())
    assert [r["id"] for r in records] == ["q001", "q002", "q004", "q003", "q006"]
    assert [r.get("no_factual_claims") for r in records] == [None, None, None, None, True]
    assert [r["faithfulness"] for r in records] == [0.75, 0.5, None, None, None]


def _answers_shape():
    return _answers(None)[1]


def _ingest(tmp_path, path, records, label="claude-2026-12"):
    judge_path = tmp_path / "judge-output.json"
    judge_path.write_text(json.dumps(records), encoding="utf-8")
    return judge_external.main(["ingest", "--answers", str(path), "--judge-output", str(judge_path), "--label", label])


def test_parity_rejudge_with_recorded_scores_reproduces_the_metrics(tmp_path):
    path, out = _answers(tmp_path)
    before = path.read_bytes()
    assert _ingest(tmp_path, path, _recorded(out)) == 0
    assert path.read_bytes() == before  # the input is never overwritten
    merged = json.loads(path.with_name(f"{path.stem}-judged.json").read_text(encoding="utf-8"))
    assert merged["summary"] == out["summary"] and merged["by_category"] == out["by_category"]
    assert [e["scores"] for e in merged["examples"]] == [e["scores"] for e in out["examples"]]
    rubric = judge_external.load_rubric()
    assert merged["config"]["judge"] == "external:claude-2026-12"
    assert merged["config"]["judge_rubric_id"] == "rag-judge-v1"
    assert merged["config"]["judge_rubric_sha256"] == {n: rubric["rubrics"][n]["sha256"] for n in rubric["rubrics"]}
    q6 = merged["examples"][-1]  # q022 pattern: marker + null accepted, still counted as unscored
    assert (q6["id"], q6["scores"]["faithfulness"], q6["judge_raw"]["faithfulness"]) == ("q006", None, {"no_factual_claims": True})


def test_merged_summary_equals_summarise_over_the_new_scores(tmp_path):
    path, out = _answers(tmp_path)
    records = _recorded(out)
    records[0].update(faithfulness=0.25, abstained=True)  # q001: answerable, so now a false abstention
    assert _ingest(tmp_path, path, records) == 0
    merged = json.loads(path.with_name(f"{path.stem}-judged.json").read_text(encoding="utf-8"))
    q1 = merged["examples"][0]
    assert (q1["scores"]["faithfulness"], q1["abstained"], q1["scores"]["abstention_correct"]) == (0.25, True, False)
    expected = run_answers.summarise(merged["examples"])
    assert {k: merged["summary"][k] for k in expected} == expected
    assert merged["summary"]["faithfulness_mean"] == pytest.approx((0.25 + 0.5) / 2)


@pytest.mark.parametrize("change, fragment", [
    (lambda r: r.pop(0), "id q001: missing"),
    (lambda r: r.append(dict(r[0])), "id q001: duplicate record"),
    (lambda r: r.append({**r[0], "id": "q999"}), "id q999: unknown id"),
    (lambda r: r[1].update(rubric_id="rag-judge-v0"), "id q002: rubric_id is 'rag-judge-v0'"),
    (lambda r: r[0].update(faithfulness=None), "id q001: faithfulness is null but the faithfulness rubric applies"),
    (lambda r: r[4].pop("no_factual_claims"), "id q006: faithfulness is null but the faithfulness rubric applies"),
    (lambda r: r[4].update(faithfulness=0.5), "id q006: no_factual_claims is true, so faithfulness must be null"),
    (lambda r: r[4].update(no_factual_claims="yes"), "id q006: no_factual_claims is 'yes'"),
    (lambda r: r[2].update(no_factual_claims=True), "id q004: no_factual_claims is allowed only where"),
    (lambda r: r[3].update(no_factual_claims=True), "id q003: no_factual_claims is allowed only where"),
    (lambda r: r[0].update(faithfulness=1.5), "id q001: faithfulness is 1.5"),
    (lambda r: r[0].update(faithfulness="0.5"), "id q001: faithfulness is '0.5'"),
    (lambda r: r[0].pop("faithfulness"), "id q001: faithfulness is required"),
    (lambda r: r[3].update(faithfulness=0.5), "id q003: faithfulness must be null"),
    (lambda r: r[2].update(faithfulness=0.5), "id q004: faithfulness must be null"),
    (lambda r: r[1].update(abstained=None), "id q002: abstained is required"),
    (lambda r: r[1].update(abstained="no"), "id q002: abstained is 'no'"),
])
def test_each_validation_failure_exits_1_and_names_the_id(tmp_path, capsys, change, fragment):
    path, out = _answers(tmp_path)
    records = _recorded(out)
    change(records)
    with pytest.raises(SystemExit) as exc:
        _ingest(tmp_path, path, records)
    assert exc.value.code == 1 and fragment in capsys.readouterr().out
    assert not path.with_name(f"{path.stem}-judged.json").exists()


def test_unreadable_judge_output_or_bad_label_exits_2(tmp_path):
    path, out = _answers(tmp_path)
    (tmp_path / "judge-output.json").write_text("{not json", encoding="utf-8")
    for argv in (["--judge-output", str(tmp_path / "judge-output.json"), "--label", "x"],
                 ["--judge-output", str(tmp_path / "missing.json"), "--label", "x"]):
        with pytest.raises(SystemExit) as exc:
            judge_external.main(["ingest", "--answers", str(path), *argv])
        assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        _ingest(tmp_path, path, _recorded(out), label="bad label")
    assert exc.value.code == 2


# ── Agent v2 T27: the export follows SYNTH_CHUNK_CAP; the rubric is unchanged ──

RUBRIC_SHA256 = {  # rubrics/v1.json as of agent v2 (spec R50, D-P3-9)
    "faithfulness": "9b98dcd87e7088e06cd1da6fd53fa27d3234bd38225e8fd312e79f427bb3b034",
    "abstention": "2eb8f6de79bcbff0c1aab5ca0f37fd6d5044adead1541d95314672bdba5ddd78",
}


@pytest.fixture
async def five_chunks(session_factory):
    async with session_factory() as db:
        user = User(clerk_user_id=f"test_{uuid.uuid4()}")
        db.add(user)
        await db.commit()
        conv = Conversation(user_id=user.id, title="judge export cap")
        db.add(conv)
        await db.commit()
        doc = Document(user_id=user.id, conversation_id=conv.id, filename=NAME, ticker="MSFT",
                       doc_type=DocumentType.filing_10k, status=DocumentStatus.ready, chunk_count=5)
        db.add(doc)
        await db.commit()
        rows = [DocumentChunk(document_id=doc.id, user_id=user.id, conversation_id=conv.id, chunk_index=i,
                              content=f"Chunk text {i}.") for i in range(5)]
        db.add_all(rows)
        await db.commit()
        yield {"ids": [str(r.id) for r in rows], "doc": str(doc.id)}
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


async def test_t27_export_from_a_cap_3_state_lists_3_chunks(session_factory, five_chunks, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "SYNTH_CHUNK_CAP", 3)
    reranked = [{"content": f"Chunk text {i}.", "score": 0.5,
                 "metadata": {"chunk_id": c, "document_id": five_chunks["doc"]}}
                for i, c in enumerate(five_chunks["ids"])]
    synth = run_answers.synth_chunks(reranked)
    assert [c["n"] for c in synth] == [1, 2, 3]
    example = {"id": "q001", "category": "figure_text", "answerable": True, "question": "Question?",
               "final_output": "Answer [1].", "rag_used": True, "error": None, "synth_chunks": synth}
    path = tmp_path / "answers-20261224T000000Z-abc1234.json"
    path.write_text(json.dumps({"kind": "answers", "schema_version": 3, "config": {"judge_model": None},
                                "examples": [example]}), encoding="utf-8")
    (line,) = [json.loads(x) for x in (await judge_external.export(path, session_factory=session_factory))
               .read_text(encoding="utf-8").splitlines()]
    assert line["chunks"] == "\n\n".join(f"[{n}] [Source: {NAME}] Chunk text {n - 1}." for n in (1, 2, 3))


def test_t27_rubric_sha256_values_are_unchanged():
    rubric = judge_external.load_rubric()
    assert {n: e["sha256"] for n, e in rubric["rubrics"].items()} == RUBRIC_SHA256
