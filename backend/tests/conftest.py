# Offline test suite (D12, req 91e). Set before any `app` import so settings
# never pick up real keys from .env (env vars beat .env in pydantic-settings).
import os

os.environ["OPENAI_API_KEY"] = "sk-dummy-offline"
os.environ["VOYAGE_API_KEY"] = "dummy-voyage"
os.environ["COHERE_API_KEY"] = "dummy-cohere"
os.environ["LANGCHAIN_TRACING_V2"] = "false"

import asyncio
import ipaddress
import socket
import sys
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from sqlalchemy.pool import NullPool

from app.api.auth import clerk_auth
from app.database import Base, get_db
from app.main import app
from app.models.user import User
from tests._db import TEST_DATABASE_NAME, TEST_DATABASE_URL, check_test_db_name, ensure_test_database

# asyncpg has known issues with Windows ProactorEventLoop; SelectorEventLoop works.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Per-worktree test DB (model-migration spec D5): TEST_DATABASE_NAME, default
# fincopilot_test. The name is checked here, before any engine is built, and again
# in ensure_test_database() before any CREATE; the schema DROP below never runs
# against a refused name.
try:
    check_test_db_name(TEST_DATABASE_NAME)
except ValueError as exc:
    pytest.exit(str(exc), returncode=2)

# NullPool: never reuse connections across tests — eliminates "Future attached to
# a different loop" errors that arise when asyncpg protocol Futures from the session
# loop are reused by function-scoped fixture setups in a different loop context.
_engine = create_async_engine(TEST_DATABASE_URL, echo=False, poolclass=NullPool)
_TestSession = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)


# ── Outbound network guard (D12, req 91e) ──────────────────────────────────
# Allows loopback (127.0.0.0/8, ::1, "localhost") and AF_UNIX only. Anything
# else raises RuntimeError("network access blocked in tests (D12): <host>") (req 91e). Wraps every
# connect and resolve path, including asyncio's and Windows Proactor's ConnectEx,
# which bypasses socket.socket.connect.

def _host_allowed(host) -> bool:
    if host is None:
        return True
    if isinstance(host, (bytes, bytearray)):
        host = host.decode("ascii", "replace")
    host = str(host).strip().lower()
    if host in ("", "localhost"):
        return True
    host = host.removeprefix("[").removesuffix("]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_address(address, family=None) -> None:
    if family is not None and family == getattr(socket, "AF_UNIX", None):
        return
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return
    host = address[0] if isinstance(address, tuple) and address else address
    if not _host_allowed(host):
        raise RuntimeError(f"network access blocked in tests (D12): {host}")


def _install_network_guard():
    """Patch the connect/resolve paths; return a function that restores them."""
    from asyncio import base_events, proactor_events, selector_events

    _absent = object()
    saved: list[tuple[object, str, object]] = []

    def patch_attr(owner, name, value):
        # vars(): an inherited attribute (socket.socket.connect lives on
        # _socket.socket) is restored by deleting the override, not copying it in.
        saved.append((owner, name, vars(owner).get(name, _absent)))
        setattr(owner, name, value)

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_getaddrinfo = socket.getaddrinfo
    orig_create_connection = base_events.BaseEventLoop.create_connection

    def connect(self, address):
        _check_address(address, self.family)
        return orig_connect(self, address)

    def connect_ex(self, address):
        _check_address(address, self.family)
        return orig_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if not _host_allowed(host):
            raise RuntimeError(f"network access blocked in tests (D12): {host}")
        return orig_getaddrinfo(host, *args, **kwargs)

    async def create_connection(self, protocol_factory, host=None, port=None, *args, **kwargs):
        if not _host_allowed(host):
            raise RuntimeError(f"network access blocked in tests (D12): {host}")
        return await orig_create_connection(self, protocol_factory, host, port, *args, **kwargs)

    def wrap_sock_connect(cls):
        orig = cls.__dict__.get("sock_connect")
        if orig is None:
            return

        async def sock_connect(self, sock, address):
            _check_address(address, getattr(sock, "family", None))
            return await orig(self, sock, address)

        patch_attr(cls, "sock_connect", sock_connect)

    patch_attr(socket.socket, "connect", connect)
    patch_attr(socket.socket, "connect_ex", connect_ex)
    # loop.getaddrinfo looks up socket.getaddrinfo at call time, so this also
    # covers asyncio, anyio, httpx and asyncpg resolution.
    patch_attr(socket, "getaddrinfo", getaddrinfo)
    patch_attr(base_events.BaseEventLoop, "create_connection", create_connection)
    for cls in (
        base_events.BaseEventLoop,
        selector_events.BaseSelectorEventLoop,
        proactor_events.BaseProactorEventLoop,
    ):
        wrap_sock_connect(cls)

    if sys.platform == "win32":
        from asyncio import windows_events

        orig_iocp_connect = windows_events.IocpProactor.connect

        def iocp_connect(self, conn, address):
            _check_address(address, getattr(conn, "family", None))
            return orig_iocp_connect(self, conn, address)

        patch_attr(windows_events.IocpProactor, "connect", iocp_connect)
        wrap_sock_connect(windows_events.ProactorEventLoop)

    def restore():
        for owner, name, value in reversed(saved):
            if value is _absent:
                delattr(owner, name)
            else:
                setattr(owner, name, value)

    return restore


@pytest.fixture(scope="session", autouse=True)
def network_guard():
    restore = _install_network_guard()
    yield
    restore()


# ── Session-level table setup ──────────────────────────────────────────────

@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def setup_test_db(network_guard):
    await ensure_test_database(TEST_DATABASE_NAME)
    async with _engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.execute(text("CREATE TYPE message_role AS ENUM ('user', 'assistant')"))
        await conn.execute(text(
            "CREATE TYPE document_type AS ENUM "
            "('10-K', '10-Q', 'transcript', 'presentation', 'research_note', 'other')"
        ))
        await conn.execute(text(
            "CREATE TYPE document_status AS ENUM ('pending', 'processing', 'ready', 'failed')"
        ))
        await conn.execute(text(
            "CREATE TYPE investment_style_enum AS ENUM ('growth', 'value', 'blend')"
        ))
        await conn.execute(text(
            "CREATE TYPE output_format_enum AS ENUM ('concise', 'detailed', 'bullet_points')"
        ))
        await conn.run_sync(Base.metadata.create_all)
    yield
    await _engine.dispose()


# ── Per-test DB session (fixture setup / direct assertions only) ───────────

@pytest.fixture
async def db():
    async with _TestSession() as session:
        yield session


# ── User fixtures ──────────────────────────────────────────────────────────
# Use statement-level DELETE so SQLAlchemy doesn't try to null-out the FK in
# conversations (the ORM relationship has no passive_deletes). The DB-level
# ON DELETE CASCADE handles the child rows.

@pytest.fixture
async def test_user(db: AsyncSession):
    user = User(clerk_user_id=f"test_{uuid.uuid4()}")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    await db.commit()
    yield user
    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()


@pytest.fixture
async def test_user_2(db: AsyncSession):
    user = User(clerk_user_id=f"test_{uuid.uuid4()}")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    await db.commit()
    yield user
    await db.execute(delete(User).where(User.id == user.id))
    await db.commit()


# ── HTTP client fixtures ───────────────────────────────────────────────────
# _db() yields a FRESH session per request so the route handler has its own
# connection — avoids concurrent asyncpg access from BaseHTTPMiddleware tasks.

@pytest.fixture
async def client(test_user: User):
    async def _auth():
        return test_user

    async def _db():
        async with _TestSession() as session:
            yield session

    app.dependency_overrides[clerk_auth] = _auth
    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def other_client(test_user_2: User):
    async def _auth():
        return test_user_2

    async def _db():
        async with _TestSession() as session:
            yield session

    app.dependency_overrides[clerk_auth] = _auth
    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def anon_client():
    """No auth override — clerk_auth runs for real, returning 401."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
