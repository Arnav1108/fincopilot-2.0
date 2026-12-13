"""pgvector version detection (plan S3-9, test X5; spec req 37, R9)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from structlog.testing import capture_logs

from app import main
from app.services import retrieval
from tests.test_retrieval_service import (  # noqa: F401  (db and test_user are fixtures)
    QUERY_EMB,
    _retrieve,
    db,
    make_chunk,
    make_conversation,
    make_document,
    test_user,
)


@pytest.fixture(autouse=True)
def fresh_detection(monkeypatch):
    """Each test starts with nothing detected and no warning logged yet."""
    monkeypatch.setattr(retrieval, "_pgvector_version", None)
    monkeypatch.setattr(retrieval, "_iterative_scan_warned", False)


def _fake_db(version: str) -> MagicMock:
    result = MagicMock()
    result.scalar_one.return_value = version
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


async def test_current_pgvector_enables_iterative_scan(db, test_user):
    with capture_logs() as logs:
        version = await retrieval.detect_pgvector(db)
    assert version >= (0, 8, 0)  # the test container runs pgvector 0.8.2
    assert [e["event"] for e in logs] == ["pgvector_version_detected"]
    assert logs[0]["iterative_scan"] is True
    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    await make_chunk(db, doc.id, test_user.id, conv.id, "revenue grew", QUERY_EMB, 0)
    _, trace = await _retrieve(db, test_user.id, conv.id, "revenue", 5, return_trace=True)
    assert trace.hnsw_iterative_scan == "strict_order" and trace.hnsw_ef_search == 100


async def test_old_pgvector_sets_ef_search_only_and_warns_once(db, test_user):
    with capture_logs() as logs:
        assert await retrieval.detect_pgvector(_fake_db("0.7.4")) == (0, 7, 4)
        await retrieval.detect_pgvector(_fake_db("0.7.4"))
        assert await retrieval._iterative_scan_available(db) is False  # cached: no new read
    warnings = [e for e in logs if e["event"] == "hnsw_iterative_scan_unavailable"]
    assert len(warnings) == 1 and warnings[0]["log_level"] == "warning"
    assert [e["event"] for e in logs].count("pgvector_version_detected") == 2

    conv = await make_conversation(db, test_user.id)
    doc = await make_document(db, test_user.id, conv.id)
    await make_chunk(db, doc.id, test_user.id, conv.id, "revenue grew", QUERY_EMB, 0)
    with patch.object(retrieval, "_prelude_statement", wraps=retrieval._prelude_statement) as prelude:
        _, trace = await _retrieve(db, test_user.id, conv.id, "revenue", 5, return_trace=True)
    assert prelude.call_args.kwargs["iterative_scan"] is False
    assert trace.hnsw_iterative_scan is None and trace.hnsw_ef_search == 100


async def test_missing_extension_counts_as_unavailable():
    with capture_logs() as logs:
        assert await retrieval.detect_pgvector(_fake_db("0")) == (0,)
    assert any(e["event"] == "hnsw_iterative_scan_unavailable" for e in logs)


async def _run_lifespan(monkeypatch):
    for name in ("OPENAI_API_KEY", "CLERK_SECRET_KEY", "CLERK_JWKS_URL"):
        monkeypatch.setattr(main.settings, name, f"dummy-{name}")
    with patch("app.main.setup_logging"):
        async with main.lifespan(FastAPI()):
            pass


async def test_lifespan_detects_pgvector(monkeypatch):
    # ASGITransport skips the lifespan, so it is driven directly.
    detect = AsyncMock(return_value=(0, 8, 2))
    with patch("app.services.retrieval.detect_pgvector", detect):
        await _run_lifespan(monkeypatch)
    detect.assert_awaited_once()


async def test_lifespan_survives_a_failed_detection(monkeypatch):
    detect = AsyncMock(side_effect=OSError("db down"))
    with patch("app.services.retrieval.detect_pgvector", detect), capture_logs() as logs:
        await _run_lifespan(monkeypatch)
    assert {"event": "pgvector_detection_failed", "error": "OSError", "log_level": "warning"} in logs
    assert retrieval._pgvector_version is None  # the first retrieve detects it lazily
