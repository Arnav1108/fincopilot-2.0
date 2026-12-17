"""Alembic round trips for 0012 and 0013 on a scratch database (retrieval-v2 spec D7,
reqs 65-68, R8; ingestion-v2 spec reqs 30-34, plan S1-1).

Creates ``fincopilot_migtest_<8 hex>`` on the test server and runs Alembic as a
subprocess with ``DATABASE_URL`` set explicitly to it (``alembic/env.py`` reads only
that variable and otherwise falls back to the dev DB ``fincopilot``):
``upgrade 0011`` -> insert documents and chunks -> ``upgrade head`` (backfill and index
checked) -> ``downgrade 0011`` (columns and index gone) -> ``upgrade head`` -> drop the
database in ``finally``. Any database name that does not match the scratch pattern is
refused before it reaches Alembic or a DROP. Without ``CREATEDB`` the test is skipped
(R8); the S2 gate is then a recorded manual round trip.
"""
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import asyncpg
import pytest

from app.config import settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRATCH_DB_RE = re.compile(r"^fincopilot_migtest_[0-9a-f]{8}$")
INDEX_NAME = "ix_document_chunks_conv_ticker_form"


def _server_base() -> str:
    """``postgresql+asyncpg://user:pw@host:port`` of the test server (no database name)."""
    base, _ = settings.DATABASE_URL.rsplit("/", 1)
    return base


def _checked_name(url_or_name: str) -> str:
    """The database name, or RuntimeError unless it is a scratch name. Nothing else passes."""
    name = url_or_name.rsplit("/", 1)[-1]
    if not SCRATCH_DB_RE.fullmatch(name):
        raise RuntimeError(f"refusing database {name!r}: not a scratch name ({SCRATCH_DB_RE.pattern})")
    return name


def _dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+asyncpg://", "postgresql://", 1)


def _alembic(scratch_url: str, *args: str) -> str:
    """Run ``alembic <args>`` against the scratch database only; return its output."""
    _checked_name(scratch_url)
    env = {**os.environ, "DATABASE_URL": scratch_url}  # explicit: env.py must never fall back
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=600,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, f"alembic {' '.join(args)} failed:\n{output}"
    return output


async def _admin_execute(sql: str) -> None:
    conn = await asyncpg.connect(_dsn(f"{_server_base()}/postgres"))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def _columns_and_index(conn) -> tuple[set[str], list[tuple[str, bool]]]:
    columns = {r["column_name"] for r in await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'document_chunks'"
    )}
    index = [(r["indexdef"], r["indisvalid"]) for r in await conn.fetch(
        "SELECT i.indexdef, x.indisvalid FROM pg_indexes i "
        "JOIN pg_class c ON c.relname = i.indexname JOIN pg_index x ON x.indexrelid = c.oid "
        "WHERE i.tablename = 'document_chunks' AND i.indexname = $1", INDEX_NAME,
    )]
    return columns, index


def test_scratch_name_guard():
    assert _checked_name(f"{_server_base()}/fincopilot_migtest_0123abcd") == "fincopilot_migtest_0123abcd"
    for bad in ("fincopilot", "fincopilot_test", "fincopilot_p1_eval", "fincopilot_p2_eval",
                "fincopilot_test_p2", "fincopilot_migtest_0123ABCD",
                "fincopilot_migtest_0123abc", "fincopilot_migtest_0123abcde", "x_fincopilot_migtest_0123abcd"):
        with pytest.raises(RuntimeError, match="refusing database"):
            _checked_name(f"{_server_base()}/{bad}")


async def test_0012_round_trip():
    name = _checked_name(f"fincopilot_migtest_{uuid.uuid4().hex[:8]}")
    scratch_url = f"{_server_base()}/{name}"
    try:
        await _admin_execute(f'CREATE DATABASE "{name}"')
    except asyncpg.InsufficientPrivilegeError:
        pytest.skip("the test role lacks CREATEDB (spec R8): record a manual round trip as the S2 gate")
    try:
        _alembic(scratch_url, "upgrade", "0011")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            user_id = await conn.fetchval("INSERT INTO users (clerk_user_id) VALUES ('migtest') RETURNING id")
            conv_id = await conn.fetchval("INSERT INTO conversations (user_id) VALUES ($1) RETURNING id", user_id)
            docs = {}
            # A32: empty, space-only, tab-only and newline-only tickers must all end up NULL.
            for key, doc_type, ticker in (
                ("aapl", "10-K", " aapl "), ("none", "other", None),
                ("empty", "10-Q", ""), ("blank", "transcript", "   "),
                ("tab", "presentation", "\t\t"), ("newline", "research_note", "\r\n"),
            ):
                docs[key] = await conn.fetchval(
                    "INSERT INTO documents (user_id, conversation_id, filename, doc_type, ticker, status) "
                    "VALUES ($1, $2, $3, $4::document_type, $5, 'ready') RETURNING id",
                    user_id, conv_id, f"{key}.htm", doc_type, ticker,
                )
                for i in range(2):
                    await conn.execute(
                        "INSERT INTO document_chunks (document_id, user_id, conversation_id, chunk_index, content) "
                        "VALUES ($1, $2, $3, $4, 'text')", docs[key], user_id, conv_id, i,
                    )
        finally:
            await conn.close()

        # Pinned to 0012 (not head) since 0013 exists (ingestion-v2 plan S1-1).
        out = _alembic(scratch_url, "upgrade", "0012")
        assert "0012 backfill: 6 documents, 12 chunk rows updated" in out
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            rows = await conn.fetch("SELECT document_id, ticker, form_type::text AS form_type FROM document_chunks")
            assert {(r["document_id"], r["ticker"], r["form_type"]) for r in rows} == {
                (docs["aapl"], "AAPL", "10-K"), (docs["none"], None, "other"),
                (docs["empty"], None, "10-Q"), (docs["blank"], None, "transcript"),
                (docs["tab"], None, "presentation"), (docs["newline"], None, "research_note"),
            }
            columns, index = await _columns_and_index(conn)
            assert {"ticker", "form_type"} <= columns
            assert len(index) == 1 and index[0][1] is True  # built and valid
            assert "(conversation_id, ticker, form_type)" in index[0][0]
        finally:
            await conn.close()

        _alembic(scratch_url, "downgrade", "0011")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            columns, index = await _columns_and_index(conn)
            assert not {"ticker", "form_type"} & columns and index == []
            assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0011"
        finally:
            await conn.close()

        _alembic(scratch_url, "upgrade", "0012")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0012"
            columns, index = await _columns_and_index(conn)
            assert {"ticker", "form_type"} <= columns and len(index) == 1
        finally:
            await conn.close()
    finally:
        await _admin_execute(f'DROP DATABASE IF EXISTS "{_checked_name(name)}" WITH (FORCE)')


# â”€â”€ 0013 (ingestion v2 spec reqs 30-34, plan S1-1, A3) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

CHUNK_COLUMNS_0013 = {
    # name: (data_type, is_nullable, column_default)
    "chunker_version": ("smallint", "NO", "1"),
    "chunk_type": ("text", "NO", "'text'::text"),
    "section": ("text", "YES", None),
    "fiscal_year": ("smallint", "YES", None),
    "fiscal_period": ("text", "YES", None),
    "context_header": ("text", "YES", None),
}
DOCUMENT_COLUMNS_0013 = {
    "fiscal_year": ("smallint", "YES", None),
    "fiscal_period": ("text", "YES", None),
    "period_end": ("date", "YES", None),
    "chunker_version": ("smallint", "NO", "1"),
}
SOURCE_COLUMNS_0013 = {
    "document_id": ("uuid", "NO", None),
    "content": ("bytea", "NO", None),
    "size_bytes": ("integer", "NO", None),
    "sha256": ("text", "NO", None),
    "created_at": ("timestamp with time zone", "NO", "now()"),
}
FISCAL_INDEX = "ix_document_chunks_conv_fiscal"


def _alembic_fails(scratch_url: str, *args: str) -> str:
    """Run ``alembic <args>`` on the scratch database, expecting a non-zero exit; return its output."""
    _checked_name(scratch_url)
    env = {**os.environ, "DATABASE_URL": scratch_url}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode != 0, f"alembic {' '.join(args)} unexpectedly succeeded"
    return proc.stdout + proc.stderr


async def _columns(conn, table: str) -> dict[str, tuple]:
    return {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in await conn.fetch(
        "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1", table,
    )}


async def _fiscal_index(conn) -> list[tuple[str, bool]]:
    return [(r["indexdef"], r["indisvalid"]) for r in await conn.fetch(
        "SELECT i.indexdef, x.indisvalid FROM pg_indexes i "
        "JOIN pg_class c ON c.relname = i.indexname JOIN pg_index x ON x.indexrelid = c.oid "
        "WHERE i.tablename = 'document_chunks' AND i.indexname = $1", FISCAL_INDEX,
    )]


async def _relfilenodes(conn) -> dict[str, int]:
    return {r["relname"]: r["relfilenode"] for r in await conn.fetch(
        "SELECT relname, relfilenode FROM pg_class WHERE relname IN ('documents', 'document_chunks')"
    )}


async def _assert_0013_absent(conn) -> None:
    assert not set(CHUNK_COLUMNS_0013) & set(await _columns(conn, "document_chunks"))
    assert not set(DOCUMENT_COLUMNS_0013) & set(await _columns(conn, "documents"))
    assert await _columns(conn, "document_sources") == {}
    assert await _fiscal_index(conn) == []
    assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0012"


async def _assert_0013_present(conn) -> None:
    chunk_cols = await _columns(conn, "document_chunks")
    assert {k: chunk_cols.get(k) for k in CHUNK_COLUMNS_0013} == CHUNK_COLUMNS_0013
    doc_cols = await _columns(conn, "documents")
    assert {k: doc_cols.get(k) for k in DOCUMENT_COLUMNS_0013} == DOCUMENT_COLUMNS_0013
    assert await _columns(conn, "document_sources") == SOURCE_COLUMNS_0013
    index = await _fiscal_index(conn)
    assert len(index) == 1 and index[0][1] is True  # built and valid
    assert "(conversation_id, fiscal_year)" in index[0][0]
    assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0013"


async def test_0013_round_trip():
    name = _checked_name(f"fincopilot_migtest_{uuid.uuid4().hex[:8]}")
    scratch_url = f"{_server_base()}/{name}"
    try:
        await _admin_execute(f'CREATE DATABASE "{name}"')
    except asyncpg.InsufficientPrivilegeError:
        pytest.skip("the test role lacks CREATEDB: record a manual round trip as the S1-1 gate")
    try:
        # (1) upgrade 0012; 2 documents, 4 chunks.
        _alembic(scratch_url, "upgrade", "0012")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            user_id = await conn.fetchval("INSERT INTO users (clerk_user_id) VALUES ('migtest') RETURNING id")
            conv_id = await conn.fetchval("INSERT INTO conversations (user_id) VALUES ($1) RETURNING id", user_id)
            doc_ids = []
            for key in ("a", "b"):
                doc_id = await conn.fetchval(
                    "INSERT INTO documents (user_id, conversation_id, filename, doc_type, status) "
                    "VALUES ($1, $2, $3, '10-K'::document_type, 'ready') RETURNING id",
                    user_id, conv_id, f"{key}.htm",
                )
                doc_ids.append(doc_id)
                for i in range(2):
                    await conn.execute(
                        "INSERT INTO document_chunks (document_id, user_id, conversation_id, chunk_index, content) "
                        "VALUES ($1, $2, $3, $4, 'text')", doc_id, user_id, conv_id, i,
                    )
            before = await _relfilenodes(conn)
        finally:
            await conn.close()

        # (2) upgrade head: columns, table, index; existing rows read the defaults; no rewrite.
        _alembic(scratch_url, "upgrade", "head")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            await _assert_0013_present(conn)
            rows = await conn.fetch(
                "SELECT chunker_version, chunk_type, section, fiscal_year, fiscal_period, context_header "
                "FROM document_chunks"
            )
            assert len(rows) == 4 and {tuple(r) for r in rows} == {(1, "text", None, None, None, None)}
            docs = await conn.fetch("SELECT fiscal_year, fiscal_period, period_end, chunker_version FROM documents")
            assert len(docs) == 2 and {tuple(r) for r in docs} == {(None, None, None, 1)}
            assert await _relfilenodes(conn) == before
        finally:
            await conn.close()

        # (3) downgrade 0012 removes everything and keeps the rows; upgrade head again.
        _alembic(scratch_url, "downgrade", "0012")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            await _assert_0013_absent(conn)
            assert await conn.fetchval("SELECT count(*) FROM documents") == 2
            assert await conn.fetchval("SELECT count(*) FROM document_chunks") == 4
        finally:
            await conn.close()
        _alembic(scratch_url, "upgrade", "head")

        # (4) refusal: a v2 chunk, then a retained source, each block the downgrade.
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            await conn.execute(
                "UPDATE document_chunks SET chunker_version = 2 WHERE document_id = $1 AND chunk_index = 0",
                doc_ids[0],
            )
        finally:
            await conn.close()
        out = _alembic_fails(scratch_url, "downgrade", "0012")
        assert "0013 downgrade refused: 1 document_chunks rows and 0 documents rows" in out
        assert "document_sources holds 0 rows" in out
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            await _assert_0013_present(conn)  # the failed downgrade changed nothing
            await conn.execute("UPDATE document_chunks SET chunker_version = 1")
            await conn.execute(
                "INSERT INTO document_sources (document_id, content, size_bytes, sha256) "
                "VALUES ($1, $2, 3, 'abc')", doc_ids[1], b"raw",
            )
        finally:
            await conn.close()
        out = _alembic_fails(scratch_url, "downgrade", "0012")
        assert "0 document_chunks rows and 0 documents rows" in out and "document_sources holds 1 rows" in out
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            await _assert_0013_present(conn)
            await conn.execute("DELETE FROM document_sources")
        finally:
            await conn.close()
        _alembic(scratch_url, "downgrade", "0012")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            await _assert_0013_absent(conn)
        finally:
            await conn.close()

        # (5) one head, 0013.
        heads = [line for line in _alembic(scratch_url, "heads").splitlines() if "(head)" in line]
        assert len(heads) == 1 and heads[0].startswith("0013 ")
    finally:
        await _admin_execute(f'DROP DATABASE IF EXISTS "{_checked_name(name)}" WITH (FORCE)')
