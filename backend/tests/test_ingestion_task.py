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
_REQUEST = httpx.Request("POST", "https://api.openai.com/v1/embeddings")  # never sent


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
        """OpenAI client whose embeddings call raises a retryable error (A4: connection; no network)."""
        mock_client = MagicMock()
        mock_client.embeddings.create.side_effect = openai.APIConnectionError(request=_REQUEST)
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


# ── Failure paths (plan S6-1; req 55 amended by Q6; A4) ───────────────────────

def _status_error(cls, status: int):
    return cls(f"status {status}", response=httpx.Response(status, request=_REQUEST), body=None)


ERRORS = {  # name -> (exception, retryable)
    "400": (_status_error(openai.BadRequestError, 400), False),
    "401": (_status_error(openai.AuthenticationError, 401), False),
    "404": (_status_error(openai.NotFoundError, 404), False),
    "429": (_status_error(openai.RateLimitError, 429), True),
    "500": (_status_error(openai.InternalServerError, 500), True),
    "503": (_status_error(openai.APIStatusError, 503), True),
    "timeout": (openai.APITimeoutError(request=_REQUEST), True),
    "connection": (openai.APIConnectionError(request=_REQUEST), True),
}


class TestFailurePaths:
    PAGE = "The quick brown fox jumps over the lazy dog. " * 7

    def _run(self, *, db=None, reader=None, embed_error=None, retries=0, retry_raises=True):
        """Run the task with mocks; returns (result, db, doc, logs, retry mock)."""
        from structlog.testing import capture_logs

        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = TestIngestDocument._mock_db(doc_id)
        mock_db = db or mock_db
        client = MagicMock()
        client.embeddings.create.side_effect = embed_error
        reader = reader or patch("app.tasks.ingestion.pypdf.PdfReader",
                                 return_value=TestIngestDocument._mock_reader(self.PAGE))
        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), reader, \
             patch("app.tasks.ingestion.openai.OpenAI", return_value=client), \
             patch.object(ingest_document, "retry", side_effect=Retry("retrying", None)) as retry, \
             capture_logs() as logs:
            result = ingest_document.apply(args=[doc_id, "/nonexistent/fake.pdf", _FILE_TYPE, _CONVERSATION_ID],
                                           retries=retries)
        return result, mock_db, mock_doc, logs, retry

    @staticmethod
    def _event(logs, name):
        return [e for e in logs if e["event"] == name]

    @pytest.mark.parametrize("name", sorted(ERRORS))
    def test_is_retryable_pins_each_class_and_status(self, name):
        from app.tasks.ingestion import _is_retryable

        exc, retryable = ERRORS[name]
        assert _is_retryable(exc) is retryable
        assert _is_retryable(openai.APIError("bare", request=_REQUEST, body=None)) is False
        assert _is_retryable(ValueError("x")) is False

    @pytest.mark.parametrize("name", [n for n in sorted(ERRORS) if ERRORS[n][1]])
    def test_retryable_error_with_retries_left_stays_processing_and_retries(self, name):
        result, db, doc, logs, retry = self._run(embed_error=ERRORS[name][0])
        assert result.state == "RETRY" and retry.call_count == 1
        assert doc.status == DocumentStatus.processing and db.rollback.called
        assert self._event(logs, "task_failed_retrying")[0]["log_level"] == "warning"
        assert not self._event(logs, "task_failed")

    @pytest.mark.parametrize("name", [n for n in sorted(ERRORS) if ERRORS[n][1]])
    def test_retryable_error_with_retries_exhausted_fails_the_document(self, name):
        exc = ERRORS[name][0]
        result, db, doc, logs, retry = self._run(embed_error=exc, retries=ingest_document.max_retries)
        assert result.state == "SUCCESS" and not retry.called  # returned, not raised
        assert doc.status == DocumentStatus.failed and doc.error_message == str(exc)
        (event,) = self._event(logs, "task_failed")
        assert event["log_level"] == "error" and event["retryable"] is True

    @pytest.mark.parametrize("name", [n for n in sorted(ERRORS) if not ERRORS[n][1]])
    def test_non_retryable_api_error_fails_at_once_without_retry(self, name):
        exc = ERRORS[name][0]
        result, db, doc, logs, retry = self._run(embed_error=exc)
        assert result.state == "SUCCESS" and not retry.called and db.rollback.called
        assert doc.status == DocumentStatus.failed and doc.error_message == str(exc)
        (event,) = self._event(logs, "task_failed")
        assert event["log_level"] == "error" and event["retryable"] is False
        assert event["status_code"] == int(name)
        db.add_all.assert_not_called()

    def test_no_extractable_text_warns_and_fails(self):
        result, db, doc, logs, retry = self._run(
            reader=patch("app.tasks.ingestion.pypdf.PdfReader", return_value=TestIngestDocument._mock_reader("")))
        assert result.state == "SUCCESS" and doc.status == DocumentStatus.failed
        assert doc.error_message == "no extractable text"
        assert self._event(logs, "no_extractable_text")[0]["log_level"] == "warning"

    def test_any_other_exception_rolls_back_and_fails(self):
        result, db, doc, logs, retry = self._run(
            reader=patch("app.tasks.ingestion.pypdf.PdfReader", side_effect=RuntimeError("corrupt pdf")))
        assert result.state == "SUCCESS" and not retry.called and db.rollback.called
        assert doc.status == DocumentStatus.failed and doc.error_message == "corrupt pdf"
        (event,) = self._event(logs, "task_failed")
        assert event["log_level"] == "error" and event["error"] == "corrupt pdf"

    def test_document_row_missing_is_logged(self):
        db = MagicMock()
        db.get.return_value = None
        result, db, _, logs, retry = self._run(db=db)
        assert result.state == "SUCCESS" and not retry.called
        (event,) = self._event(logs, "document_row_missing")
        assert event["log_level"] == "error" and "document_id" in event
        db.add_all.assert_not_called()
        db.commit.assert_not_called()

    def test_failure_that_cannot_be_recorded_is_logged(self):
        db, doc = TestIngestDocument._mock_db(str(uuid.uuid4()))
        db.get.side_effect = [doc, RuntimeError("database gone")]  # first fetch works, the failure write does not
        result, db, _, logs, retry = self._run(
            db=db, reader=patch("app.tasks.ingestion.pypdf.PdfReader", side_effect=RuntimeError("corrupt pdf")))
        assert result.state == "SUCCESS"
        (event,) = self._event(logs, "failure_not_recorded")
        assert event["log_level"] == "error" and event["error"] == "database gone"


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

    def test_ingest_twice_replaces_v1(self, tmp_path):
        # Plan S6-2 (Q14): a rerun replaces the chunks; content, count and embedding
        # inputs of each run still equal the v1 parity fixture.
        from app.models.document import Document

        expected = [c["content"] for c in json.loads(_record.FIXTURE_PATH.read_text(encoding="utf-8"))["html"]["chunks"]]
        with sync_session_factory() as sf:
            user_id, conv_id, doc_id = make_document(sf)
            try:
                path = tmp_path / "doc.html"
                for run in (1, 2):
                    path.write_bytes(_record.synthetic_html())
                    client = _ingest_real(sf, doc_id, conv_id, "html", path)
                    inputs = [t for call in client.embeddings.create.call_args_list for t in call.kwargs["input"]]
                    assert inputs == expected, f"run {run}"
                    if run == 1:
                        first_ids = {r.id for r in _stored_chunks(sf, doc_id)}
                rows = _stored_chunks(sf, doc_id)
                with sf() as s:
                    doc = s.get(Document, doc_id)
                assert [r.content for r in rows] == expected and [r.chunk_index for r in rows] == list(range(len(rows)))
                assert doc.status == DocumentStatus.ready and doc.chunk_count == len(expected) == len(rows)
                assert not first_ids & {r.id for r in rows}  # the first run's rows are gone
            finally:
                delete_user(sf, user_id)

    def test_failed_rerun_keeps_the_old_chunks(self, tmp_path):
        # A failure after the delete and during the insert (a 3-dimension embedding
        # violates vector(1536)) rolls the whole replacement back.
        from app.models.document import Document

        with sync_session_factory() as sf:
            user_id, conv_id, doc_id = make_document(sf)
            try:
                path = tmp_path / "doc.html"
                path.write_bytes(_record.synthetic_html())
                _ingest_real(sf, doc_id, conv_id, "html", path)
                before = [(r.id, r.content) for r in _stored_chunks(sf, doc_id)]
                bad = MagicMock()
                bad.embeddings.create.side_effect = lambda model, input: MagicMock(  # noqa: A006
                    data=[MagicMock(embedding=[0.01] * 3) for _ in input])
                path.write_bytes(_record.synthetic_html())
                _ingest_real(sf, doc_id, conv_id, "html", path, client=bad)
                with sf() as s:
                    doc = s.get(Document, doc_id)
                assert [(r.id, r.content) for r in _stored_chunks(sf, doc_id)] == before
                assert doc.chunk_count == len(before) and doc.status == DocumentStatus.failed
                assert "1536" in doc.error_message or "dimensions" in doc.error_message
            finally:
                delete_user(sf, user_id)

SEC_10K = _record.FIXTURE_PATH.parent / "sec_like_10k.html"
V2_METADATA_KEYS = {"page_numbers", "chunk_index", "source_filename", "file_type", "section_title",
                    "raw_section_title", "page", "table_title", "table_part", "chunker_version"}


class TestIngestV2:
    """Plan S6-3 (reqs 29, 36, 37, 39, 40) against the test database, embeddings faked."""

    def setup_method(self):
        self.users: list = []

    def _ingest(self, sf, tmp_path, *, source=SEC_10K, kind="html", ticker="EXMP", client=None, runs=1):
        from app.models.document import Document

        user_id, conv_id, doc_id = make_document(sf, filename=f"doc.{kind}", ticker=ticker)
        self.users.append(user_id)
        for _ in range(runs):
            path = tmp_path / f"doc.{kind}"
            path.write_bytes(source.read_bytes())
            client = _ingest_real(sf, doc_id, conv_id, kind, path, client=client, chunker_version=2)
        with sf() as s:
            doc = s.get(Document, doc_id)
            s.expunge(doc)
        return doc, _stored_chunks(sf, doc_id), client

    def test_ingest_v2_writes_columns(self, tmp_path):
        import datetime as dt

        with sync_session_factory() as sf:
            try:
                doc, rows, _ = self._ingest(sf, tmp_path)
                assert doc.status == DocumentStatus.ready and doc.chunk_count == len(rows) > 0
                assert (doc.chunker_version, doc.fiscal_year, doc.fiscal_period, doc.period_end) == (
                    2, 2026, "FY", dt.date(2026, 9, 26))
                assert {(r.chunker_version, r.fiscal_year, r.fiscal_period, r.ticker) for r in rows} == {
                    (2, 2026, "FY", "EXMP")}
                assert {r.chunk_type for r in rows} == {"text", "table"}
                assert {r.section for r in rows} >= {"part1_item1a", "part2_item7", "part2_item8"}
                risk = next(r for r in rows if r.section == "part1_item1a")
                assert risk.context_header == "EXMP | 10-K | FY2026 | Item 1A. Risk Factors"
                assert risk.chunk_metadata["section_title"] == "Item 1A. Risk Factors"
                assert risk.chunk_metadata["raw_section_title"].upper().startswith("ITEM 1A")
                table = next(r for r in rows if r.chunk_type == "table" and r.chunk_metadata["table_title"])
                assert table.context_header.endswith(f" | Table: {table.chunk_metadata['table_title']}")
                assert all(set(r.chunk_metadata) == V2_METADATA_KEYS for r in rows)
                assert {r.chunk_metadata["chunker_version"] for r in rows} == {2}
                assert [r.chunk_index for r in rows] == list(range(len(rows)))
            finally:
                for uid in self.users:
                    delete_user(sf, uid)

    def test_embedding_input_is_header_plus_content(self, tmp_path):
        from sqlalchemy import text

        with sync_session_factory() as sf:
            try:
                doc, rows, client = self._ingest(sf, tmp_path)
                inputs = [t for call in client.embeddings.create.call_args_list for t in call.kwargs["input"]]
                assert inputs == [f"{r.context_header}\n{r.content}" for r in rows]
                assert all(r.context_header and r.context_header not in r.content for r in rows)
                with sf() as s:  # content_tsv is generated from content only (D-P2-2)
                    differ = s.execute(text(
                        "SELECT count(*) FROM document_chunks WHERE document_id = :d "
                        "AND content_tsv IS DISTINCT FROM to_tsvector('english', content)"), {"d": doc.id}).scalar()
                assert differ == 0
            finally:
                for uid in self.users:
                    delete_user(sf, uid)

    def test_ingest_twice_replaces_v2(self, tmp_path):
        with sync_session_factory() as sf:
            try:
                doc, rows, _ = self._ingest(sf, tmp_path, runs=2)
                once, once_rows, _ = self._ingest(sf, tmp_path)  # a second document, ingested once
                assert doc.chunk_count == len(rows) == len(once_rows)
                assert [r.content for r in rows] == [r.content for r in once_rows]
            finally:
                for uid in self.users:
                    delete_user(sf, uid)

    def test_docx_under_v2_writes_version_1(self, tmp_path):
        from docx import Document as Docx

        source = tmp_path / "source.docx"
        d = Docx()
        for i in range(30):
            d.add_paragraph(f"Paragraph {i} about revenue, margins and liquidity in the fiscal year.")
        d.save(source)
        with sync_session_factory() as sf:
            try:
                doc, rows, _ = self._ingest(sf, tmp_path, source=source, kind="docx")
                assert doc.status == DocumentStatus.ready and doc.chunker_version == 1
                assert {(r.chunker_version, r.chunk_type, r.context_header) for r in rows} == {(1, "text", None)}
            finally:
                for uid in self.users:
                    delete_user(sf, uid)

    def test_pdf_under_v2_without_fiscal_facts(self, tmp_path):
        page = "Revenue grew in the quarter.\n\nMargins held steady across segments. " * 20
        reader = TestIngestDocument._mock_reader(page, n_pages=3)
        with sync_session_factory() as sf, patch("app.tasks.ingestion.pypdf.PdfReader", return_value=reader):
            try:
                doc, rows, _ = self._ingest(sf, tmp_path, source=SEC_10K, kind="pdf", ticker=None)
                assert doc.status == DocumentStatus.ready and doc.chunker_version == 2
                assert (doc.fiscal_year, doc.fiscal_period, doc.period_end) == (None, None, None)
                assert {(r.fiscal_year, r.fiscal_period, r.chunk_type) for r in rows} == {(None, None, "text")}
                assert all(r.chunk_metadata["page"] == r.chunk_metadata["page_numbers"][0] + 1 for r in rows)
                assert {r.context_header for r in rows} == {"10-K"}  # no ticker, no fiscal, no sections
            finally:
                for uid in self.users:
                    delete_user(sf, uid)


class TestEmbeddingBatches:
    """Plan S6-4 (reqs 26, 38, Q13). v1 batch boundaries: TestV1Parity (embedding_batches)."""

    def test_batches_respect_token_cap(self):
        from app.tasks.ingestion import _count_tokens, _embedding_batches

        inputs = [_make_text(n) for n in (300, 900, 50, 700, 400, 1200, 10, 10, 10, 600)]
        batches = _embedding_batches(inputs, max_tokens=1500, max_count=3)
        assert [t for b in batches for t in b] == inputs  # order kept, nothing lost
        assert all(len(b) <= 3 and sum(map(_count_tokens, b)) <= 1500 for b in batches)
        assert _embedding_batches([_make_text(2000)], max_tokens=1500, max_count=3) == [[_make_text(2000)]]

    def test_an_oversize_input_is_split_never_truncated(self):
        from structlog.testing import capture_logs

        from app.tasks.ingestion import _count_tokens, _split_oversize

        content = " ".join(f"word{i}" for i in range(400))
        chunk = {"chunk_index": 0, "content": content, "embed_input": f"HDR | 10-K\n{content}",
                 "columns": {"context_header": "HDR | 10-K"}, "metadata": {}}
        small = {**chunk, "content": "tail text", "embed_input": "HDR | 10-K\ntail text"}
        with capture_logs() as logs:
            out = _split_oversize([chunk, small], 120, structlog_log())
        assert len(out) > 2 and out[-1]["content"] == "tail text"
        assert [c["chunk_index"] for c in out] == list(range(len(out)))
        assert all(_count_tokens(c["embed_input"]) <= 120 for c in out)
        assert all(c["embed_input"] == f"HDR | 10-K\n{c['content']}" for c in out)
        assert " ".join(c["content"] for c in out[:-1]) == content
        (event,) = [e for e in logs if e["event"] == "embedding_input_split"]
        assert event["log_level"] == "warning" and event["parts"] == len(out) - 1

    @pytest.mark.parametrize("cap, used", [(0, 60_000), (25_000, 25_000)])
    def test_v2_batch_count_uses_60000_when_the_setting_is_0(self, monkeypatch, cap, used):
        from app.config import settings
        from app.ingestion.v2.html_blocks import Block, ParsedDocument
        from app.tasks.ingestion import _count_tokens

        monkeypatch.setattr(settings, "EMBEDDING_BATCH_MAX_TOKENS", cap)
        monkeypatch.setattr(settings, "EMBEDDING_BATCH_SIZE", 1000)
        text = _make_text(999)
        per = used // _count_tokens(f"h\n{text}")  # inputs per batch under the cap in force
        sizes = [per] * (130 // per) + ([130 % per] if 130 % per else [])
        chunks = [{"chunk_index": i, "content": text, "page_numbers": [0], "chunk_type": "text",
                   "embed_input": f"h\n{text}", "columns": {"context_header": "h"}, "metadata": {}}
                  for i in range(130)]
        doc_id = str(uuid.uuid4())
        mock_db, mock_doc = TestIngestDocument._mock_db(doc_id)
        client = _fake_embedding_client()
        with patch("app.tasks.ingestion._SessionLocal", return_value=mock_db), \
             patch("app.tasks.ingestion._v2_parse", return_value=ParsedDocument(blocks=[Block("text", "x" * 80)])), \
             patch("app.tasks.ingestion._v2_chunks", return_value=chunks), \
             patch("app.tasks.ingestion.time.sleep"), \
             patch("app.tasks.ingestion.openai.OpenAI", return_value=client):
            ingest_document.apply(args=[doc_id, "/nonexistent/f.html", "html", _CONVERSATION_ID, 2])
        assert [len(c.kwargs["input"]) for c in client.embeddings.create.call_args_list] == sizes
        assert mock_doc.status == DocumentStatus.ready and mock_doc.chunk_count == 130


class TestRetainedUploads:
    """Plan S6-5 (Q1, A3): raw upload bytes in document_sources, same transaction as the chunks."""

    def _run(self, sf, tmp_path, *, source_url=None, client=None, data=None, runs=1):
        from structlog.testing import capture_logs

        user_id, conv_id, doc_id = make_document(sf, source_url=source_url)
        self.user_id = user_id
        with capture_logs() as logs:
            for _ in range(runs):
                path = tmp_path / "doc.html"
                path.write_bytes(data or _record.synthetic_html())
                _ingest_real(sf, doc_id, conv_id, "html", path, client=client)
        return doc_id, logs

    @staticmethod
    def _sources(sf, doc_id):
        from sqlalchemy import select

        from app.models.document import DocumentSource

        with sf() as s:
            return [(r.content, r.size_bytes, r.sha256) for r in s.execute(
                select(DocumentSource).where(DocumentSource.document_id == doc_id)).scalars()]

    def test_an_upload_is_retained_and_the_log_has_size_and_hash_only(self, tmp_path):
        import hashlib

        raw = _record.synthetic_html()
        with sync_session_factory() as sf:
            try:
                doc_id, logs = self._run(sf, tmp_path)
                assert self._sources(sf, doc_id) == [(raw, len(raw), hashlib.sha256(raw).hexdigest())]
                (event,) = [e for e in logs if e["event"] == "upload_retained"]
                assert (event["size_bytes"], event["sha256"]) == (len(raw), hashlib.sha256(raw).hexdigest())
                assert not any(isinstance(v, bytes) or (isinstance(v, str) and len(v) > 200)
                               for e in logs for v in e.values())
            finally:
                delete_user(sf, self.user_id)

    @pytest.mark.parametrize("case", ["source_url", "retain_off", "over_cap"])
    def test_not_retained(self, tmp_path, monkeypatch, case):
        from app.config import settings

        if case == "retain_off":
            monkeypatch.setattr(settings, "RETAIN_UPLOADS", False)
        if case == "over_cap":
            monkeypatch.setattr(settings, "RETAIN_UPLOADS_MAX_BYTES", 100)
        url = "https://www.sec.gov/Archives/x.htm" if case == "source_url" else None  # never fetched
        with sync_session_factory() as sf:
            try:
                doc_id, logs = self._run(sf, tmp_path, source_url=url)
                assert self._sources(sf, doc_id) == []
                warned = [e for e in logs if e["event"] == "upload_not_retained"]
                assert bool(warned) is (case == "over_cap")
                assert not warned or (warned[0]["log_level"], warned[0]["max_bytes"]) == ("warning", 100)
                assert _stored_chunks(sf, doc_id)  # ingestion proceeded
            finally:
                delete_user(sf, self.user_id)

    def test_a_rerun_replaces_the_row_and_deleting_the_document_deletes_it(self, tmp_path):
        from sqlalchemy import delete

        from app.models.document import Document

        changed = _record.synthetic_html() + b"<p>One more paragraph about the fiscal year outlook.</p>"
        with sync_session_factory() as sf:
            try:
                doc_id, _ = self._run(sf, tmp_path, runs=2, data=changed)
                (row,) = self._sources(sf, doc_id)
                assert row[0] == changed
                with sf() as s:
                    s.execute(delete(Document).where(Document.id == doc_id))
                    s.commit()
                assert self._sources(sf, doc_id) == []  # FK ON DELETE CASCADE
            finally:
                delete_user(sf, self.user_id)

    def test_a_failed_ingestion_leaves_no_source_row(self, tmp_path):
        bad = MagicMock()
        bad.embeddings.create.side_effect = lambda model, input: MagicMock(  # noqa: A006
            data=[MagicMock(embedding=[0.01] * 3) for _ in input])  # violates vector(1536) at insert
        with sync_session_factory() as sf:
            try:
                doc_id, _ = self._run(sf, tmp_path, client=bad)
                assert self._sources(sf, doc_id) == [] and _stored_chunks(sf, doc_id) == []
            finally:
                delete_user(sf, self.user_id)


def structlog_log():
    import structlog

    return structlog.get_logger("test")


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