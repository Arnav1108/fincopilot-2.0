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
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from app.services import retrieval
from app.services.rerankers import client as rerank_client
from app.services.rerankers.client import reset_breakers
from app.services.rerankers.registry import clear_reranker_cache
from evals import calibrate_floor, check_results, fakes, run_retrieval
from evals.fakes import _overlap, fake_embed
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
# Plan S6-1: a chunk only FTS can find. It shares no token with e002, so its fake cosine
# is 0, but "iPhones" stems to e002's "iphon" term; it lacks e002's other terms, so
# FTS_MODE=and never matches it (the A22 case).
FTS_ONLY = (1, 9)
FTS_ONLY_TEXT = "Shipments of iPhones rose over successive quarters."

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
    if (d, c) == FTS_ONLY:
        return FTS_ONLY_TEXT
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
        documents, counts, chunk_ids = {}, {}, {}
        for d, (name, doc_type, ticker, n_chunks) in enumerate(DOCUMENTS):
            doc = Document(user_id=user.id, conversation_id=conv.id, filename=name, doc_type=doc_type,
                           ticker=ticker, status=DocumentStatus.ready, chunk_count=n_chunks)
            db.add(doc)
            await db.commit()
            documents[name], counts[name] = str(doc.id), n_chunks
            for c in range(n_chunks):
                text = _chunk_text(d, c)
                chunk = DocumentChunk(document_id=doc.id, user_id=user.id, conversation_id=conv.id,
                                      chunk_index=c, content=text, embedding=await fake_embed(text))
                db.add(chunk)
                chunk_ids[(d, c)] = chunk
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
    yield {"manifest_path": manifest_path, "golden_path": golden_path, "out": tmp_path / "results",
           "fts_only_id": chunk_ids[FTS_ONLY].id}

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


@pytest.fixture(autouse=True)
def _fresh_rerank_state():
    reset_breakers()
    clear_reranker_cache()
    yield
    reset_breakers()
    clear_reranker_cache()


VENDOR_MODELS = {"voyage": "rerank-3", "cohere": "rerank-v5.0-fast"}  # S5-0 ids, no instruction
VENDOR_HOSTS = {"voyage": "api.voyageai.com", "cohere": "api.cohere.com"}
QUESTIONS = [q["question"] for q in GOLDEN if q["answerable"]]


async def _smoke(corpus, session_factory, monkeypatch, *, fusion="rrf", fts_mode="or",
                 provider="passthrough", behaviour="overlap", extra=()):
    """One ``run_retrieval --smoke --offline`` run. Returns the exit code, the result file,
    its JSON, the ``top_k=10`` (results, trace) pairs in question order and the hosts of
    every fake rerank request. The OpenAI constructor raises if it is ever called."""
    for name, value in (("FUSION", fusion), ("FTS_MODE", fts_mode), ("RERANK_PROVIDER", provider),
                        ("RERANK_MODEL", VENDOR_MODELS.get(provider, "")),
                        ("VOYAGE_API_KEY", "dummy-voyage"), ("COHERE_API_KEY", "dummy-cohere")):
        monkeypatch.setattr(settings, name, value)
    requests: list[str] = []
    fake_transport = fakes.fake_rerank_transport

    def transport(_offline_default: str) -> httpx.MockTransport:
        inner = fake_transport(behaviour)

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.host)
            return await inner.handle_async_request(request)

        return httpx.MockTransport(handler)

    monkeypatch.setattr(fakes, "fake_rerank_transport", transport)  # offline_mode imports it per run
    traced, call_retrieve = [], run_retrieval.call_retrieve

    async def recording(*args, **kwargs):
        out = await call_retrieve(*args, **kwargs)
        if kwargs.get("return_trace") and kwargs["top_k"] == 10:
            traced.append(out)
        return out

    monkeypatch.setattr(run_retrieval, "call_retrieve", recording)
    args = run_retrieval.parse_args([
        "--smoke", "--offline", "--golden", str(corpus["golden_path"]),
        "--manifest", str(corpus["manifest_path"]), "--out", str(corpus["out"]), *extra,
    ])
    with patch("app.services.retrieval.openai.AsyncOpenAI",
               side_effect=AssertionError("no openai client in offline mode")) as ctor:
        code = await run_retrieval.run(args, session_factory=session_factory)
    ctor.assert_not_called()
    (path,) = sorted(corpus["out"].glob("retrieval-smoke-*.json"))
    return code, path, json.loads(path.read_text(encoding="utf-8")), traced, requests


# Spec reqs 106, 108a (ladder): every configuration runs end to end (plan S6-1).
LADDER = [
    ("linear", "and", "passthrough"), ("linear", "or", "passthrough"),
    ("rrf", "and", "passthrough"), ("rrf", "or", "passthrough"),
    ("rrf", "or", "voyage"), ("rrf", "or", "cohere"),
]


@pytest.mark.parametrize("fusion, fts_mode, provider", LADDER)
async def test_offline_smoke_run_is_written_and_rejected_only_as_offline(
    session_factory, synthetic_corpus, bootstrap_env, capsys, monkeypatch, fusion, fts_mode, provider
):
    code, path, out, traced, requests = await _smoke(
        synthetic_corpus, session_factory, monkeypatch, fusion=fusion, fts_mode=fts_mode, provider=provider)
    assert code == 0
    config = out["config"]
    assert config["offline"] is True and config["smoke"] is True
    assert (config["FUSION"], config["FTS_MODE"], config["RERANK_PROVIDER"]) == (fusion, fts_mode, provider)
    assert config["RERANK_MODEL"] == VENDOR_MODELS.get(provider, "")
    assert out["schema_version"] == 6
    summary = out["summary"]
    assert summary["n_answerable"] == 3 and summary["n_errors"] == 0 and summary["complete"] is True
    assert out["skipped_unanswerable"] == {"count": 1, "ids": ["e004"]}
    # fake_embed ranks by token overlap, so every evidence chunk is found within 10 (req 91a).
    assert summary["headline_k10"]["hit"] == 1.0
    mode = "passthrough" if provider == "passthrough" else "applied"
    assert [(t.fusion, t.fts_mode, t.rerank_mode, t.rerank_provider) for _, t in traced] == \
        [(fusion, fts_mode, mode, provider)] * 3
    # Three retrieve calls per question (k5, k10, k50); passthrough never calls a provider.
    assert requests == ([] if provider == "passthrough" else [VENDOR_HOSTS[provider]] * 9)

    capsys.readouterr()
    assert check_results.main(["--retrieval-only", "--smoke", "--retrieval", str(path)]) == 1
    fails = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FAIL ")]
    assert fails == ["FAIL retrieval: config.offline is true: an offline run is never a smoke or baseline run "
                     "(spec req 91d)"]


@pytest.mark.parametrize("fts_mode", ["and", "or"])
async def test_fts_only_chunk_is_fused_under_or_only(session_factory, synthetic_corpus, monkeypatch, fts_mode):
    # Req 108a (dense + FTS + RRF). The corpus has 40 chunks, fewer than DENSE_K=100, so
    # the dense leg would return every chunk; it is cut to 3 here (as in S3-8's test).
    monkeypatch.setattr(retrieval, "DENSE_K", 3)
    code, _, _, traced, _ = await _smoke(synthetic_corpus, session_factory, monkeypatch, fts_mode=fts_mode)
    assert code == 0
    _, trace = traced[1]  # e002
    assert len(trace.vector) == 3 and synthetic_corpus["fts_only_id"] not in {c.chunk_id for c in trace.vector}
    lone = [m for m in trace.merged if m.chunk_id == synthetic_corpus["fts_only_id"]]
    if fts_mode == "and":
        assert lone == []
        return
    (merged,) = lone
    assert merged.dense_rank is None and merged.fts_rank is not None
    assert merged.fusion_score == pytest.approx(1 / (60 + merged.fts_rank))


async def test_overlap_rerank_orders_final_by_overlap_then_chunk_id(session_factory, synthetic_corpus, monkeypatch):
    # Req 108a (rerank): with "overlap", final follows Jaccard overlap, ties by chunk_id.
    code, _, _, traced, _ = await _smoke(synthetic_corpus, session_factory, monkeypatch, provider="voyage")
    assert code == 0 and len(traced) == 3
    for question, (results, trace) in zip(QUESTIONS, traced):
        assert trace.rerank_mode == "applied" and len(results) == 10
        assert [r.rerank_score for r in results] == pytest.approx([_overlap(question, r.content) for r in results])
        assert [r.chunk_id for r in results] == [
            r.chunk_id for r in sorted(results, key=lambda r: (-r.rerank_score, r.chunk_id))]
        assert [c.chunk_id for c in trace.final] == [r.chunk_id for r in results]


# Spec reqs 107 (gate 3), 108a (fallback, breaker, no network); plan S6-2.
FALLBACKS = [  # behaviour, error code, attempts per call
    ("timeout", "timeout", 1), ("http_503", "http_5xx", 2), ("http_401", "http_4xx", 1),
    ("invalid", "invalid_response", 1),
]


@pytest.mark.parametrize("behaviour, error, attempts", FALLBACKS)
async def test_rerank_failure_falls_back_to_the_fused_order(
    session_factory, synthetic_corpus, monkeypatch, behaviour, error, attempts
):
    # A run makes 9 rerank calls (3 questions x k5/k10/k50), so the breaker would open at
    # the 5th. It has its own test below; here it never opens, so every call reaches the
    # transport and every k10 trace shows the fallback (gate 3 reads all of them).
    monkeypatch.setattr(rerank_client, "BREAKER_THRESHOLD", 1000)
    if behaviour == "timeout":
        monkeypatch.setattr(settings, "RERANK_TIMEOUT_S", 0.05)  # the fake sleeps an hour
    code, _, out, traced, requests = await _smoke(
        synthetic_corpus, session_factory, monkeypatch, provider="voyage", behaviour=behaviour)
    assert code == 0 and out["summary"]["n_errors"] == 0 and len(traced) == 3
    for results, trace in traced:
        assert (trace.rerank_mode, trace.rerank_error, trace.rerank_attempts) == ("fallback", error, attempts)
        final = [c.chunk_id for c in trace.final]
        assert final and final == [m.chunk_id for m in trace.merged][:len(final)]
        assert all(r.rerank_score is None for r in results)
    assert len(requests) == 9 * attempts


async def test_breaker_opens_after_five_failures_and_skips_the_transport(
    session_factory, synthetic_corpus, monkeypatch
):
    # Calls 1-5 (e001 k5/k10/k50, e002 k5/k10) fail and open the breaker; calls 6-9 never
    # reach the transport. e003's k10 call is the 8th.
    code, _, out, traced, requests = await _smoke(
        synthetic_corpus, session_factory, monkeypatch, provider="voyage", behaviour="http_401")
    assert code == 0 and out["summary"]["n_errors"] == 0
    assert len(requests) == 5
    assert [t.rerank_mode for _, t in traced] == ["fallback", "fallback", "circuit_open"]
    _, opened = traced[2]
    assert (opened.rerank_attempts, opened.rerank_error) == (0, None)
    final = [c.chunk_id for c in opened.final]
    assert final == [m.chunk_id for m in opened.merged][:len(final)]


async def test_unanswerable_diagnostic_feeds_calibrate_floor(session_factory, synthetic_corpus, monkeypatch, capsys):
    # Req 108a (unanswerable and floor), plan S7-2 / A5.
    code, path, out, _, _ = await _smoke(synthetic_corpus, session_factory, monkeypatch, provider="voyage",
                                         extra=["--include-unanswerable"])
    assert code == 0 and out["include_unanswerable"] is True
    assert [(e["id"], e["rerank_mode"]) for e in out["unanswerable_diagnostic"]] == [("e004", "applied")]
    assert calibrate_floor.main(["--retrieval", str(path)]) == 0
    report = path.with_name(f"{path.stem}-floor.md")
    assert "Proposed RERANK_FLOOR = " in report.read_text(encoding="utf-8")


# ── Ingestion v2 plan S7-5 (req 54): a v1 and a v2 corpus seeded through seed_corpus ──

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SEED_FILINGS = [  # (corpus.json entry without sha256, fixture file)
    ({"ticker": "EXMP", "cik": 9999001, "form": "10-K", "accession": "0009999001-26-000001",
      "period_of_report": "2026-09-26", "filing_date": "2026-11-01", "primary_document": "exmp-10k.htm",
      "document": "EXMP_10-K_2026-09-26.htm"}, "sec_like_10k.html"),
    ({"ticker": "EXMP", "cik": 9999001, "form": "10-Q", "accession": "0009999001-27-000002",
      "period_of_report": "2026-12-26", "filing_date": "2027-02-01", "primary_document": "exmp-10q.htm",
      "document": "EXMP_10-Q_2026-12-26.htm"}, "sec_like_10q.html"),
]
SEED_QUOTES = (
    "Statement 0 notes that revenue expenditure currency backlog licensing amortization commodity payables",
    "Statement 5000 notes that payables liquidity demand outlook hardware taxation dividend lease margin",
)
SEED_GOLDEN = [
    {"id": f"s00{i + 1}", "question": f"What does statement {n} note about {topic}?", "category": "narrative",
     "answerable": True, "evidence": [{"document": SEED_FILINGS[i][0]["document"], "answer_quote": SEED_QUOTES[i],
                                       "answer_pages": None}],
     "reference_answer": "...", "key_figures": []}
    for i, (n, topic) in enumerate(((0, "revenue expenditure and currency backlog"), (5000, "payables and taxation")))
] + [GOLDEN[3]]


def _fake_embedding_client() -> MagicMock:
    """The ingestion task's OpenAI client: fake_embed vectors, so offline queries rank by overlap."""
    client = MagicMock()
    client.embeddings.create.side_effect = lambda model, input: MagicMock(  # noqa: A006
        data=[MagicMock(embedding=fakes._fake_vector(text)) for text in input])
    return client


@pytest.fixture
async def seeded_corpora(session_factory, tmp_path, monkeypatch):
    """The two fixture filings seeded once per chunker by seed_corpus.seed_documents, which
    runs the production ingest_document in-process (test DB, fake embeddings, no network)."""
    from evals import seed_corpus
    from tests._sync_db import sync_session_factory

    entries, files = [], {}
    for entry, name in SEED_FILINGS:
        entries.append({**entry, "sha256": seed_corpus.sha256_bytes((FIXTURES / name).read_bytes())})
        files[entry["document"]] = FIXTURES / name
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps(entries), encoding="utf-8")
    golden = tmp_path / "seed-golden.jsonl"
    golden.write_text("".join(json.dumps(q) + "\n" for q in SEED_GOLDEN), encoding="utf-8")
    clerk_ids, out = [], {}
    with sync_session_factory() as sync_factory:
        monkeypatch.setattr("app.tasks.ingestion._SessionLocal", sync_factory)
        monkeypatch.setattr("app.tasks.ingestion.openai.OpenAI", lambda *a, **k: _fake_embedding_client())
        monkeypatch.setattr("app.tasks.ingestion.time.sleep", lambda _s: None)
        try:
            for chunker in ("v1", "v2"):
                target = seed_corpus.seed_target(False, chunker)
                target["clerk_user_id"] += f":e2e-{uuid.uuid4()}"  # never the real eval user
                target["manifest_path"] = tmp_path / target["manifest_path"].name
                clerk_ids.append(target["clerk_user_id"])
                manifest = await seed_corpus.seed_documents(
                    session_factory, entries, files, corpus_path=corpus,
                    chunker_version=seed_corpus.CHUNKERS[chunker], **target)
                out[chunker] = {"manifest": manifest, "manifest_path": target["manifest_path"],
                                "golden_path": golden, "out": tmp_path / f"results-{chunker}"}
            yield out
        finally:
            async with session_factory() as db:
                await db.execute(delete(User).where(User.clerk_user_id.in_(clerk_ids)))
                await db.commit()


async def test_offline_smoke_over_a_v1_and_a_v2_seeded_corpus(
    session_factory, seeded_corpora, bootstrap_env, capsys, monkeypatch
):
    from app.ingestion.v2.config import ChunkerConfig
    from evals.common import verify_manifest
    from evals.seed_corpus import V1_CHUNKER_CONFIG

    v1, v2 = seeded_corpora["v1"]["manifest"], seeded_corpora["v2"]["manifest"]
    assert (v1["chunker_version"], v2["chunker_version"]) == (1, 2) and v1["user_id"] != v2["user_id"]
    for chunker, version, chunker_config in (("v1", 1, V1_CHUNKER_CONFIG),
                                             ("v2", 2, ChunkerConfig.from_settings().as_dict())):
        corpus = seeded_corpora[chunker]
        async with session_factory() as db:
            assert await verify_manifest(db, corpus["manifest"]) == []
        code, path, out, _, _ = await _smoke(corpus, session_factory, monkeypatch)
        assert code == 0, chunker
        config, summary = out["config"], out["summary"]
        assert out["schema_version"] == 6 and config["offline"] is True
        assert summary["n_answerable"] == 2 and summary["n_errors"] == 0 and summary["complete"] is True
        n = sum(corpus["manifest"]["chunk_counts"].values())
        assert config["chunker_versions_in_scope"] == {str(version): n} and config["corpus_stats"]["chunks"] == n
        assert config["chunker_config"] == chunker_config
        share = config["corpus_stats"]["table_chunk_share"]
        assert share > 0 if chunker == "v2" else share == 0.0
        capsys.readouterr()
        assert check_results.main(["--retrieval-only", "--smoke", "--retrieval", str(path)]) == 1
        fails = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FAIL ")]
        assert fails == ["FAIL retrieval: config.offline is true: an offline run is never a smoke or baseline run "
                         "(spec req 91d)"], chunker
