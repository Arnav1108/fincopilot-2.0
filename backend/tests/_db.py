"""Test-database name, URL and creation (model-migration spec D5).

The test suite drops the ``public`` schema of its database, so two worktrees must
never share one. ``TEST_DATABASE_NAME`` picks a per-worktree database (default
``fincopilot_test``). Only names matching ``ALLOWED`` are accepted, and the name
is checked before any connection, DROP or CREATE.
"""
from __future__ import annotations

import os
import re

from sqlalchemy.engine import make_url

from app.config import settings

ALLOWED = re.compile(r"^fincopilot_test(_[a-z0-9]+)?$")
DEFAULT_TEST_DATABASE_NAME = "fincopilot_test"

TEST_DATABASE_NAME = os.environ.get("TEST_DATABASE_NAME", DEFAULT_TEST_DATABASE_NAME)


def check_test_db_name(name: str) -> None:
    """Raise ValueError unless *name* is an allowed test-database name."""
    if not isinstance(name, str) or not ALLOWED.fullmatch(name):
        raise ValueError(
            f"refusing test database {name!r}: TEST_DATABASE_NAME must match {ALLOWED.pattern}"
        )
    if name == make_url(settings.DATABASE_URL).database:
        raise ValueError(f"refusing test database {name!r}: it is the database in DATABASE_URL")


def test_database_url(name: str) -> str:
    """DATABASE_URL with its last path segment (the database name) replaced by *name*."""
    base, _ = settings.DATABASE_URL.rsplit("/", 1)
    return f"{base}/{name}"


TEST_DATABASE_URL = test_database_url(TEST_DATABASE_NAME)


async def ensure_test_database(name: str = TEST_DATABASE_NAME) -> bool:
    """Create the test database through the ``postgres`` maintenance DB if it is missing.

    The name is validated first, so nothing connects for a refused name.
    Returns True when the database was created.
    """
    check_test_db_name(name)
    import asyncpg

    maintenance = make_url(settings.DATABASE_URL).set(drivername="postgresql", database="postgres")
    conn = await asyncpg.connect(maintenance.render_as_string(hide_password=False))
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if exists:
            return False
        # Safe to quote: the name was just checked against ALLOWED.
        await conn.execute(f'CREATE DATABASE "{name}"')
        return True
    finally:
        await conn.close()
