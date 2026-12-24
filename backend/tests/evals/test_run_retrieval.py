"""Tests for evals.run_retrieval (spec tests 9, 11).

DB-backed against ``fincopilot_test`` through the root conftest (plan A2). Query
embeddings are mocked as in ``test_retrieval_service.py``: every chunk gets a one-hot
embedding, and each golden question's query embedding points at its evidence chunks.
"""
import argparse
import hashlib
import json
import math
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.services.retrieval import retrieval_service
from evals import run_retrieval
from tests._db import TEST_DATABASE_URL

TEST_URL = TEST_DATABASE_URL

N_DOCS = 3
CHUNKS_PER_DOC = 10
DIMS = 1536

# Evidence quotes planted in specific chunks: (doc index, chunk index) -> quote.
QUOTES = {
    (0, 3): "Total net sales were 391,035 million dollars for the fiscal year ended September",
    (1, 7): "Microsoft cloud revenue increased to 135 billion driven by Azure growth this year",
    (2, 5): "Risk factors include supply chain disruption affecting chip manufacturing capacity",
}
FILENAMES = ["AAPL_10-K_2024-09-28.htm", "MSFT_10-K_2024-06-30.htm", "NVDA_10-K_2025-01-26.htm"]


def _one_hot(index: int) -> list[float]:
    vec = [0.0] * DIMS
    vec[index] = 1.0
    return vec


def _towards(*indices: int) -> list[float]:
    vec = [0.0] * DIMS
    for i in indices:
        vec[i] = 1.0 / math.sqrt(len(indices))
    return vec


def _slot(doc: int, chunk: int) -> int:
    return doc * CHUNKS_PER_DOC + chunk


GOLDEN = [
    {
        "id": "q001", "question": "What were Apple total net sales?", "category": "figure_text",
        "answerable": True,
        "evidence": [{"document": FILENAMES[0], "answer_quote": QUOTES[(0, 3)], "answer_pages": None}],
        "reference_answer": "391,035 million", "key_figures": [],
    },
    {
        "id": "q002", "question": "Compare Apple net sales with Microsoft cloud revenue.",
        "category": "cross_company", "answerable": True,
        "evidence": [
            {"document": FILENAMES[0], "answer_quote": QUOTES[(0, 3)], "answer_pages": None},
            {"document": FILENAMES[1], "answer_quote": QUOTES[(1, 7)], "answer_pages": None},
        ],
        "reference_answer": "...", "key_figures": [],
    },
    {
        "id": "q003", "question": "What supply chain risks does Nvidia describe?", "category": "narrative",
        "answerable": True,
        "evidence": [{"document": FILENAMES[2], "answer_quote": QUOTES[(2, 5)], "answer_pages": None}],
        "reference_answer": "...", "key_figures": [],
    },
    {
        "id": "q004", "question": "What is Apple's dividend policy for 2031?", "category": "unanswerable",
        "answerable": False, "evidence": [], "reference_answer": "Not in the filings.", "key_figures": [],
    },
]

# Query text -> mocked query embedding.
QUERY_VECTORS = {
    GOLDEN[0]["question"]: _one_hot(_slot(0, 3)),
    GOLDEN[1]["question"]: _towards(_slot(0, 3), _slot(1, 7)),
    GOLDEN[2]["question"]: _one_hot(_slot(2, 5)),
}


@pytest.fixture
async def session_factory():
    engine = create_async_engine(TEST_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def corpus(session_factory, tmp_path):
    """3 ready documents x 10 chunks in one conversation, plus manifest and golden files."""
    async with session_factory() as db:
        user = User(clerk_user_id=f"test_{uuid.uuid4()}")
        db.add(user)
        await db.commit()
        conv = Conversation(user_id=user.id, title="run_retrieval test")
        db.add(conv)
        await db.commit()
        documents = {}
        for d, name in enumerate(FILENAMES):
            doc = Document(
                user_id=user.id, conversation_id=conv.id, filename=name,
                doc_type=DocumentType.filing_10k, status=DocumentStatus.ready, chunk_count=CHUNKS_PER_DOC,
            )
            db.add(doc)
            await db.commit()
            documents[name] = doc.id
            for c in range(CHUNKS_PER_DOC):
                content = QUOTES.get((d, c), f"Filler paragraph {d} {c} about unrelated accounting policy text.")
                db.add(DocumentChunk(
                    document_id=doc.id, user_id=user.id, conversation_id=conv.id,
                    chunk_index=c, content=content, embedding=_one_hot(_slot(d, c)),
                    ticker=name.split("_")[0], form_type=DocumentType.filing_10k,  # as ingestion writes them
                ))
            await db.commit()
        user_id, conv_id = user.id, conv.id

    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:test",
        "user_id": str(user_id), "conversation_id": str(conv_id), "seeded_at": "2026-12-09T00:00:00Z",
        "documents": {name: str(i) for name, i in documents.items()},
        "chunk_counts": {name: CHUNKS_PER_DOC for name in documents},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    golden_path = tmp_path / "golden.jsonl"
    golden_path.write_text("".join(json.dumps(q) + "\n" for q in GOLDEN), encoding="utf-8")
    yield {"manifest": manifest, "manifest_path": manifest_path, "golden_path": golden_path,
           "documents": documents, "user_id": user_id, "conversation_id": conv_id}

    async with session_factory() as db:
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


def _mock_openai():
    async def create(model, input):  # noqa: A002 - mirrors the OpenAI signature
        response = MagicMock()
        response.data = [MagicMock(embedding=QUERY_VECTORS.get(input[0], _one_hot(DIMS - 1)))]
        return response

    client = MagicMock()
    client.embeddings.create = AsyncMock(side_effect=create)
    return client


@pytest.fixture
def openai_mock():
    with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai()) as m:
        yield m


@pytest.fixture
def spy(monkeypatch):
    """Records every retrieve call's (query, kwargs) and forwards to the real method."""
    calls: list[tuple[str, dict]] = []
    original = retrieval_service.retrieve

    async def wrapper(db, user_id, conversation_id, query, *args, **kwargs):
        calls.append((query, {**kwargs, "_positional": args}))
        return await original(db, user_id, conversation_id, query, *args, **kwargs)

    monkeypatch.setattr(retrieval_service, "retrieve", wrapper)
    monkeypatch.setattr(run_retrieval, "_sleep", AsyncMock())
    return calls


def _args(corpus, tmp_path, **overrides):
    ns = run_retrieval.parse_args([
        "--golden", str(corpus["golden_path"]), "--manifest", str(corpus["manifest_path"]),
        "--out", str(tmp_path / "results"),
    ])
    for key, value in overrides.items():
        setattr(ns, key, value)
    return ns


def _only_json(tmp_path) -> dict:
    files = sorted((tmp_path / "results").glob("retrieval-*.json"))
    assert len(files) == 1, files
    return json.loads(files[0].read_text(encoding="utf-8"))


# ── test 9 (k=5 parts) ─────────────────────────────────────────────────────

async def test_golden_run_k5_json_shape(session_factory, corpus, openai_mock, spy, tmp_path, capsys):
    code = await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    assert code == 0
    out = _only_json(tmp_path)

    assert out["kind"] == "retrieval" and out["schema_version"] == 6 and out["mode"] == "golden"
    uuid.UUID(out["run_id"])
    assert out["config"]["runner"] == "retrieval" and out["config"]["smoke"] is False
    summary = out["summary"]
    assert summary["n_answerable"] == 3 and summary["n_errors"] == 0 and summary["complete"] is True
    assert set(summary["headline_k5"]) == {"hit", "mrr", "ndcg", "evidence_coverage", "any_hit", "doc_matched_hit"}
    assert summary["headline_k5"]["hit"] == 1.0
    assert summary["headline_k5"]["doc_matched_hit"] == 1.0
    assert out["skipped_unanswerable"] == {"count": 1, "ids": ["q004"]}
    assert set(out["by_category"]) == {"figure_text", "cross_company", "narrative"}
    assert out["by_category"]["cross_company"]["n"] == 1
    assert out["by_category"]["cross_company"]["headline_k5"]["hit"] == 1.0

    by_id = {q["id"]: q for q in out["questions"]}
    assert set(by_id) == {"q001", "q002", "q003"}  # unanswerable never scored
    q1 = by_id["q001"]
    assert q1["error"] is None
    assert q1["k5"]["first_ranks"] == [1] and q1["k5"]["hit"] == 1 and q1["k5"]["mrr"] == 1.0
    assert q1["k5"]["ndcg"] == 1.0 and q1["k5"]["any_hit"] == 1
    assert len(q1["k5"]["returned"]) == 5
    top = q1["k5"]["returned"][0]
    assert set(top) == {"chunk_id", "document_id", "score", "relevant_to"}
    assert top["relevant_to"] == [0]
    assert top["document_id"] == str(corpus["documents"][FILENAMES[0]])
    assert sorted(by_id["q002"]["k5"]["first_ranks"]) == [1, 2]

    # No chunk content is ever written to results (spec req 48).
    text = json.dumps(out)
    assert not any(quote in text for quote in QUOTES.values())
    assert "Filler paragraph" not in text
    assert "hit@5" in capsys.readouterr().out


async def test_unanswerable_never_sent_to_retrieve(session_factory, corpus, openai_mock, spy, tmp_path):
    await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    queries = [q for q, _ in spy]
    assert GOLDEN[3]["question"] not in queries
    k5 = [(q, kw) for q, kw in spy if kw.get("top_k") == 5]
    assert sorted(q for q, _ in k5) == sorted(g["question"] for g in GOLDEN[:3])
    for _, kw in k5:
        assert "doc_ids" not in kw and "return_trace" not in kw and kw["_positional"] == ()


async def test_manifest_mismatch_exits_2_before_any_openai_call(
    session_factory, corpus, openai_mock, spy, tmp_path
):
    manifest = dict(corpus["manifest"])
    manifest["chunk_counts"] = {name: CHUNKS_PER_DOC + 1 for name in manifest["chunk_counts"]}
    corpus["manifest_path"].write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    assert exc.value.code == 2
    assert spy == []
    openai_mock.assert_not_called()


# ── test 9 (k=50 diagnostic pass) ──────────────────────────────────────────

async def test_one_k5_one_k10_and_one_k50_trace_call_per_answerable_question(
    session_factory, corpus, openai_mock, spy, tmp_path
):
    # Spec req 72: k5 without return_trace (unchanged), k10 and k50 with it.
    await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    assert len(spy) == 3 * 3
    for question in (g["question"] for g in GOLDEN[:3]):
        calls = [kw for q, kw in spy if q == question]
        k5 = [kw for kw in calls if kw.get("top_k") == 5]
        k10 = [kw for kw in calls if kw.get("top_k") == 10]
        k50 = [kw for kw in calls if kw.get("top_k") == 50]
        assert len(k5) == 1 and len(k10) == 1 and len(k50) == 1 and len(calls) == 3
        assert "return_trace" not in k5[0]
        assert k10[0]["return_trace"] is True and "doc_ids" not in k10[0]
        assert k50[0]["return_trace"] is True and "doc_ids" not in k50[0]


async def test_k10_json_shape(session_factory, corpus, openai_mock, spy, tmp_path, capsys):
    await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    out = _only_json(tmp_path)
    head10 = out["summary"]["headline_k10"]
    assert set(head10) == {"hit", "mrr", "ndcg", "evidence_coverage"}
    assert head10["hit"] == 1.0 and head10["ndcg"] == 1.0
    for section in out["by_category"].values():
        assert set(section["headline_k10"]) == set(head10)

    q1 = {q["id"]: q for q in out["questions"]}["q001"]["k10"]
    assert set(q1) == {"first_ranks", "hit", "mrr", "ndcg", "evidence_coverage", "returned", "timings_ms"}
    assert q1["first_ranks"] == [1] and q1["hit"] == 1 and q1["mrr"] == 1.0
    assert len(q1["returned"]) == 10
    assert set(q1["returned"][0]) == {"chunk_id", "document_id", "score", "relevant_to"}
    # Spec req 95: retrieval latency is total - embed from this call's trace.
    assert {"embed", "total"} <= set(q1["timings_ms"])
    assert q1["timings_ms"]["total"] >= q1["timings_ms"]["embed"] >= 0
    printed = capsys.readouterr().out
    assert "ndcg@10" in printed
    assert printed.index("ndcg@10") > printed.index("doc_matched_hit@5")  # after the @5 lines (req 74)


async def test_k50_json_shape(session_factory, corpus, openai_mock, spy, tmp_path, capsys):
    await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    out = _only_json(tmp_path)
    diag = out["summary"]["diagnostic_k50"]
    assert set(diag) == {
        "pool_recall", "vector_stage_coverage", "fts_stage_coverage", "merged_stage_coverage",
        "ann_truncated_count",
    }
    assert diag["pool_recall"] == 1.0 and diag["vector_stage_coverage"] == 1.0
    assert diag["merged_stage_coverage"] == 1.0
    assert 0.0 <= diag["fts_stage_coverage"] <= 1.0
    # 30 chunks < dense_k 150, so a short dense leg is not ANN truncation.
    assert diag["ann_truncated_count"] == 0
    assert set(out["by_category"]["narrative"]["diagnostic_k50"]) == set(diag)

    q1 = {q["id"]: q for q in out["questions"]}["q001"]["k50"]
    assert set(q1) == {"first_ranks", "pool_recall", "stage_coverage", "ann_truncated", "counts"}
    assert q1["first_ranks"] == [1]
    assert set(q1["stage_coverage"]) == {"vector", "fts", "merged"}
    assert q1["counts"]["vector"] == 30 and q1["counts"]["final"] == 10  # capped at RERANK_MAX (req 30)
    assert q1["counts"]["merged"] >= 30 and set(q1["counts"]) == {"vector", "fts", "merged", "final"}
    assert "(diagnostic)" in capsys.readouterr().out


def _trace(vector, fts, merged, dense_k):
    def cands(ids):
        return [MagicMock(chunk_id=i) for i in ids]

    return MagicMock(vector=cands(vector), fts=cands(fts), merged=cands(merged), dense_k=dense_k)


def test_score_k50_stage_coverage_and_ann_truncation():
    a, b, c, d = (uuid.uuid4() for _ in range(4))
    sets = [{a}, {b}]
    results = [MagicMock(chunk_id=i) for i in (c, a)]
    trace = _trace(vector=[c, a], fts=[b], merged=[c, a], dense_k=150)
    scored = run_retrieval.score_k50(results, trace, sets, conversation_chunks=200)
    assert scored["first_ranks"] == [2, None]
    assert scored["pool_recall"] == 0.5
    assert scored["stage_coverage"] == {"vector": 0.5, "fts": 0.5, "merged": 0.5}
    assert scored["ann_truncated"] is True  # 2 vector rows < 150 with 200 chunks available
    assert scored["counts"] == {"vector": 2, "fts": 1, "merged": 2, "final": 2}
    assert run_retrieval.score_k50(results, trace, sets, conversation_chunks=149)["ann_truncated"] is False
    full = _trace(vector=[d] * 150, fts=[], merged=[d] * 150, dense_k=150)
    assert run_retrieval.score_k50(results, full, sets, conversation_chunks=500)["ann_truncated"] is False


def test_score_k50_pool_comes_from_first_50_of_merged():
    # Req 79: pool_recall and merged coverage read trace.merged[:50], not the final list.
    a, b = uuid.uuid4(), uuid.uuid4()
    filler = [uuid.uuid4() for _ in range(50)]
    sets = [{a}, {b}]
    results = [MagicMock(chunk_id=i) for i in filler]  # final list holds neither
    trace = _trace(vector=filler, fts=[], merged=[a, *filler[:49], b], dense_k=150)
    scored = run_retrieval.score_k50(results, trace, sets, conversation_chunks=60)
    assert scored["first_ranks"] == [None, None]
    assert scored["pool_recall"] == 0.5  # a is at pool rank 1; b is at 51, outside the first 50
    assert scored["stage_coverage"]["merged"] == 0.5
    assert scored["counts"]["merged"] == 50 and scored["ann_truncated"] is False


# ── test 10a and req 49 (Markdown, --smoke) ───────────────────────────────

def test_smoke_defaults_and_explicit_paths():
    smoke = run_retrieval.parse_args(["--smoke"])
    assert smoke.golden == Path("evals/golden/smoke.jsonl")
    assert smoke.manifest == Path("evals/golden/manifest.smoke.json")
    full = run_retrieval.parse_args([])
    assert full.golden == Path("evals/golden/v1.jsonl") and full.manifest == Path("evals/golden/manifest.json")
    assert full.smoke is False
    explicit = run_retrieval.parse_args(["--smoke", "--golden", "g.jsonl", "--manifest", "m.json"])
    assert explicit.golden == Path("g.jsonl") and explicit.manifest == Path("m.json")


async def test_smoke_run_writes_smoke_files(session_factory, corpus, openai_mock, spy, tmp_path):
    code = await run_retrieval.run(_args(corpus, tmp_path, smoke=True), session_factory=session_factory)
    assert code == 0
    results = tmp_path / "results"
    json_files = list(results.glob("retrieval-smoke-*.json"))
    md_files = list(results.glob("retrieval-smoke-*.md"))
    assert len(json_files) == 1 and len(md_files) == 1
    assert json_files[0].stem == md_files[0].stem
    out = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert out["config"]["smoke"] is True


async def test_markdown_sections_in_order(session_factory, corpus, openai_mock, monkeypatch, tmp_path):
    # Make q003 miss: its query embedding points at a filler chunk, and FTS cannot find it.
    monkeypatch.setitem(QUERY_VECTORS, GOLDEN[2]["question"], _one_hot(_slot(1, 1)))
    original = retrieval_service.retrieve

    async def no_hit_for_q003(db, user_id, conversation_id, query, *args, **kwargs):
        out = await original(db, user_id, conversation_id, query, *args, **kwargs)
        if query != GOLDEN[2]["question"]:
            return out
        results, trace = out if isinstance(out, tuple) else (out, None)
        target = corpus["documents"][FILENAMES[2]]
        kept = [r for r in results if r.document_id != target]
        return (kept, trace) if trace is not None else kept

    monkeypatch.setattr(retrieval_service, "retrieve", no_hit_for_q003)
    await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    md = next((tmp_path / "results").glob("retrieval-*.md")).read_text(encoding="utf-8")
    headings = [line for line in md.splitlines() if line.startswith("## ")]
    assert headings == [
        "## Config", "## Headline (top_k=5)", "## Headline (top_k=10)", "## By category (top_k=5)",
        "## Diagnostics (top_k=50, diagnostic)", "## Questions with hit@5 = 0",
    ]
    assert "any_hit@5 (diagnostic)" in md and "doc_matched_hit@5 (diagnostic)" in md
    assert "| explain.uses_hnsw |" in md
    miss_section = md.split("## Questions with hit@5 = 0", 1)[1]
    assert "| q003 | narrative | What supply chain risks does Nvidia describe? |" in miss_section
    assert "q001" not in miss_section
    assert not any(quote in md for quote in QUOTES.values())


# ── --offline (spec reqs 91c, 91d) ─────────────────────────────────────────

async def test_offline_run_uses_fake_embed_and_creates_no_openai_client(
    session_factory, corpus, spy, tmp_path, capsys
):
    from app.services import retrieval

    original = retrieval._embed_query
    with patch("app.services.retrieval.openai.AsyncOpenAI",
               side_effect=AssertionError("no openai client in offline mode")) as ctor:
        code = await run_retrieval.run(_args(corpus, tmp_path, offline=True), session_factory=session_factory)
    assert code == 0
    ctor.assert_not_called()
    assert retrieval._embed_query is original  # restored after the run
    out = _only_json(tmp_path)
    assert out["config"]["offline"] is True
    assert len(spy) == 3 * 3
    assert run_retrieval.OFFLINE_NOTICE in capsys.readouterr().out
    assert run_retrieval.OFFLINE_NOTICE == "offline: fake embeddings and reranker; metrics are not meaningful"


async def test_online_run_records_offline_false(session_factory, corpus, openai_mock, spy, tmp_path, capsys):
    await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    assert _only_json(tmp_path)["config"]["offline"] is False
    assert "offline:" not in capsys.readouterr().out


def test_offline_flag_parses():
    assert run_retrieval.parse_args(["--offline"]).offline is True
    assert run_retrieval.parse_args([]).offline is False


def test_missing_golden_exits_2(tmp_path):
    with pytest.raises(SystemExit) as exc:
        run_retrieval.load_golden(tmp_path / "nope.jsonl")
    assert exc.value.code == 2


def test_relevant_sets_collapse_duplicates():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    quote = QUOTES[(0, 3)]
    from evals.metrics import normalise

    chunks = [(a, uuid.uuid4(), normalise(quote)), (b, uuid.uuid4(), normalise("x " + quote)), (c, uuid.uuid4(), "zzz")]
    assert run_retrieval.relevant_sets([{"answer_quote": quote}], chunks) == [{a, b}]


# ── test 11 ────────────────────────────────────────────────────────────────

async def test_retrieve_error_is_retried_recorded_and_exits_1(
    session_factory, corpus, openai_mock, tmp_path, monkeypatch
):
    original = retrieval_service.retrieve
    attempts: list[str] = []

    async def flaky(db, user_id, conversation_id, query, *args, **kwargs):
        if query == GOLDEN[0]["question"]:
            attempts.append(query)
            raise RuntimeError("openai exploded")
        return await original(db, user_id, conversation_id, query, *args, **kwargs)

    sleep = AsyncMock()
    monkeypatch.setattr(retrieval_service, "retrieve", flaky)
    monkeypatch.setattr(run_retrieval, "_sleep", sleep)

    code = await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    assert code == 1
    assert len(attempts) == 1 + run_retrieval.RETRIES  # first try plus 3 retries
    assert [c.args for c in sleep.await_args_list] == [(2.0,)] * run_retrieval.RETRIES

    out = _only_json(tmp_path)
    assert out["summary"]["complete"] is False and out["summary"]["n_errors"] == 1
    by_id = {q["id"]: q for q in out["questions"]}
    assert by_id["q001"]["error"] == "RuntimeError: openai exploded"
    assert by_id["q001"]["k5"] is None
    assert by_id["q001"]["k50"] is None
    # The other questions still ran, and the errored one is excluded from the means.
    assert by_id["q002"]["error"] is None and by_id["q003"]["error"] is None
    assert out["by_category"]["figure_text"]["n"] == 0
    assert out["by_category"]["figure_text"]["n_errors"] == 1
    assert out["summary"]["headline_k5"]["hit"] == 1.0


async def test_retrieve_recovers_after_one_failure(session_factory, corpus, openai_mock, tmp_path, monkeypatch):
    original = retrieval_service.retrieve
    failed: list[str] = []

    async def once(db, user_id, conversation_id, query, *args, **kwargs):
        if query not in failed:
            failed.append(query)
            raise RuntimeError("transient")
        return await original(db, user_id, conversation_id, query, *args, **kwargs)

    monkeypatch.setattr(retrieval_service, "retrieve", once)
    monkeypatch.setattr(run_retrieval, "_sleep", AsyncMock())
    code = await run_retrieval.run(_args(corpus, tmp_path), session_factory=session_factory)
    assert code == 0
    assert _only_json(tmp_path)["summary"]["complete"] is True


# ── test 10: --replay ──────────────────────────────────────────────────────

APPLE_Q = "apple net sales fiscal year"
MSFT_Q = "microsoft cloud revenue azure"
NOTHING_Q = "zzz nothing matches this"


def _rq(query, doc_ids=None, **filters):
    return {"query": query, "doc_ids": doc_ids,
            "filters": {"ticker": None, "doc_type": None, "fiscal_year": None, **filters}}


def _replay_file(tmp_path, examples):
    path = tmp_path / "answers-20261209T000000Z-abcdef0.json"
    path.write_text(json.dumps({"kind": "answers", "examples": examples}), encoding="utf-8")
    return path


QUOTE_SLOTS = [_slot(d, c) for d, c in QUOTES]


def _only(target: int) -> list[float]:
    """Cosine 1 with ``target`` and negative with every other quote chunk.

    With a plain one-hot vector, 29 chunks tie at cosine 0, and which of them fill the
    rest of the top 5 depends on physical row order in the shared test database. A
    negative weight on the other quote chunks ranks them last, whatever that order is.
    """
    vec = [0.0] * DIMS
    vec[target] = 1.0
    for slot in QUOTE_SLOTS:
        if slot != target:
            vec[slot] = -0.1
    return vec


@pytest.fixture
def replay_vectors(monkeypatch):
    monkeypatch.setitem(QUERY_VECTORS, APPLE_Q, _only(_slot(0, 3)))
    monkeypatch.setitem(QUERY_VECTORS, MSFT_Q, _only(_slot(1, 7)))
    monkeypatch.setitem(QUERY_VECTORS, NOTHING_Q, _only(_slot(2, 9)))


async def test_replay_drops_unknown_doc_ids_and_scores_per_query_and_question(
    session_factory, corpus, openai_mock, spy, replay_vectors, tmp_path
):
    aapl = str(corpus["documents"][FILENAMES[0]])
    unknown = str(uuid.uuid4())
    replay = _replay_file(tmp_path, [
        {"id": "q001", "retrieval_queries": [_rq(APPLE_Q, [aapl, unknown], ticker="AAPL")]},
        # two-item question: each query finds a different item -> question-level hit
        {"id": "q002", "retrieval_queries": [_rq(APPLE_Q), _rq(MSFT_Q, [unknown])]},
        # one query finds nothing relevant
        {"id": "q003", "retrieval_queries": [_rq(NOTHING_Q)]},
        {"id": "q004", "retrieval_queries": []},  # unanswerable: skipped
    ])
    code = await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory)
    assert code == 0

    # One top_k=5 call per captured query; doc_ids keep only manifest documents.
    assert [(q, kw["top_k"], kw.get("doc_ids")) for q, kw in spy] == [
        (APPLE_Q, 5, [uuid.UUID(aapl)]), (APPLE_Q, 5, None), (MSFT_Q, 5, None), (NOTHING_Q, 5, None),
    ]
    assert all("return_trace" not in kw for _, kw in spy)

    out = _only_json(tmp_path)
    assert out["mode"] == "replay" and out["replay_source"] == replay.name
    assert out["skipped_unanswerable"] == {"count": 1, "ids": ["q004"]}
    by_id = {q["id"]: q for q in out["questions"]}
    q1, q2, q3 = by_id["q001"], by_id["q002"], by_id["q003"]
    assert q1["dropped_doc_ids"] == [unknown] and q1["queries"][0]["dropped_doc_ids"] == [unknown]
    assert q1["queries"][0]["doc_ids"] == [aapl] and q1["hit"] == 1
    assert q2["queries"][1]["dropped_doc_ids"] == [unknown] and q2["queries"][1]["doc_ids"] is None
    # per pair: each query covers one of the two items
    assert [p["k5"]["hit"] for p in q2["queries"]] == [0, 0]
    assert [p["k5"]["any_hit"] for p in q2["queries"]] == [1, 1]
    assert (q2["hit"], q2["any_hit"]) == (1, 1)
    assert (q3["hit"], q3["any_hit"]) == (0, 0)
    s = out["summary"]
    assert s["n_answerable"] == 3 and s["n_queries"] == 4 and s["complete"] is True
    assert s["headline_k5"] == {"hit": pytest.approx(2 / 3), "any_hit": pytest.approx(2 / 3)}
    assert s["pairs_k5"]["any_hit"] == 0.75 and s["dropped_doc_ids_count"] == 2
    md = next((tmp_path / "results").glob("retrieval-*.md")).read_text(encoding="utf-8")
    assert "## Question level" in md and "| q003 | narrative | 1 |" in md


async def test_replay_one_item_found_gives_hit_0_any_hit_1(
    session_factory, corpus, openai_mock, spy, replay_vectors, tmp_path
):
    replay = _replay_file(tmp_path, [{"id": "q002", "retrieval_queries": [_rq(APPLE_Q), _rq(NOTHING_Q)]}])
    assert await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory) == 0
    (q2,) = _only_json(tmp_path)["questions"]
    assert (q2["hit"], q2["any_hit"]) == (0, 1)


async def test_replay_question_with_no_queries_is_excluded_and_counted(
    session_factory, corpus, openai_mock, spy, replay_vectors, tmp_path, capsys
):
    """Plan A19: no captured queries -> out of the hit/any_hit denominators, counted as no_queries."""
    replay = _replay_file(tmp_path, [
        {"id": "q001", "retrieval_queries": [_rq(APPLE_Q)]},  # hit
        {"id": "q002", "retrieval_queries": [_rq(NOTHING_Q)]},  # miss
        {"id": "q003", "retrieval_queries": []},  # the agent never retrieved
    ])
    assert await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory) == 0
    assert [q for q, _ in spy] == [APPLE_Q, NOTHING_Q]

    out = _only_json(tmp_path)
    by_id = {q["id"]: q for q in out["questions"]}
    q3 = by_id["q003"]
    assert q3["no_queries"] is True and (q3["hit"], q3["any_hit"]) == (None, None) and q3["n_queries"] == 0
    assert q3["error"] is None and by_id["q001"]["no_queries"] is False
    s = out["summary"]
    assert (s["n_answerable"], s["n_scored"], s["no_queries"], s["no_queries_ids"]) == (3, 2, 1, ["q003"])
    assert s["complete"] is True and s["n_errors"] == 0
    # 1 of 2 scored questions, not 1 of 3.
    assert s["headline_k5"] == {"hit": 0.5, "any_hit": 0.5}
    narrative = out["by_category"]["narrative"]
    assert narrative == {"n": 0, "n_errors": 0, "no_queries": 1, "headline_k5": {"hit": None, "any_hit": None}}
    assert out["by_category"]["figure_text"]["no_queries"] == 0

    md = next((tmp_path / "results").glob("retrieval-*.md")).read_text(encoding="utf-8")
    assert "- no captured queries: 1 (excluded from hit/any_hit): q003" in md
    misses = md.split("## Questions with hit@5 = 0", 1)[1]
    assert "q002" in misses and "q003" not in misses
    assert "no captured queries: 1 (excluded from hit/any_hit)" in capsys.readouterr().out


async def test_replay_all_questions_without_queries_gives_null_rates(
    session_factory, corpus, openai_mock, spy, tmp_path
):
    replay = _replay_file(tmp_path, [{"id": "q001", "retrieval_queries": []}])
    assert await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory) == 0
    s = _only_json(tmp_path)["summary"]
    assert spy == [] and (s["n_scored"], s["no_queries"]) == (0, 1)
    assert s["headline_k5"] == {"hit": None, "any_hit": None} and s["pairs_k5"] is None


async def test_replay_without_retrieval_queries_exits_2(session_factory, corpus, openai_mock, spy, tmp_path):
    replay = _replay_file(tmp_path, [{"id": "q001", "final_output": "x"}])
    with pytest.raises(SystemExit) as exc:
        await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory)
    assert exc.value.code == 2 and spy == []


async def test_replay_unknown_question_or_unreadable_file_exits_2(session_factory, corpus, tmp_path):
    for replay in (_replay_file(tmp_path, [{"id": "q999", "retrieval_queries": []}]), tmp_path / "missing.json"):
        with pytest.raises(SystemExit) as exc:
            await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory)
        assert exc.value.code == 2


# ── --embed-cache (plan S1-7, tests X12) ───────────────────────────────────

@pytest.fixture
def embed_spy(monkeypatch):
    """Counts calls that reach the real retrieval._embed_query (OpenAI itself is mocked)."""
    from app.services import retrieval

    calls: list[str] = []
    original = retrieval._embed_query

    async def counting(query):
        calls.append(query)
        return await original(query)

    monkeypatch.setattr(retrieval, "_embed_query", counting)
    return calls


def _cache_args(corpus, tmp_path, cache, **overrides):
    return _args(corpus, tmp_path, embed_cache=cache, **overrides)


def _write_cache(path, **header_overrides):
    header = {"version": 1, "embedding_model_id": settings.EMBEDDING_MODEL_ID,
              "base_url_host": "api.openai.com", "dims": DIMS, **header_overrides}
    dims = header["dims"]
    path.write_text(json.dumps({"header": header, "entries": {"0" * 64: [0.0] * dims}}), encoding="utf-8")


async def test_embed_cache_cold_then_full_hit(session_factory, corpus, openai_mock, spy, embed_spy, tmp_path):
    cache = tmp_path / "embed-cache.json"
    assert await run_retrieval.run(_cache_args(corpus, tmp_path, cache), session_factory=session_factory) == 0
    questions = sorted(g["question"] for g in GOLDEN[:3])
    assert sorted(embed_spy) == questions  # one call per unique question
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert set(data["entries"]) == {hashlib.sha256(q.encode()).hexdigest() for q in questions}
    cold = _only_json(tmp_path)["config"]["embed_cache"]
    assert cold == {"path": cache.as_posix(), "hits": 6, "misses": 3, "source_host": "api.openai.com"}

    for f in (tmp_path / "results").glob("retrieval-*"):
        f.unlink()
    embed_spy.clear()
    spy.clear()
    assert await run_retrieval.run(_cache_args(corpus, tmp_path, cache), session_factory=session_factory) == 0
    assert embed_spy == []  # a full-hit run makes no embedding call
    warm = _only_json(tmp_path)["config"]["embed_cache"]
    assert warm["misses"] == 0 and warm["hits"] == len(spy) == 9


@pytest.mark.parametrize("header, raw", [
    ({"embedding_model_id": "other-model"}, None),
    ({"base_url_host": "models.example.ai"}, None),
    ({"dims": 3}, None),
    (None, "{not json"),
    (None, json.dumps({"header": {"version": 1}, "entries": {}})),
])
async def test_embed_cache_mismatch_or_corrupt_exits_2_before_any_call(
    session_factory, corpus, openai_mock, spy, embed_spy, tmp_path, header, raw
):
    cache = tmp_path / "embed-cache.json"
    if raw is None:
        _write_cache(cache, **header)
    else:
        cache.write_text(raw, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        await run_retrieval.run(_cache_args(corpus, tmp_path, cache), session_factory=session_factory)
    assert exc.value.code == 2
    assert embed_spy == [] and spy == []
    openai_mock.assert_not_called()


async def test_embed_cache_with_offline_exits_2(session_factory, corpus, spy, tmp_path):
    with pytest.raises(SystemExit) as exc:
        await run_retrieval.run(_cache_args(corpus, tmp_path, tmp_path / "c.json", offline=True),
                                session_factory=session_factory)
    assert exc.value.code == 2 and spy == []


async def test_embed_cache_in_replay_mode(
    session_factory, corpus, openai_mock, spy, embed_spy, replay_vectors, tmp_path
):
    cache = tmp_path / "embed-cache.json"
    replay = _replay_file(tmp_path, [
        {"id": "q001", "retrieval_queries": [_rq(APPLE_Q)]},
        {"id": "q002", "retrieval_queries": [_rq(APPLE_Q), _rq(MSFT_Q)]},
    ])
    assert await run_retrieval.run(_cache_args(corpus, tmp_path, cache, replay=replay),
                                   session_factory=session_factory) == 0
    assert sorted(embed_spy) == sorted([APPLE_Q, MSFT_Q])
    assert _only_json(tmp_path)["config"]["embed_cache"]["hits"] == 1
    for f in (tmp_path / "results").glob("retrieval-*"):
        f.unlink()
    embed_spy.clear()
    assert await run_retrieval.run(_cache_args(corpus, tmp_path, cache, replay=replay),
                                   session_factory=session_factory) == 0
    assert embed_spy == []


async def test_embed_cache_file_holds_no_question_text_or_key(
    session_factory, corpus, openai_mock, spy, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", "embedding-key-sentinel-123")
    cache = tmp_path / "embed-cache.json"
    await run_retrieval.run(_cache_args(corpus, tmp_path, cache), session_factory=session_factory)
    text = cache.read_text(encoding="utf-8")
    assert not any(g["question"] in text for g in GOLDEN)
    assert "embedding-key-sentinel-123" not in text and settings.OPENAI_API_KEY not in text


def test_embed_cache_flag_parses():
    assert run_retrieval.parse_args(["--embed-cache", "evals/results/embed-cache.json"]).embed_cache == Path(
        "evals/results/embed-cache.json")
    assert run_retrieval.parse_args([]).embed_cache is None


async def test_replay_reads_trace_entries_and_ignores_their_extra_keys(
    session_factory, corpus, openai_mock, spy, replay_vectors, tmp_path
):
    # Agent v2 R47: entries from a retrieval_trace carry variant_kind and target as well.
    replay = _replay_file(tmp_path, [{"id": "q002", "retrieval_queries": [
        {**_rq(APPLE_Q, ticker="AAPL"), "variant_kind": "keyword", "target": 0},
        {**_rq(MSFT_Q), "variant_kind": "entity", "target": 1},
    ]}])
    loaded = run_retrieval.load_replay(replay, GOLDEN)
    assert [q["query"] for q in loaded["q002"]] == [APPLE_Q, MSFT_Q]
    assert await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory) == 0
    assert [(q, kw.get("ticker")) for q, kw in spy] == [(APPLE_Q, "AAPL"), (MSFT_Q, None)]
    pairs = {q["id"]: q for q in _only_json(tmp_path)["questions"]}["q002"]["queries"]
    assert [p["k5"]["any_hit"] for p in pairs] == [1, 1]

async def test_replay_passes_captured_ticker_and_doc_type_not_fiscal_year(
    session_factory, corpus, openai_mock, spy, replay_vectors, tmp_path
):
    # Spec req 84: filters normalised as the tool does (reqs 56-57); fiscal_year ignored.
    replay = _replay_file(tmp_path, [
        {"id": "q001", "retrieval_queries": [
            _rq(APPLE_Q, ticker=" aapl ", doc_type="annual", fiscal_year=2024),
            _rq(APPLE_Q, ticker="MSFT", doc_type="8-K"),
            _rq(APPLE_Q),
        ]},
    ])
    code = await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory)
    assert code == 0
    kwargs = [kw for _, kw in spy]
    assert kwargs[0]["ticker"] == "AAPL" and kwargs[0]["form_type"] == DocumentType.filing_10k
    assert kwargs[1]["ticker"] == "MSFT" and "form_type" not in kwargs[1]
    assert "ticker" not in kwargs[2] and "form_type" not in kwargs[2]
    assert not any("fiscal_year" in kw for kw in kwargs)
    pairs = {q["id"]: q for q in _only_json(tmp_path)["questions"]}["q001"]["queries"]
    assert [p["filters_applied"] for p in pairs] == [
        {"ticker": "AAPL", "form_type": "10-K"}, {"ticker": "MSFT", "form_type": None},
        {"ticker": None, "form_type": None},
    ]
    assert pairs[0]["k5"]["hit"] == 1 and pairs[1]["k5"]["hit"] == 0  # the MSFT filter excludes the AAPL quote


async def test_replay_passes_captured_fiscal_year_when_the_flag_is_on(
    session_factory, corpus, openai_mock, spy, replay_vectors, tmp_path, monkeypatch
):
    # Ingestion v2 req 46 (amends spec req 84): under lenient/strict the captured year is sent.
    monkeypatch.setattr(settings, "FISCAL_FILTER", "lenient")
    replay = _replay_file(tmp_path, [
        {"id": "q001", "retrieval_queries": [_rq(APPLE_Q, ticker="AAPL", fiscal_year=2024), _rq(APPLE_Q)]},
    ])
    assert await run_retrieval.run(_args(corpus, tmp_path, replay=replay), session_factory=session_factory) == 0
    kwargs = [kw for _, kw in spy]
    assert kwargs[0]["fiscal_year"] == 2024 and "fiscal_year" not in kwargs[1]
    pairs = {q["id"]: q for q in _only_json(tmp_path)["questions"]}["q001"]["queries"]
    assert [p["filters_applied"] for p in pairs] == [
        {"ticker": "AAPL", "form_type": None, "fiscal_year": 2024},
        {"ticker": None, "form_type": None, "fiscal_year": None},
    ]


def test_written_output_redacts_key_shaped_error_text(tmp_path, monkeypatch):
    # Spec req 82: a vendor key inside any stored error text never reaches the file.
    from app.config import settings

    monkeypatch.setattr(settings, "VOYAGE_API_KEY", "pa-SENTINEL-voyage-key-123")
    monkeypatch.setattr(settings, "COHERE_API_KEY", "co-SENTINEL-cohere-key-456")
    path = tmp_path / "out.json"
    run_retrieval.write_json(path, {"questions": [
        {"id": "q1", "error": "RerankHTTPError: 401 for key pa-SENTINEL-voyage-key-123"},
        {"id": "q2", "rerank": {"error": "co-SENTINEL-cohere-key-456 rejected"}},
    ]})
    text = path.read_text(encoding="utf-8")
    assert "SENTINEL" not in text and text.count("<redacted>") == 2


# ── S7-1: --include-unanswerable (spec reqs 85, 86, 88) ────────────────────

@pytest.fixture
def overlap_reranker(monkeypatch):
    """Voyage rerank-3 through the fake 'overlap' transport, so rerank scores exist."""
    from app.services import retrieval
    from app.services.rerankers.client import reset_breakers
    from evals.fakes import fake_rerank_transport

    for name, value in (("RERANK_PROVIDER", "voyage"), ("RERANK_MODEL", "rerank-3"),
                        ("VOYAGE_API_KEY", "dummy-voyage")):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(retrieval, "_rerank_transport", fake_rerank_transport("overlap"))
    reset_breakers()
    yield
    reset_breakers()


async def test_include_unanswerable_adds_the_diagnostic_and_k10_rerank_scores(
    session_factory, corpus, openai_mock, spy, tmp_path, overlap_reranker
):
    code = await run_retrieval.run(_args(corpus, tmp_path, include_unanswerable=True), session_factory=session_factory)
    assert code == 0
    out = _only_json(tmp_path)
    assert out["schema_version"] == 6 and out["include_unanswerable"] is True
    # One call per unanswerable question, top_k=RERANK_MAX with a trace (req 85).
    assert [kw for q, kw in spy if q == GOLDEN[3]["question"]] == [
        {"top_k": settings.RERANK_MAX, "return_trace": True, "_positional": ()}]
    (entry,) = out["unanswerable_diagnostic"]
    assert (entry["id"], entry["category"], entry["rerank_mode"], entry["error"]) == (
        "q004", GOLDEN[3]["category"], "applied", None)
    assert entry["final_count"] == len(entry["rerank_scores"]) == settings.RERANK_MAX
    top1 = max(s["score"] for s in entry["rerank_scores"])
    assert out["summary"]["unanswerable_top1_score_mean"] == pytest.approx(top1)
    assert out["skipped_unanswerable"] == {"count": 1, "ids": ["q004"]}
    for q in out["questions"]:  # req 86
        k10 = q["k10"]
        assert k10["rerank_mode"] == "applied" and len(k10["rerank_scores"]) == 10
        relevant = {r["chunk_id"] for r in k10["returned"] if r["relevant_to"]}
        expected = max((s["score"] for s in k10["rerank_scores"] if s["chunk_id"] in relevant), default=None)
        assert k10["best_relevant_rerank_score"] == expected
    assert GOLDEN[3]["question"] not in json.dumps(out)  # ids and scores only
    md = next((tmp_path / "results").glob("retrieval-*.md")).read_text(encoding="utf-8")
    assert "## Unanswerable diagnostic" in md


async def test_include_unanswerable_leaves_the_headline_sections_unchanged(
    session_factory, corpus, openai_mock, spy, tmp_path, overlap_reranker
):
    await run_retrieval.run(_args(corpus, tmp_path / "off"), session_factory=session_factory)
    await run_retrieval.run(_args(corpus, tmp_path / "on", include_unanswerable=True), session_factory=session_factory)
    off, on = _only_json(tmp_path / "off"), _only_json(tmp_path / "on")
    for key in ("headline_k5", "headline_k10", "diagnostic_k50", "n_answerable", "n_errors", "complete"):
        assert on["summary"][key] == off["summary"][key]
    assert on["by_category"] == off["by_category"]
    assert on["skipped_unanswerable"] == off["skipped_unanswerable"]
    assert off["include_unanswerable"] is False and "unanswerable_diagnostic" not in off
    assert "unanswerable_top1_score_mean" not in off["summary"]
    assert all("rerank_scores" not in q["k10"] for q in off["questions"])


async def test_include_unanswerable_with_replay_exits_2(session_factory, corpus, spy, tmp_path):
    args = _args(corpus, tmp_path, include_unanswerable=True, replay=tmp_path / "answers.json")
    with pytest.raises(SystemExit) as exc:
        await run_retrieval.run(args, session_factory=session_factory)
    assert exc.value.code == 2 and spy == []


def test_include_unanswerable_flag_parses():
    assert run_retrieval.parse_args([]).include_unanswerable is False
    assert run_retrieval.parse_args(["--include-unanswerable"]).include_unanswerable is True
