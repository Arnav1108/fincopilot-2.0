"""D1: the server chooses the synthesizer model; a client `model` field is ignored.

stream_chat opens app.database.AsyncSessionFactory (the DATABASE_URL database,
not the test DB), so every DB touch is replaced by fakes here. Nothing connects
to Postgres and nothing reaches OpenAI.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.auth import clerk_auth
from app.api.v1 import chat
from app.config import settings
from app.main import app


class _FakeSession:
    def __init__(self):
        result = MagicMock()
        result.scalar_one_or_none.return_value = object()  # conversation exists
        result.scalar_one.return_value = 2  # not the first user message: no auto-title task
        result.scalars.return_value.all.return_value = []  # no ready documents
        self.execute = AsyncMock(return_value=result)
        self.add = MagicMock()
        self.commit = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def captured(monkeypatch):
    """Patch every collaborator of stream_chat; return the args _stream_events received."""
    calls: list[tuple] = []

    async def _empty():
        if False:  # pragma: no cover - makes this an async generator
            yield ""

    def fake_stream_events(*args):
        calls.append(args)
        return _empty()

    user = MagicMock()
    user.id = uuid.uuid4()
    app.dependency_overrides[clerk_auth] = lambda: user
    monkeypatch.setattr(chat, "AsyncSessionFactory", _FakeSession)
    monkeypatch.setattr(chat, "_stream_events", fake_stream_events)
    monkeypatch.setattr(chat, "load_user_memories", AsyncMock(return_value={}))
    monkeypatch.setattr(chat.MemoryManager, "load_memory", AsyncMock(return_value={}))
    monkeypatch.setattr(settings, "SYNTHESIZER_MODEL", "gpt-6-luna")
    yield calls
    app.dependency_overrides.pop(clerk_auth, None)


async def _post(data: dict) -> int:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post(f"/api/v1/conversations/{uuid.uuid4()}/stream", data=data)
    return response.status_code


async def test_client_model_is_ignored_and_logged(captured):
    with patch.object(chat, "logger") as log:
        status_code = await _post({"message": "What is Apple revenue?", "model": "gpt-4o"})
    assert status_code == 200
    assert len(captured) == 1
    assert captured[0][3] == "gpt-6-luna"  # _stream_events(conversation_id, user_id, message, model, ...)
    log.debug.assert_any_call("client_model_ignored", client_model="gpt-4o", model="gpt-6-luna")


async def test_no_client_model_uses_setting_without_log(captured):
    with patch.object(chat, "logger") as log:
        status_code = await _post({"message": "What is Apple revenue?"})
    assert status_code == 200
    assert captured[0][3] == "gpt-6-luna"
    assert all(c.args[:1] != ("client_model_ignored",) for c in log.debug.call_args_list)


async def test_model_follows_the_setting(captured, monkeypatch):
    monkeypatch.setattr(settings, "SYNTHESIZER_MODEL", "gpt-5.4-mini")
    await _post({"message": "hi", "model": "gpt-4o"})
    assert captured[0][3] == "gpt-5.4-mini"


def test_chat_request_schema_has_no_model_field():
    from app.schemas.chat import ChatRequest

    assert "model" not in ChatRequest.model_fields
