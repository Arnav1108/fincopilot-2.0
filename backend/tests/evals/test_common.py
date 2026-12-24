"""Tests for evals.common: bootstrap, load_manifest, results_path, exit codes,
verify_manifest and config_snapshot (spec tests 6, 7, 8)."""
import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import delete

import evals
from app.config import settings
from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from evals import common

BACKEND_DIR = Path(evals.__file__).resolve().parent.parent

LANGCHAIN_VARS = ("LANGCHAIN_API_KEY", "LANGCHAIN_TRACING_V2", "LANGCHAIN_PROJECT")


@pytest.fixture
def env(monkeypatch):
    """Register the LANGCHAIN_* variables with monkeypatch so bootstrap's writes are undone."""
    for name in LANGCHAIN_VARS:
        monkeypatch.setenv(name, "pre-test")
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "sentinel-ls-key")
    monkeypatch.setattr(settings, "LANGCHAIN_TRACING_V2", True)
    return monkeypatch


@pytest.fixture
def policy_spy(monkeypatch):
    """Never touch the real event loop policy; record what bootstrap would install."""
    spy = MagicMock()
    monkeypatch.setattr(asyncio, "set_event_loop_policy", spy)
    return spy


def _manifest(**overrides):
    data = {
        "version": 1,
        "corpus_sha256": "0" * 64,
        "clerk_user_id": "eval:rag-golden-v1",
        "user_id": "00000000-0000-0000-0000-000000000001",
        "conversation_id": "00000000-0000-0000-0000-000000000002",
        "seeded_at": "2026-12-06T00:00:00Z",
        "documents": {"AAPL_10-K_2024-09-28.htm": "00000000-0000-0000-0000-000000000003"},
        "chunk_counts": {"AAPL_10-K_2024-09-28.htm": 42},
    }
    data.update(overrides)
    return data


# ── exit codes ─────────────────────────────────────────────────────────────

def test_exit_code_constants():
    assert (common.EXIT_OK, common.EXIT_FAILURE, common.EXIT_CONFIG) == (0, 1, 2)


# ── bootstrap ──────────────────────────────────────────────────────────────

def test_bootstrap_exits_2_outside_backend(env, policy_spy, tmp_path):
    env.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        common.bootstrap()
    assert exc.value.code == 2
    # It exits before changing anything.
    assert all(os.environ[name] == "pre-test" for name in LANGCHAIN_VARS)
    policy_spy.assert_not_called()


def test_bootstrap_exits_2_when_only_app_dir_present(env, policy_spy, tmp_path):
    (tmp_path / "app").mkdir()
    env.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        common.bootstrap()
    assert exc.value.code == 2


def test_bootstrap_sets_langchain_vars(env, policy_spy):
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    assert os.environ["LANGCHAIN_API_KEY"] == "sentinel-ls-key"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "true"
    assert os.environ["LANGCHAIN_PROJECT"] == "fincopilot-evals"


def test_bootstrap_ls_project_and_no_trace(env, policy_spy):
    env.chdir(BACKEND_DIR)
    common.bootstrap(ls_project="my-project", no_trace=True)
    assert os.environ["LANGCHAIN_PROJECT"] == "my-project"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "false"


def test_bootstrap_tracing_off_in_settings(env, policy_spy):
    env.setattr(settings, "LANGCHAIN_TRACING_V2", False)
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    assert os.environ["LANGCHAIN_TRACING_V2"] == "false"


def test_bootstrap_sets_selector_policy_on_win32(env, policy_spy):
    class FakeSelectorPolicy:
        pass

    env.setattr(sys, "platform", "win32")
    env.setattr(asyncio, "WindowsSelectorEventLoopPolicy", FakeSelectorPolicy, raising=False)
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    policy_spy.assert_called_once()
    assert isinstance(policy_spy.call_args.args[0], FakeSelectorPolicy)


def test_bootstrap_leaves_policy_alone_off_windows(env, policy_spy):
    env.setattr(sys, "platform", "linux")
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    policy_spy.assert_not_called()


def test_bootstrap_imports_app_models(env, policy_spy):
    imported = []
    real_import = common.importlib.import_module

    def spy(name, *args, **kwargs):
        imported.append(name)
        return real_import(name, *args, **kwargs)

    env.setattr(common.importlib, "import_module", spy)
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    assert "app.models" in imported


# ── load_manifest ──────────────────────────────────────────────────────────

def test_load_manifest_missing_exits_2(tmp_path):
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(tmp_path / "manifest.json")
    assert exc.value.code == 2


def test_load_manifest_invalid_json_exits_2(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(path)
    assert exc.value.code == 2


def test_load_manifest_missing_key_exits_2(tmp_path, capsys):
    data = _manifest()
    del data["chunk_counts"]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(path)
    assert exc.value.code == 2
    assert "chunk_counts" in capsys.readouterr().err


def test_load_manifest_wrong_version_exits_2(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_manifest(version=2)), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(path)
    assert exc.value.code == 2


def test_load_manifest_returns_dict(tmp_path):
    data = _manifest()
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert common.load_manifest(path) == data


# ── results_path ───────────────────────────────────────────────────────────

NOW = datetime(2026, 12, 6, 9, 5, 7, tzinfo=timezone.utc)
SHA = "134fe76aabbccddeeff00112233445566778899"


def test_results_path_naming(tmp_path):
    stem = common.results_path("retrieval", out_dir=tmp_path, now=NOW, sha=SHA)
    assert stem == tmp_path / "retrieval-20261206T090507Z-134fe76"
    assert stem.with_suffix(".json").name == "retrieval-20261206T090507Z-134fe76.json"
    assert stem.with_suffix(".md").name == "retrieval-20261206T090507Z-134fe76.md"


def test_results_path_smoke_and_answers(tmp_path):
    stem = common.results_path("answers", smoke=True, out_dir=tmp_path, now=NOW, sha=SHA)
    assert stem.name == "answers-smoke-20261206T090507Z-134fe76"


def test_results_path_converts_to_utc(tmp_path):
    ist = timezone(timedelta(hours=5, minutes=30))
    local = datetime(2026, 12, 6, 14, 35, 7, tzinfo=ist)
    stem = common.results_path("retrieval", out_dir=tmp_path, now=local, sha=SHA)
    assert stem.name == "retrieval-20261206T090507Z-134fe76"


def test_results_path_unknown_sha(tmp_path):
    stem = common.results_path("retrieval", out_dir=tmp_path, now=NOW, sha="unknown")
    assert stem.name == "retrieval-20261206T090507Z-unknown"


def test_results_path_creates_out_dir(tmp_path):
    out = tmp_path / "a" / "b"
    common.results_path("retrieval", out_dir=out, now=NOW, sha=SHA)
    assert out.is_dir()


def test_results_path_rejects_unknown_kind(tmp_path):
    with pytest.raises(ValueError):
        common.results_path("bogus", out_dir=tmp_path, now=NOW, sha=SHA)


def test_results_path_default_sha_is_real_git_sha(tmp_path):
    stem = common.results_path("retrieval", out_dir=tmp_path, now=NOW)
    sha7 = stem.name.rsplit("-", 1)[1]
    full = common.git_sha()
    assert sha7 == (full[:7] if full != "unknown" else "unknown")


# ── verify_manifest (test 8, DB-backed) ────────────────────────────────────

async def _seed_corpus(db, user, n_docs=2, chunks_per_doc=2):
    """One conversation with ``n_docs`` ready documents of ``chunks_per_doc`` chunks each."""
    conv = Conversation(user_id=user.id, title="verify_manifest test")
    db.add(conv)
    await db.commit()
    docs = {}
    for d in range(n_docs):
        doc = Document(
            user_id=user.id,
            conversation_id=conv.id,
            filename=f"DOC{d}_10-K_2024-09-28.htm",
            doc_type=DocumentType.filing_10k,
            status=DocumentStatus.ready,
            chunk_count=chunks_per_doc,
        )
        db.add(doc)
        await db.commit()
        for i in range(chunks_per_doc):
            db.add(DocumentChunk(
                document_id=doc.id,
                user_id=user.id,
                conversation_id=conv.id,
                chunk_index=i,
                content=f"doc {d} chunk {i}",
            ))
        await db.commit()
        docs[doc.filename] = doc
    manifest = _manifest(
        user_id=str(user.id),
        conversation_id=str(conv.id),
        documents={name: str(doc.id) for name, doc in docs.items()},
        chunk_counts={name: chunks_per_doc for name in docs},
    )
    return conv, docs, manifest


async def test_verify_manifest_matching_db(db, test_user):
    _, _, manifest = await _seed_corpus(db, test_user)
    assert await common.verify_manifest(db, manifest) == []


async def test_verify_manifest_missing_document(db, test_user):
    _, _, manifest = await _seed_corpus(db, test_user)
    manifest["documents"]["GONE_10-Q_2024-12-28.htm"] = str(uuid.uuid4())
    manifest["chunk_counts"]["GONE_10-Q_2024-12-28.htm"] = 3
    errors = await common.verify_manifest(db, manifest)
    assert len(errors) == 1
    assert "GONE_10-Q_2024-12-28.htm" in errors[0] and "not found" in errors[0]


async def test_verify_manifest_status_not_ready(db, test_user):
    _, docs, manifest = await _seed_corpus(db, test_user)
    doc = docs["DOC1_10-K_2024-09-28.htm"]
    doc.status = DocumentStatus.failed
    await db.commit()
    errors = await common.verify_manifest(db, manifest)
    assert len(errors) == 1
    assert "DOC1_10-K_2024-09-28.htm" in errors[0] and "failed" in errors[0]


async def test_verify_manifest_chunk_count_mismatch(db, test_user):
    _, _, manifest = await _seed_corpus(db, test_user)
    manifest["chunk_counts"]["DOC0_10-K_2024-09-28.htm"] = 3
    errors = await common.verify_manifest(db, manifest)
    # Both the recorded chunk_count and the chunk-row count disagree with the manifest.
    assert len(errors) == 2
    assert all("DOC0_10-K_2024-09-28.htm" in e for e in errors)


async def test_verify_manifest_chunk_rows_differ_from_chunk_count(db, test_user):
    _, docs, manifest = await _seed_corpus(db, test_user)
    doc = docs["DOC0_10-K_2024-09-28.htm"]
    await db.execute(
        delete(DocumentChunk).where(DocumentChunk.document_id == doc.id, DocumentChunk.chunk_index == 0)
    )
    await db.commit()
    errors = await common.verify_manifest(db, manifest)
    assert errors == ["DOC0_10-K_2024-09-28.htm: 1 chunk rows in the conversation, manifest says 2"]


async def test_verify_manifest_document_in_other_conversation(db, test_user):
    _, docs, manifest = await _seed_corpus(db, test_user)
    other = Conversation(user_id=test_user.id, title="other")
    db.add(other)
    await db.commit()
    manifest["conversation_id"] = str(other.id)
    errors = await common.verify_manifest(db, manifest)
    # Each document is outside the conversation, and none of its chunks are in it.
    assert len(errors) == 4
    assert any("not in the manifest user/conversation" in e for e in errors)


async def test_verify_manifest_flags_chunks_of_the_wrong_chunker_version(db, test_user):
    # Ingestion v2 plan S7-4a (req 50): one message per document with chunks of another version.
    from sqlalchemy import update

    _, docs, manifest = await _seed_corpus(db, test_user)
    assert "chunker_version" not in manifest and await common.verify_manifest(db, manifest) == []  # defaults to 1
    doc = docs["DOC1_10-K_2024-09-28.htm"]
    await db.execute(update(DocumentChunk).where(DocumentChunk.document_id == doc.id, DocumentChunk.chunk_index == 1)
                     .values(chunker_version=2))
    await db.commit()
    assert await common.verify_manifest(db, manifest) == [
        "DOC1_10-K_2024-09-28.htm: 1 chunks have chunker_version 2, manifest says 1"]
    errors = await common.verify_manifest(db, {**manifest, "chunker_version": 2})
    assert sorted(errors) == [  # ordered by document id in the query; sorted here by name
        "DOC0_10-K_2024-09-28.htm: 2 chunks have chunker_version 1, manifest says 2",
        "DOC1_10-K_2024-09-28.htm: 1 chunks have chunker_version 1, manifest says 2"]


async def test_verify_manifest_empty_or_invalid(db):
    assert await common.verify_manifest(db, _manifest(documents={}, chunk_counts={})) == [
        "manifest lists no documents"
    ]
    errors = await common.verify_manifest(db, _manifest(user_id="not-a-uuid"))
    assert len(errors) == 1 and "invalid id" in errors[0]


# ── config_snapshot (test 7, DB-backed) ────────────────────────────────────

SNAPSHOT_KEYS = {
    # req 74
    "timestamp_utc", "git_sha", "git_dirty", "python_version", "langsmith_version",
    # req 75
    "HYBRID_SEARCH_ALPHA", "ROUTER_MODEL", "PLANNER_MODEL",
    "TOOL_SELECTOR_MODEL", "SYNTHESIZER_MODEL", "embedding_model", "smoke",
    # req 76
    "hnsw_ef_search", "pgvector_version", "document_count", "chunk_count",
    # req 77
    "explain",
    # req 78
    "golden_sha256", "golden_question_count", "manifest_sha256", "corpus_sha256",
    # plan A4
    "runner", "cli_args",
    # spec req 81 (S3)
    "retrieval_version", "FUSION", "FTS_MODE", "linear_pool_multiplier", "dense_k", "fts_k", "rrf_k",
    "hnsw_ef_search_applied", "hnsw_iterative_scan", "fts_stoplist_sha256",
    # spec req 81 (S5)
    "RERANK_PROVIDER", "RERANK_MODEL", "RERANK_CANDIDATES", "RERANK_MAX", "RERANK_MIN", "RERANK_FLOOR",
    "RERANK_TIMEOUT_S", "rerank_instruction_sha256", "rerank_supports_instruction",
}


@pytest.fixture
def secret_settings(monkeypatch):
    """Sentinel values for every secret setting; returns them for leak checks."""
    sentinels = {name: f"SENTINEL-{name}-a1b2c3" for name in common.SECRET_SETTINGS}
    for name, value in sentinels.items():
        monkeypatch.setattr(settings, name, value)
    return sentinels


async def _snapshot_inputs(db, user, tmp_path):
    _, _, manifest = await _seed_corpus(db, user, n_docs=2, chunks_per_doc=3)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    golden_path = tmp_path / "v1.jsonl"
    golden_path.write_text('{"id": "q001"}\n{"id": "q002"}\n\n{"id": "q003"}\n', encoding="utf-8")
    return manifest, manifest_path, golden_path


async def test_config_snapshot_retrieval_keys_and_values(db, test_user, tmp_path, secret_settings):
    manifest, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    snap = await common.config_snapshot(
        db,
        runner="retrieval",
        cli_args={"golden": golden_path, "smoke": True, "no_trace": False},
        golden_path=golden_path,
        manifest_path=manifest_path,
    )
    assert SNAPSHOT_KEYS <= set(snap)
    assert "live_tools" not in snap and "model" not in snap
    assert snap["runner"] == "retrieval"
    assert snap["smoke"] is True
    assert snap["embedding_model"] == "text-embedding-3-small"
    assert snap["HYBRID_SEARCH_ALPHA"] == settings.HYBRID_SEARCH_ALPHA
    assert "RERANK_ENABLED" not in snap  # spec req 90
    assert (snap["RERANK_PROVIDER"], snap["RERANK_MODEL"], snap["RERANK_FLOOR"]) == ("passthrough", "", None)
    assert (snap["RERANK_CANDIDATES"], snap["RERANK_MAX"], snap["RERANK_MIN"], snap["RERANK_TIMEOUT_S"]) == (50, 10, 3, 1.5)
    from app.services.rerankers import RERANK_INSTRUCTION_SHA256

    assert snap["rerank_instruction_sha256"] == RERANK_INSTRUCTION_SHA256
    assert snap["rerank_supports_instruction"] is False
    assert snap["document_count"] == 2
    assert snap["chunk_count"] == 6
    assert snap["golden_question_count"] == 3
    assert snap["golden_sha256"] == common.file_sha256(golden_path)
    assert snap["manifest_sha256"] == common.file_sha256(manifest_path)
    assert snap["corpus_sha256"] == manifest["corpus_sha256"]
    assert isinstance(snap["git_dirty"], (bool, type(None)))
    assert snap["langsmith_version"] == "0.16.8"
    assert snap["pgvector_version"] and not str(snap["pgvector_version"]).startswith("error")
    assert snap["hnsw_ef_search"] == "40"  # the session default: the prelude ran in a rolled-back savepoint
    assert (snap["retrieval_version"], snap["FUSION"], snap["FTS_MODE"]) == ("v2", "linear", "and")
    assert (snap["linear_pool_multiplier"], snap["dense_k"], snap["fts_k"], snap["rrf_k"]) == (3, 100, 100, 60)
    assert snap["hnsw_ef_search_applied"] == 100 and snap["hnsw_iterative_scan"] == "strict_order"
    from app.services.fts_terms import STOPLIST_SHA256

    assert snap["fts_stoplist_sha256"] == STOPLIST_SHA256  # plan A4: filled in S4-2
    assert snap["cli_args"]["golden"] == golden_path.as_posix()
    # The whole snapshot is JSON-serialisable.
    json.dumps(snap)


async def test_config_snapshot_chunker_keys(db, test_user, tmp_path, secret_settings, monkeypatch):
    # Ingestion v2 plan S7-4b (spec req 51).
    from sqlalchemy import update

    from app.ingestion.v2.chunker import header_format_sha256

    manifest, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    doc_ids = [uuid.UUID(d) for d in manifest["documents"].values()]
    await db.execute(update(DocumentChunk).where(DocumentChunk.document_id == doc_ids[0], DocumentChunk.chunk_index == 0)
                     .values(chunk_type="table", content="| a | b |\n| 1 | 2 |"))
    await db.commit()
    recorded = {"chunk_max_tokens": 700, "table_max_tokens": 1800}  # what the seed used
    manifest_path.write_text(json.dumps({**manifest, "chunker_version": 1, "chunker_config": recorded}), encoding="utf-8")
    monkeypatch.setattr(settings, "CHUNK_MAX_TOKENS", 123, raising=False)  # the environment differs
    monkeypatch.setattr(settings, "FISCAL_FILTER", "lenient")
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    assert set(common.CHUNKER_SETTINGS) | {"chunker_versions_in_scope", "chunker_config", "header_format_sha256",
                                           "corpus_stats"} <= set(snap)
    assert (snap["CHUNKER"], snap["FISCAL_FILTER"], snap["RERANK_WITH_HEADER"], snap["SYNTH_CHUNK_LABEL"]) == (
        "v1", "lenient", False, "filename")
    assert (snap["RERANK_DOC_MAX_TOKENS"], snap["EMBEDDING_BATCH_MAX_TOKENS"], snap["EMBEDDING_INPUT_MAX_TOKENS"]) == (
        1500, 0, 8000)
    assert snap["chunker_config"] == recorded  # from the manifest, not the environment
    assert snap["header_format_sha256"] == header_format_sha256()
    assert snap["chunker_versions_in_scope"] == {"1": 6}
    stats = snap["corpus_stats"]
    assert (stats["chunks"], stats["table_chunk_share"]) == (6, round(1 / 6, 4))
    assert stats["tokens_max"] >= stats["tokens_p95"] >= 1 and stats["tokens_mean"] > 0
    json.dumps(snap)
    # A chunk of another version shows up as a second key (check_results rejects such a file).
    await db.execute(update(DocumentChunk).where(DocumentChunk.document_id == doc_ids[1]).values(chunker_version=2))
    await db.commit()
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    assert snap["chunker_versions_in_scope"] == {"1": 3, "2": 3}
    # The answers snapshot itself is unchanged (run_answers adds the schema 3 keys after it).
    answers = await common.config_snapshot(
        db, runner="answers", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    assert not ({"chunker_versions_in_scope", "corpus_stats", "chunker_config"} | set(common.CHUNKER_SETTINGS)) & set(answers)


async def test_config_snapshot_chunker_config_null_for_an_old_manifest(db, test_user, tmp_path):
    _, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    assert snap["chunker_config"] is None and snap["corpus_stats"]["table_chunk_share"] == 0.0


def test_nearest_rank():
    assert common.nearest_rank([], 95) is None
    assert common.nearest_rank([5], 95) == 5
    assert common.nearest_rank(list(range(1, 21)), 95) == 19 and common.nearest_rank(list(range(1, 101)), 95) == 95


async def test_config_snapshot_explain(db, test_user, tmp_path, secret_settings):
    _, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    explain = snap["explain"]
    assert set(explain) == {"dense_leg", "uses_hnsw"}  # plan A9
    # Plain EXPLAIN text of a LIMIT query (the LIMIT is covered by
    # test_dense_leg_statement_is_retrievals).
    assert explain["dense_leg"].startswith("Limit")
    assert "ANALYZE" not in explain["dense_leg"] and "actual time" not in explain["dense_leg"]
    # The test schema comes from create_all, so the HNSW index does not exist (F22).
    assert explain["uses_hnsw"] is False
    # The 1536-float literal is not stored.
    assert "0.0,0.0,0.0" not in explain["dense_leg"]


def test_dense_leg_statement_is_retrievals(monkeypatch):
    from sqlalchemy.dialects import postgresql

    from app.services import retrieval

    # Req 47: Phase 0's _RERANK_CANDIDATE_MULTIPLIER is now LINEAR_POOL_MULTIPLIER.
    assert retrieval.LINEAR_POOL_MULTIPLIER == 3 and not hasattr(retrieval, "_RERANK_CANDIDATE_MULTIPLIER")
    assert not hasattr(common, "vector_statement")
    user_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    # Req 80: the same builder as retrieval.py; plan A9: the top_k=10 call's leg.
    ours = common.dense_leg_statement(user_id, conversation_id)
    theirs = retrieval.dense_leg_statement(user_id, conversation_id, common._EXPLAIN_QUERY_VECTOR, limit=30)
    dialect = postgresql.dialect()
    assert str(ours.compile(dialect=dialect)) == str(theirs.compile(dialect=dialect))
    assert ours._limit_clause.value == 30 and common.ef_search_applied() == 100
    monkeypatch.setattr(settings, "FUSION", "rrf")
    assert common.dense_leg_statement(user_id, conversation_id)._limit_clause.value == retrieval.DENSE_K == 100


async def test_config_snapshot_answers_tool_fields(db, test_user, tmp_path, secret_settings):
    _, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    cli_args = {
        "model": "gpt-4o",
        "judge_model": "gpt-4o",
        "live_tools": True,
        "smoke": False,
        "stubbed_tools": {"document_finder"},
        "not_registered": ["news_fetch"],
    }
    snap = await common.config_snapshot(
        db, runner="answers", cli_args=cli_args, golden_path=golden_path, manifest_path=manifest_path
    )
    assert snap["model"] == "gpt-4o" and snap["judge_model"] == "gpt-4o"
    for key in ("JUDGE_MODEL", "TITLE_MODEL", "ROUTER_REASONING_EFFORT", "JUDGE_REASONING_EFFORT", "SYNTHESIZER_TEMPERATURE"):
        assert key in snap
    assert snap["live_tools"] is True
    assert snap["stubbed_tools"] == ["document_finder"]
    assert snap["not_registered"] == ["news_fetch"]
    assert snap["smoke"] is False


async def test_config_snapshot_contains_no_secrets(db, test_user, tmp_path, secret_settings):
    _, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    # A secret value smuggled in through the CLI args must be redacted too.
    leaky_args = {
        "ls_project": secret_settings["LANGSMITH_API_KEY"],
        "note": f"db={secret_settings['DATABASE_URL']}",
    }
    for runner in ("retrieval", "answers"):
        snap = await common.config_snapshot(
            db, runner=runner, cli_args=leaky_args, golden_path=golden_path, manifest_path=manifest_path
        )
        dumped = json.dumps(snap)
        for value in secret_settings.values():
            assert value not in dumped
        assert snap["cli_args"]["ls_project"] == common.REDACTED
        assert snap["cli_args"]["note"] == f"db={common.REDACTED}"


async def test_config_snapshot_missing_golden_and_bad_runner(db, test_user, tmp_path):
    _, manifest_path, _ = await _snapshot_inputs(db, test_user, tmp_path)
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=tmp_path / "nope.jsonl", manifest_path=manifest_path
    )
    assert snap["golden_sha256"] is None and snap["golden_question_count"] is None
    with pytest.raises(ValueError):
        await common.config_snapshot(
            db, runner="bogus", cli_args={}, golden_path=tmp_path, manifest_path=manifest_path
        )


async def test_config_snapshot_records_ef_search_error_and_continues(db, test_user, tmp_path, monkeypatch):
    _, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    real = common._scalar_or_error

    async def broken_show(session, sql):
        if sql.startswith("SHOW"):
            sql = "SHOW no_such_extension.no_such_setting"
        return await real(session, sql)

    monkeypatch.setattr(common, "_scalar_or_error", broken_show)
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    assert str(snap["hnsw_ef_search"]).startswith("error:")
    # The failed SHOW ran in a savepoint, so the later queries still worked.
    assert snap["document_count"] == 2


def test_redact_secrets_walks_nested_values(secret_settings):
    key = secret_settings["OPENAI_API_KEY"]
    out = common.redact_secrets({"a": [f"x{key}y", ("t", key)], "b": 3, key: None})
    assert out == {"a": [f"x{common.REDACTED}y", ["t", common.REDACTED]], "b": 3, common.REDACTED: None}


def test_recorded_settings_cover_every_step():
    from app.config import STEPS, settings

    for step in STEPS:
        for name in ("MODEL", "REASONING_EFFORT", "TEMPERATURE"):
            key = f"{step.upper()}_{name}"
            assert key in common.RECORDED_SETTINGS and hasattr(settings, key)
    assert "EVALUATOR_MODEL" not in common.RECORDED_SETTINGS


async def test_config_snapshot_embedding_settings(db, test_user, tmp_path, monkeypatch, secret_settings):
    # Plan S1-6 / A22: the model id is the setting; only the base URL's host is recorded.
    monkeypatch.setattr(settings, "EMBEDDING_MODEL_ID", "openai/text-embedding-3-small")
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "https://user:pw@models.example.ai/inference?tok=1")
    monkeypatch.setattr(settings, "EMBEDDING_BATCH_SIZE", 80)
    _, manifest_path, golden_path = await _snapshot_inputs(db, test_user, tmp_path)
    snap = await common.config_snapshot(
        db, runner="retrieval", cli_args={}, golden_path=golden_path, manifest_path=manifest_path
    )
    assert snap["embedding_model"] == "openai/text-embedding-3-small"
    assert snap["embedding_base_url_host"] == "models.example.ai"
    assert snap["EMBEDDING_BATCH_SIZE"] == 80
    text = json.dumps(snap)
    assert "inference" not in text and "user:pw" not in text and "tok=1" not in text
    assert "EMBEDDING_API_KEY" in common.SECRET_SETTINGS
    assert secret_settings["EMBEDDING_API_KEY"] not in text


@pytest.mark.parametrize("url, host", [
    ("", "api.openai.com"),
    ("https://models.example.ai/inference", "models.example.ai"),
    ("http://127.0.0.1:8080/v1", "127.0.0.1"),
    ("models.example.ai/inference", "models.example.ai"),
])
def test_embedding_base_url_host(url, host):
    assert common.embedding_base_url_host(url) == host
