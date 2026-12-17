"""The suite-wide outbound network guard (conftest.network_guard; D12, req 91e)."""
import asyncio
import socket
import sys
import urllib.request

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BLOCKED = r"network access blocked in tests \(D12\)"
win32_only = pytest.mark.skipif(sys.platform != "win32", reason="Proactor loop is win32 only")


def _run_on_suite_loop(coro):
    # conftest sets WindowsSelectorEventLoopPolicy on win32, so this is a selector loop.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _run_on_proactor(coro):
    loop = asyncio.ProactorEventLoop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _urllib():
    urllib.request.urlopen("https://example.com", timeout=5)


def _httpx_sync():
    with httpx.Client() as c:
        c.get("https://example.com")


def _httpx_async():
    async def go():
        async with httpx.AsyncClient() as c:
            await c.get("https://example.com")

    _run_on_suite_loop(go())


def _open_connection_selector():
    _run_on_suite_loop(asyncio.open_connection("1.1.1.1", 443))


def _open_connection_proactor():
    _run_on_proactor(asyncio.open_connection("1.1.1.1", 443))


def _iocp_connectex_direct():
    # open_connection is stopped by the create_connection check first; this calls
    # the ConnectEx path itself, which bypasses socket.socket.connect.
    loop = asyncio.ProactorEventLoop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        loop._proactor.connect(sock, ("1.1.1.1", 443))
    finally:
        sock.close()
        loop.close()


def _getaddrinfo():
    socket.getaddrinfo("example.com", 443)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(_urllib, id="urllib_sync"),
        pytest.param(_httpx_sync, id="httpx_sync"),
        pytest.param(_httpx_async, id="httpx_async"),
        pytest.param(_open_connection_selector, id="open_connection_selector"),
        pytest.param(_open_connection_proactor, id="open_connection_proactor", marks=win32_only),
        pytest.param(_iocp_connectex_direct, id="iocp_connectex_direct", marks=win32_only),
        pytest.param(_getaddrinfo, id="getaddrinfo"),
    ],
)
def test_network_guard_blocks_outbound(call):
    with pytest.raises(RuntimeError, match=BLOCKED):
        call()


async def test_network_guard_allows_localhost_db(db: AsyncSession):
    # The db fixture's asyncpg connection goes to fincopilot_test on localhost.
    assert (await db.execute(text("SELECT 1"))).scalar_one() == 1


@win32_only
def test_network_guard_allows_loopback_on_proactor():
    async def go():
        _, writer = await asyncio.open_connection("127.0.0.1", 5432)
        writer.close()
        await writer.wait_closed()

    _run_on_proactor(go())
