"""EMBEDDING_* settings reach both embedding clients (plan S1-6, tests X11). Mocked; no call."""
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.services import retrieval
from app.tasks.ingestion import ingest_document

OVERRIDES = {
    "EMBEDDING_BASE_URL": "https://models.example.ai/inference",
    "EMBEDDING_API_KEY": "embedding-key-override",
    "EMBEDDING_MODEL_ID": "openai/text-embedding-3-small",
}


@pytest.fixture
def overrides(monkeypatch):
    for name, value in OVERRIDES.items():
        monkeypatch.setattr(settings, name, value)


@pytest.fixture
def defaults(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_BASE_URL", "")
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", "")
    monkeypatch.setattr(settings, "EMBEDDING_MODEL_ID", "text-embedding-3-small")


def _async_client():
    client = MagicMock()
    client.embeddings.create = AsyncMock(return_value=MagicMock(data=[MagicMock(embedding=[0.5] * 1536)]))
    return client


async def _query_client_call():
    client = _async_client()
    with patch("app.services.retrieval.openai.AsyncOpenAI", return_value=client) as ctor:
        assert await retrieval._embed_query("net sales") == [0.5] * 1536
    return ctor.call_args, client.embeddings.create.call_args


def _ingest_client_call():
    """Run the task body once with one chunk; return the OpenAI ctor and create() call args."""
    doc_id = str(uuid.uuid4())
    mock_doc = MagicMock(id=uuid.UUID(doc_id), user_id=uuid.uuid4(), filename="t.pdf")
    mock_db = MagicMock()
    mock_db.get.return_value = mock_doc
    page = MagicMock()
    page.extract_text.return_value = "The quick brown fox jumps over the lazy dog. " * 7
    client = MagicMock()
    client.embeddings.create.return_value = MagicMock(data=[MagicMock(embedding=[0.1] * 1536)])
    with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
         patch("app.tasks.ingestion.pypdf.PdfReader", return_value=MagicMock(pages=[page])), \
         patch("app.tasks.ingestion.openai.OpenAI", return_value=client) as ctor:
        ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", "pdf", str(uuid.uuid4())])
    return ctor.call_args, client.embeddings.create.call_args


async def test_query_embedding_defaults(defaults):
    ctor, create = await _query_client_call()
    assert ctor.kwargs == {"api_key": settings.OPENAI_API_KEY}  # no base_url: the SDK default
    assert create.kwargs["model"] == "text-embedding-3-small"


async def test_query_embedding_overrides(overrides):
    ctor, create = await _query_client_call()
    assert ctor.kwargs == {"api_key": "embedding-key-override", "base_url": "https://models.example.ai/inference"}
    assert create.kwargs["model"] == "openai/text-embedding-3-small"


def test_ingestion_embedding_defaults(defaults):
    ctor, create = _ingest_client_call()
    assert ctor.kwargs == {"api_key": settings.OPENAI_API_KEY}
    assert create.kwargs["model"] == "text-embedding-3-small"


def test_ingestion_embedding_overrides(overrides):
    ctor, create = _ingest_client_call()
    assert ctor.kwargs == {"api_key": "embedding-key-override", "base_url": "https://models.example.ai/inference"}
    assert create.kwargs["model"] == "openai/text-embedding-3-small"


def test_empty_embedding_key_falls_back_to_openai_key(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "openai-key")
    assert settings.embedding_client_kwargs()["api_key"] == "openai-key"
