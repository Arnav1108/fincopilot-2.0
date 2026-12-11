"""Test-database name guard and creation (model-migration spec D5).

Pure unit tests: asyncpg is patched, so nothing here connects to Postgres.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from evals import seed_corpus
from tests import _db

DEV_URL = "postgresql+asyncpg://u:p@localhost:5432/fincopilot"


@pytest.fixture
def dev_settings(monkeypatch):
    monkeypatch.setattr(_db.settings, "DATABASE_URL", DEV_URL)
    return _db.settings


@pytest.mark.parametrize("name", ["fincopilot_test", "fincopilot_test_mig", "fincopilot_test_p1", "fincopilot_test_a1b2"])
def test_allowed_names(dev_settings, name):
    _db.check_test_db_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "fincopilot",
        "fincopilot_mig_eval",
        "fincopilot_p1_eval",
        "fincopilot_test_MIG",
        "fincopilot_test_",
        "fincopilot_test-mig",
        "x_fincopilot_test",
        "fincopilot_test;drop",
        'fincopilot_test" ; DROP DATABASE fincopilot; --',
        "fincopilot_test\n",
        "",
        "postgres",
    ],
)
def test_refused_names(dev_settings, name):
    with pytest.raises(ValueError, match="refusing test database"):
        _db.check_test_db_name(name)


def test_refuses_the_database_in_database_url(monkeypatch):
    monkeypatch.setattr(_db.settings, "DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/fincopilot_test_mig")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        _db.check_test_db_name("fincopilot_test_mig")


def test_url_replaces_only_the_database_name(dev_settings):
    assert _db.test_database_url("fincopilot_test_mig") == "postgresql+asyncpg://u:p@localhost:5432/fincopilot_test_mig"


def test_default_name_is_unchanged():
    assert _db.DEFAULT_TEST_DATABASE_NAME == "fincopilot_test"


def test_seed_pattern_matches_test_pattern():
    assert seed_corpus.TEST_DB_NAME_RE.pattern == _db.ALLOWED.pattern


@pytest.mark.parametrize("name", ["fincopilot", "fincopilot_mig_eval", "fincopilot_test;drop"])
async def test_ensure_refuses_before_connecting(dev_settings, name):
    connect = AsyncMock()
    with patch("asyncpg.connect", connect), pytest.raises(ValueError):
        await _db.ensure_test_database(name)
    connect.assert_not_awaited()


def _fake_conn(exists):
    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=1 if exists else None)
    return conn


async def test_ensure_creates_missing_database_via_maintenance_db(dev_settings):
    conn = _fake_conn(exists=False)
    connect = AsyncMock(return_value=conn)
    with patch("asyncpg.connect", connect):
        created = await _db.ensure_test_database("fincopilot_test_mig")
    assert created is True
    assert connect.await_args.args[0] == "postgresql://u:p@localhost:5432/postgres"
    conn.fetchval.assert_awaited_once_with("SELECT 1 FROM pg_database WHERE datname = $1", "fincopilot_test_mig")
    conn.execute.assert_awaited_once_with('CREATE DATABASE "fincopilot_test_mig"')
    conn.close.assert_awaited_once()


async def test_ensure_skips_existing_database(dev_settings):
    conn = _fake_conn(exists=True)
    with patch("asyncpg.connect", AsyncMock(return_value=conn)):
        created = await _db.ensure_test_database("fincopilot_test_mig")
    assert created is False
    conn.execute.assert_not_awaited()
    conn.close.assert_awaited_once()
