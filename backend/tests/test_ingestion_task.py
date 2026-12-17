import json
import os
import tempfile
import uuid
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest
import tiktoken
from celery.exceptions import Retry

from app.models.document import DocumentStatus, DocumentType
from app.tasks.ingestion import _build_chunks, _parse_html, ingest_document
from tests._sync_db import delete_user, make_document, sync_session_factory
from tests.fixtures import _record_ingestion_v1 as _record

# ingest_document(document_id, file_path, file_type, conversation_id)
_FILE_TYPE = "pdf"
_CONVERSATION_ID = str(uuid.uuid4())


def _make_text(n_tokens: int) -> str:
    """Return a string that encodes to exactly n_tokens with cl100k_base."""
    enc = tiktoken.get_encoding("cl100k_base")
    base = "The quick brown fox jumps over the lazy dog. "
    base_tokens = enc.encode(base)
    repeats = (n_tokens // len(base_tokens)) + 1
    full_tokens = enc.encode(base * repeats)[:n_tokens]
    return enc.decode(full_tokens)


# ── Chunking unit tests ───────────────────────────────────────────────────────

class TestChunking:
    def test_chunk_count(self):
        text = _make_text(2000)
        # 0→799, 700→1499, 1400→1999: three windows
        assert len(_build_chunks(text, [(0, text)])) == 3

    def test_chunk_max_tokens(self):
        enc = tiktoken.get_encoding("cl100k_base")
        text = _make_text(3000)
        for chunk in _build_chunks(text, [(0, text)]):
            assert len(enc.encode(chunk["content"])) <= 800

    def test_chunk_overlap(self):
        enc = tiktoken.get_encoding("cl100k_base")
        text = _make_text(2000)
        chunks = _build_chunks(text, [(0, text)])
        assert len(chunks) >= 2
        # Chunk 1 starts at token 700 (= 800 − 100 overlap)
        all_tokens = enc.encode(text)
        expected = enc.decode(all_tokens[700:1500])
        assert chunks[1]["content"] == expected

    def test_short_text_rejected(self):
        # Empty text → 0 tokens → while loop never runs → []
        assert _build_chunks("", [(0, "")]) == []


# ── v1 parity (ingestion-v2 plan S0-1, spec req 3) ────────────────────────────

class TestV1Parity:
    @pytest.mark.parametrize("kind", ["html", "pdf"])
    def test_v1_output_unchanged(self, kind):
        # The fixture was recorded on the unmodified v1 code; with default settings
        # the stored content, page_numbers and embedding batches must stay identical.
        expected = json.loads(_record.FIXTURE_PATH.read_text(encoding="utf-8"))
        assert expected["embedding_batch_size"] == _record.EMBEDDING_BATCH_SIZE
        got = _record.capture_v1(kind)
        assert got["embedding_inputs_equal_content"] is True
        assert len(got["chunks"]) == len(expected[kind]["chunks"])
        assert got["chunks"] == expected[kind]["chunks"]
        assert got["embedding_batches"] == expected[kind]["embedding_batches"]

    def test_v1_still_duplicates_nested_text(self, tmp_path):
        # F5 is preserved in v1 (D-P2-1): the marker <p> sits inside four <div>s, and
        # find_all emits it once for itself and once per ancestor: 5 copies.
        path = tmp_path / "nested.html"
        path.write_bytes(_record.synthetic_html())
        (_, text), = _parse_html(str(path))
        assert text.count(_record.NESTED_MARKER) == 5
        fixture = json.loads(_record.FIXTURE_PATH.read_text(encoding="utf-8"))
        joined = " ".join(c["content"] for c in fixture["html"]["chunks"])
        assert joined.count(_record.NESTED_MARKER) >= 5


# ── Ingestion task unit tests ─────────────────────────────────────────────────

class TestIngestDocument:
    # ── helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _mock_db(doc_id: str) -> tuple[MagicMock, MagicMock]:
        mock_doc = MagicMock()
        mock_doc.id = uuid.UUID(doc_id)
        mock_doc.user_id = uuid.uuid4()
        mock_doc.filename = "test.pdf"
        mock_db = MagicMock()
        mock_db.get.return_value = mock_doc
        return mock_db, mock_doc

    @staticmethod
    def _mock_reader(page_text: str, n_pages: int = 3) -> MagicMock:
        mock_page = MagicMock()
        mock_page.extract_text.return_value = page_text
        mock_reader = MagicMock()
        mock_reader.pages = [mock_page] * n_pages
        return mock_reader

    @staticmethod
    def _mock_openai(embedding: list[float]) -> MagicMock:
        mock_response = MagicMock()
        mock_response.data = [MagicMock(embedding=embedding)] * 20
        mock_client = MagicMock()
        mock_client.embeddings.create.return_value = mock_response
        return MagicMock(return_value=mock_client)

    @staticmethod
    def _failing_openai() -> MagicMock:
        """OpenAI client whose embeddings call raises a retryable APIError (no network)."""
        mock_client = MagicMock()
        mock_client.embeddings.create.side_effect = openai.APIError(
            "upstream error", request=httpx.Request("POST", "https://api.openai.com/v1/embeddings"), body=None
        )
        return MagicMock(return_value=mock_client)

    @staticmethod
    def _tmp_pdf() -> str:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as f:
            f.write(b"%PDF-1.4 test")
            return f.name

    # ── tests ─────────────────────────────────────────────────────────────────

    def test_happy_path(self):
        doc_id = str(uuid.uuid4())
        page_text = "The quick brown fox jumps over the lazy dog. " * 7
        mock_db, mock_doc = self._mock_db(doc_id)

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader(page_text)), \
             patch("app.tasks.ingestion.openai.OpenAI", self._mock_openai([0.1] * 1536)):
            ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", _FILE_TYPE, _CONVERSATION_ID])

        mock_db.add_all.assert_called_once()
        assert mock_doc.status == DocumentStatus.ready
        assert mock_doc.chunk_count > 0

    def test_no_extractable_text(self):
        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = self._mock_db(doc_id)

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader("")):
            ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", _FILE_TYPE, _CONVERSATION_ID])

        mock_db.add_all.assert_not_called()
        assert mock_doc.status == DocumentStatus.failed

    def test_tmp_file_deleted(self):
        doc_id = str(uuid.uuid4())
        page_text = "The quick brown fox jumps over the lazy dog. " * 7
        mock_db, _ = self._mock_db(doc_id)

        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as f:
            f.write(b"%PDF-1.4 test")
            file_path = f.name

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader(page_text)), \
             patch("app.tasks.ingestion.openai.OpenAI", self._mock_openai([0.1] * 1536)):
            ingest_document.apply(args=[doc_id, file_path, _FILE_TYPE, _CONVERSATION_ID])

        assert not os.path.exists(file_path)

    def test_tmp_file_deleted_on_failure(self):
        doc_id = str(uuid.uuid4())
        mock_db, _ = self._mock_db(doc_id)

        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as f:
            f.write(b"%PDF-1.4 test")
            file_path = f.name

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", side_effect=Exception("corrupt pdf")):
            ingest_document.apply(args=[doc_id, file_path, _FILE_TYPE, _CONVERSATION_ID])

        assert not os.path.exists(file_path)

    def test_tmp_file_kept_when_retrying(self):
        doc_id = str(uuid.uuid4())
        page_text = "The quick brown fox jumps over the lazy dog. " * 7
        mock_db, _ = self._mock_db(doc_id)
        file_path = self._tmp_pdf()

        try:
            # A bare Retry (no signature) stops apply() from running the retry
            # eagerly, so only the first attempt (retries=0 < max_retries) runs.
            with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
                 patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader(page_text)), \
                 patch("app.tasks.ingestion.openai.OpenAI", self._failing_openai()), \
                 patch.object(ingest_document, "retry", side_effect=Retry("retrying", None)) as mock_retry:
                result = ingest_document.apply(args=[doc_id, file_path, _FILE_TYPE, _CONVERSATION_ID])

            mock_retry.assert_called_once()
            assert result.state == "RETRY"
            assert os.path.exists(file_path)
        finally:
            if os.path.exists(file_path):
                os.remove(file_path)

    def test_tmp_file_deleted_on_final_retry(self):
        doc_id = str(uuid.uuid4())
        page_text = "The quick brown fox jumps over the lazy dog. " * 7
        mock_db, mock_doc = self._mock_db(doc_id)
        file_path = self._tmp_pdf()

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader(page_text)), \
             patch("app.tasks.ingestion.openai.OpenAI", self._failing_openai()):
            ingest_document.apply(
                args=[doc_id, file_path, _FILE_TYPE, _CONVERSATION_ID],
                retries=ingest_document.max_retries,
            )

        assert mock_doc.status == DocumentStatus.failed
        assert not os.path.exists(file_path)

    def test_embedding_batch_size_setting(self, monkeypatch):
        # Plan S1-6 (X11): 450 chunks in batches of EMBEDDING_BATCH_SIZE=80 -> 6 calls.
        from app.config import settings

        monkeypatch.setattr(settings, "EMBEDDING_BATCH_SIZE", 80)
        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = self._mock_db(doc_id)
        chunks = [{"chunk_index": i, "content": f"chunk {i}", "page_numbers": [0]} for i in range(450)]
        client = MagicMock()
        client.embeddings.create.side_effect = lambda model, input: MagicMock(  # noqa: A006
            data=[MagicMock(embedding=[0.1] * 1536) for _ in input]
        )
        page_text = "The quick brown fox jumps over the lazy dog. " * 7

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader(page_text)), \
             patch("app.tasks.ingestion._build_chunks", return_value=chunks), \
             patch("app.tasks.ingestion.time.sleep"), \
             patch("app.tasks.ingestion.openai.OpenAI", return_value=client):
            ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", _FILE_TYPE, _CONVERSATION_ID])

        sizes = [len(call.kwargs["input"]) for call in client.embeddings.create.call_args_list]
        assert sizes == [80, 80, 80, 80, 80, 50]
        assert mock_doc.status == DocumentStatus.ready and mock_doc.chunk_count == 450

    @pytest.mark.parametrize("doc_ticker, chunk_ticker", [
        (" aapl ", "AAPL"), ("MSFT", "MSFT"), ("", None), ("   ", None), (None, None),
    ])
    def test_ingestion_writes_filter_columns(self, doc_ticker, chunk_ticker):
        # Req 70 / plan A32: every chunk copies the stripped, upper-cased ticker (empty or
        # whitespace-only -> None) and the document's doc_type as form_type.
        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = self._mock_db(doc_id)
        mock_doc.ticker = doc_ticker
        mock_doc.doc_type = DocumentType.filing_10q
        page_text = "The quick brown fox jumps over the lazy dog. " * 7

        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.pypdf.PdfReader", return_value=self._mock_reader(page_text)), \
             patch("app.tasks.ingestion.openai.OpenAI", self._mock_openai([0.1] * 1536)):
            ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", _FILE_TYPE, _CONVERSATION_ID])

        chunks = mock_db.add_all.call_args.args[0]
        assert chunks and mock_doc.status == DocumentStatus.ready
        assert {(c.ticker, c.form_type) for c in chunks} == {(chunk_ticker, DocumentType.filing_10q)}


# ── Integration: real test database (create_all schema), embeddings faked ──────

def _fake_embedding_client() -> MagicMock:
    client = MagicMock()
    client.embeddings.create.side_effect = lambda model, input: MagicMock(  # noqa: A006
        data=[MagicMock(embedding=[0.01] * 1536) for _ in input]
    )
    return client


def _ingest_real(session_factory, doc_id, conv_id, kind, path, client=None, **kwargs):
    """Run the task against the test database (never settings.DATABASE_URL)."""
    client = client or _fake_embedding_client()
    with patch("app.tasks.ingestion._SessionLocal", session_factory), \
         patch("app.tasks.ingestion.openai.OpenAI", return_value=client), \
         patch("app.tasks.ingestion.time.sleep"):
        ingest_document.apply(args=[str(doc_id), str(path), kind, str(conv_id)], kwargs=kwargs)
    return client


def _stored_chunks(session_factory, doc_id):
    from sqlalchemy import select

    from app.models.document import DocumentChunk

    with session_factory() as s:
        return s.execute(
            select(DocumentChunk).where(DocumentChunk.document_id == doc_id).order_by(DocumentChunk.chunk_index)
        ).scalars().all()


class TestIngestIntegration:
    def test_ingest_v1_default_writes_defaults(self, tmp_path):
        # Plan S1-2 (reqs 4, 35, 36): with the defaults, chunks read version 1, type
        # text, NULL elsewhere; content and count equal the parity fixture.
        from app.models.document import Document

        expected = json.loads(_record.FIXTURE_PATH.read_text(encoding="utf-8"))["html"]["chunks"]
        with sync_session_factory() as sf:
            user_id, conv_id, doc_id = make_document(sf)
            try:
                path = tmp_path / "doc.html"
                path.write_bytes(_record.synthetic_html())
                _ingest_real(sf, doc_id, conv_id, "html", path)
                rows = _stored_chunks(sf, doc_id)
                with sf() as s:
                    doc = s.get(Document, doc_id)
                assert doc.status == DocumentStatus.ready and doc.chunk_count == len(expected)
                assert (doc.chunker_version, doc.fiscal_year, doc.fiscal_period, doc.period_end) == (1, None, None, None)
                assert [r.content for r in rows] == [c["content"] for c in expected]
                assert [r.chunk_metadata["page_numbers"] for r in rows] == [c["page_numbers"] for c in expected]
                assert {
                    (r.chunker_version, r.chunk_type, r.section, r.fiscal_year, r.fiscal_period, r.context_header)
                    for r in rows
                } == {(1, "text", None, None, None, None)}
            finally:
                delete_user(sf, user_id)

# ── Dispatcher and ChunkerConfig (plan S2-2; reqs 8, 9) ───────────────────────

class TestChunkerDispatch:
    @pytest.mark.parametrize("file_type, requested, chosen", [
        ("html", 1, 1), ("html", 2, 2), ("HTML", 2, 2), ("pdf", 1, 1), ("pdf", 2, 2),
        ("docx", 2, 1), ("csv", 2, 1), ("txt", 2, 1), ("docx", 1, 1), ("txt", 1, 1),
    ])
    def test_select_chunker(self, file_type, requested, chosen):
        from app.tasks.ingestion import select_chunker

        assert select_chunker(file_type, requested) == chosen

    def test_resolve_uses_setting_when_none(self, monkeypatch):
        from app.config import settings
        from app.tasks.ingestion import resolve_chunker_version

        assert resolve_chunker_version(None) == 1  # default CHUNKER=v1
        monkeypatch.setattr(settings, "CHUNKER", "v2")
        assert resolve_chunker_version(None) == 2
        assert resolve_chunker_version(1) == 1  # an explicit value beats the setting

    @pytest.mark.parametrize("bad", [0, 3, "2", True, 2.0])
    def test_resolve_rejects_invalid(self, bad):
        from app.tasks.ingestion import resolve_chunker_version

        with pytest.raises(ValueError, match="chunker_version must be 1 or 2"):
            resolve_chunker_version(bad)

    def test_signature_default_unchanged(self):
        import inspect

        params = inspect.signature(ingest_document.run).parameters
        assert list(params)[:4] == ["document_id", "file_path", "file_type", "conversation_id"]
        assert params["chunker_version"].default is None

    def test_invalid_version_fails_document(self):
        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = TestIngestDocument._mock_db(doc_id)
        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db):
            ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", "pdf", _CONVERSATION_ID, 7])
        mock_db.add_all.assert_not_called()
        assert mock_doc.status == DocumentStatus.failed
        assert "chunker_version must be 1 or 2" in mock_doc.error_message

    def test_txt_under_v2_uses_v1(self, tmp_path):
        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = TestIngestDocument._mock_db(doc_id)
        path = tmp_path / "notes.txt"
        path.write_text("The quick brown fox jumps over the lazy dog. " * 20, encoding="utf-8")
        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion.openai.OpenAI", TestIngestDocument._mock_openai([0.1] * 1536)):
            ingest_document.apply(args=[doc_id, str(path), "txt", _CONVERSATION_ID, 2])
        chunks = mock_db.add_all.call_args.args[0]
        assert mock_doc.status == DocumentStatus.ready
        assert {(c.chunker_version, c.chunk_type) for c in chunks} == {(1, "text")}


class TestChunkerConfig:
    def test_from_settings_defaults_equal_constants(self):
        from app.ingestion.v2 import constants
        from app.ingestion.v2.config import ChunkerConfig

        cfg = ChunkerConfig.from_settings()
        assert cfg == ChunkerConfig()
        assert cfg.as_dict() == {
            "text_target": constants.TEXT_TARGET_TOKENS, "chunk_max": constants.CHUNK_MAX_TOKENS,
            "table_max": constants.TABLE_MAX_TOKENS, "embed_input_max": constants.EMBED_INPUT_MAX_TOKENS,
        }
        assert (constants.HEADER_FORMAT_VERSION, constants.HEADER_MAX_CHARS, constants.MIN_CHUNK_TOKENS) == (1, 200, 20)

    def test_from_settings_reads_overrides(self, monkeypatch):
        from app.config import settings
        from app.ingestion.v2.config import ChunkerConfig

        monkeypatch.setattr(settings, "TABLE_MAX_TOKENS", 2000)
        assert ChunkerConfig.from_settings().table_max == 2000

    @pytest.mark.parametrize("kwargs", [
        {"text_target": 900}, {"chunk_max": 50, "text_target": 40}, {"table_max": 700},
        {"embed_input_max": 2000}, {"text_target": 0},
    ])
    def test_invalid_config_rejected(self, kwargs):
        from app.ingestion.v2.config import ChunkerConfig

        with pytest.raises(ValueError):
            ChunkerConfig(**kwargs)