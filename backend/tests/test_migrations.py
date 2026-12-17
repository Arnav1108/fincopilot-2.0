"""Alembic round trip for 0012 on a scratch database (spec D7, reqs 65-68, R8; plan S2-1).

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
    for bad in ("fincopilot", "fincopilot_test", "fincopilot_p1_eval", "fincopilot_migtest_0123ABCD",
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

        out = _alembic(scratch_url, "upgrade", "head")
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

        _alembic(scratch_url, "upgrade", "head")
        conn = await asyncpg.connect(_dsn(scratch_url))
        try:
            assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0012"
            columns, index = await _columns_and_index(conn)
            assert {"ticker", "form_type"} <= columns and len(index) == 1
        finally:
            await conn.close()
    finally:
        await _admin_execute(f'DROP DATABASE IF EXISTS "{_checked_name(name)}" WITH (FORCE)')
