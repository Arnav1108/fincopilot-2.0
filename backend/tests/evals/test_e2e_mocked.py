"""Mocked end-to-end offline smoke run (spec reqs 2, 108a; plan S1-5).

A synthetic corpus in ``fincopilot_test`` (3 documents, 40 chunks with designed term
overlaps, embedded with ``fake_embed``), a ``tmp_path`` manifest and a 4-question
golden file. ``run_retrieval --smoke --offline`` must exit 0 and mark the file
offline, and ``check_results --retrieval-only --smoke`` must reject it for that reason
only. No network: the conftest guard is active and ``--offline`` creates no OpenAI client.
S6 and S7 extend this file.
"""
import asyncio
import json
import os
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from evals import check_results, run_retrieval
from evals.fakes import fake_embed
from tests._db import TEST_DATABASE_URL

TEST_URL = TEST_DATABASE_URL

# (filename, doc_type, ticker, number of chunks): 14 + 13 + 13 = 40 chunks.
DOCUMENTS = [
    ("AAPL_10-K_2024-09-28.htm", DocumentType.filing_10k, "AAPL", 14),
    ("AAPL_10-Q_2024-06-29.htm", DocumentType.filing_10q, "AAPL", 13),
    ("MSFT_10-K_2024-06-30.htm", DocumentType.filing_10k, "MSFT", 13),
]

# Evidence chunks: (document index, chunk index) -> text. The 10-Q chunk shares
# "net sales" and "iPhone" with the 10-K one, so the two compete (designed overlap).
EVIDENCE = {
    (0, 4): "Apple total net sales for fiscal 2024 were 391,035 million dollars, with iPhone net sales of "
            "201,183 million dollars across all geographic segments.",
    (1, 6): "For the third quarter Apple iPhone net sales were 39,296 million dollars and services net sales "
            "grew to 24,213 million dollars compared with the prior year quarter.",
    (2, 3): "Microsoft Intelligent Cloud revenue increased to 105,362 million dollars driven by Azure and "
            "other cloud services growth of 30 percent.",
}
# Distractors reuse some question terms so the ranking is not trivial.
DISTRACTORS = [
    "The company describes risk factors including competition, supply chain disruption and currency exposure.",
    "Operating expenses include research and development and selling, general and administrative costs.",
    "Net sales by category are disclosed in the notes to the consolidated financial statements.",
    "Cloud services contracts are recognised ratably over the contract term as revenue.",
    "The board declared a quarterly dividend and continued the share repurchase program.",
    "Gross margin percentage was affected by product mix, foreign exchange and component costs.",
    "Segment operating income reflects the allocation of shared costs across reportable segments.",
]

GOLDEN = [
    {"id": "e001", "question": "What were Apple total net sales in fiscal 2024?", "category": "figure_text",
     "answerable": True, "evidence": [{"document": DOCUMENTS[0][0], "answer_quote": EVIDENCE[(0, 4)],
                                       "answer_pages": None}],
     "reference_answer": "391,035 million dollars", "key_figures": []},
    {"id": "e002", "question": "How much were Apple iPhone net sales in the third quarter?",
     "category": "figure_text", "answerable": True,
     "evidence": [{"document": DOCUMENTS[1][0], "answer_quote": EVIDENCE[(1, 6)], "answer_pages": None}],
     "reference_answer": "39,296 million dollars", "key_figures": []},
    {"id": "e003", "question": "Compare Apple total net sales with Microsoft Intelligent Cloud revenue.",
     "category": "cross_company", "answerable": True,
     "evidence": [
         {"document": DOCUMENTS[0][0], "answer_quote": EVIDENCE[(0, 4)], "answer_pages": None},
         {"document": DOCUMENTS[2][0], "answer_quote": EVIDENCE[(2, 3)], "answer_pages": None},
     ],
     "reference_answer": "...", "key_figures": []},
    {"id": "e004", "question": "What will Apple's dividend be in 2031?", "category": "unanswerable",
     "answerable": False, "evidence": [], "reference_answer": "Not in the filings.", "key_figures": []},
]


def _chunk_text(d: int, c: int) -> str:
    if (d, c) in EVIDENCE:
        return EVIDENCE[(d, c)]
    return f"{DOCUMENTS[d][2]} section {c}: {DISTRACTORS[(d + c) % len(DISTRACTORS)]}"


@pytest.fixture
async def session_factory():
    engine = create_async_engine(TEST_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def synthetic_corpus(session_factory, tmp_path):
    """The 108a corpus, embedded with fake_embed, plus manifest and golden files."""
    async with session_factory() as db:
        user = User(clerk_user_id=f"test_{uuid.uuid4()}")
        db.add(user)
        await db.commit()
        conv = Conversation(user_id=user.id, title="e2e mocked")
        db.add(conv)
        await db.commit()
        documents, counts = {}, {}
        for d, (name, doc_type, ticker, n_chunks) in enumerate(DOCUMENTS):
            doc = Document(user_id=user.id, conversation_id=conv.id, filename=name, doc_type=doc_type,
                           ticker=ticker, status=DocumentStatus.ready, chunk_count=n_chunks)
            db.add(doc)
            await db.commit()
            documents[name], counts[name] = str(doc.id), n_chunks
            for c in range(n_chunks):
                text = _chunk_text(d, c)
                db.add(DocumentChunk(document_id=doc.id, user_id=user.id, conversation_id=conv.id,
                                     chunk_index=c, content=text, embedding=await fake_embed(text)))
            await db.commit()
        user_id, conv_id = user.id, conv.id

    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:e2e-mocked",
        "user_id": str(user_id), "conversation_id": str(conv_id), "seeded_at": "2026-12-12T00:00:00Z",
        "documents": documents, "chunk_counts": counts,
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    golden_path = tmp_path / "golden.jsonl"
    golden_path.write_text("".join(json.dumps(q) + "\n" for q in GOLDEN), encoding="utf-8")
    yield {"manifest_path": manifest_path, "golden_path": golden_path, "out": tmp_path / "results"}

    async with session_factory() as db:
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


@pytest.fixture
def bootstrap_env(monkeypatch):
    """check_results.main runs bootstrap(), which writes LANGCHAIN_* variables and sets a
    new event loop policy; restore both so later tests see the suite's state."""
    for name in ("LANGCHAIN_API_KEY", "LANGCHAIN_TRACING_V2", "LANGCHAIN_PROJECT"):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    policy = asyncio.get_event_loop_policy()
    yield
    asyncio.set_event_loop_policy(policy)


# Plan S3-8 / S4-2: every FUSION x FTS_MODE rung runs end to end.
@pytest.mark.parametrize("fusion", ["linear", "rrf"])
@pytest.mark.parametrize("fts_mode", ["and", "or"])
async def test_offline_smoke_run_is_written_and_rejected_only_as_offline(
    session_factory, synthetic_corpus, bootstrap_env, capsys, monkeypatch, fusion, fts_mode
):
    monkeypatch.setattr(settings, "FUSION", fusion)
    monkeypatch.setattr(settings, "FTS_MODE", fts_mode)
    args = run_retrieval.parse_args([
        "--smoke", "--offline", "--golden", str(synthetic_corpus["golden_path"]),
        "--manifest", str(synthetic_corpus["manifest_path"]), "--out", str(synthetic_corpus["out"]),
    ])
    with patch("app.services.retrieval.openai.AsyncOpenAI",
               side_effect=AssertionError("no openai client in offline mode")) as ctor:
        code = await run_retrieval.run(args, session_factory=session_factory)
    assert code == 0
    ctor.assert_not_called()

    files = sorted(synthetic_corpus["out"].glob("retrieval-smoke-*.json"))
    assert len(files) == 1
    out = json.loads(files[0].read_text(encoding="utf-8"))
    assert out["config"]["offline"] is True and out["config"]["smoke"] is True
    assert out["config"]["FUSION"] == fusion and out["config"]["FTS_MODE"] == fts_mode
    assert out["schema_version"] == 4
    summary = out["summary"]
    assert summary["n_answerable"] == 3 and summary["n_errors"] == 0 and summary["complete"] is True
    assert out["skipped_unanswerable"] == {"count": 1, "ids": ["e004"]}
    # fake_embed ranks by token overlap, so every evidence chunk is found within 10 (req 91a).
    assert summary["headline_k10"]["hit"] == 1.0

    capsys.readouterr()
    assert check_results.main(["--retrieval-only", "--smoke", "--retrieval", str(files[0])]) == 1
    fails = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FAIL ")]
    assert fails == ["FAIL retrieval: config.offline is true: an offline run is never a smoke or baseline run "
                     "(spec req 91d)"]
