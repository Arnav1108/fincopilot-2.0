"""Plan S8-1/S8-2: re-ingestion of one document and the CLI (test database, fake embeddings, patched fetch)."""
import os
import shutil
import tempfile
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.config import settings
from app.maintenance import reingest as R
from app.models.document import Document, DocumentChunk, DocumentSource, DocumentStatus
from app.tasks.ingestion import ingest_document
from tests._db import TEST_DATABASE_NAME
from tests._sync_db import delete_user, make_document, sync_test_db_url
from tests.fixtures import _record_ingestion_v1 as _record

SEC_10K = _record.FIXTURE_PATH.parent / "sec_like_10k.html"
SEC_URL = "https://www.sec.gov/Archives/edgar/data/1/000000000000000001/exmp-10k.htm"


def _client(dims=1536, fail=None) -> MagicMock:
    def create(model, input):  # noqa: A002
        if fail is not None:
            raise fail
        return MagicMock(data=[MagicMock(embedding=[0.01] * dims) for _ in input])

    client = MagicMock()
    client.embeddings.create.side_effect = create
    return client


def _copy_fixture(url, dest):
    shutil.copyfile(SEC_10K, dest)


class Env:
    def __init__(self, sf):
        self.sf, self.users = sf, []

    def document(self, *, source_url=None, retain=True, filename="exmp-10k.html", ingest=True):
        """A document ingested with v1 by the real task (an upload is retained when *retain*)."""
        user_id, conv_id, doc_id = make_document(self.sf, filename=filename, ticker=" exmp ", source_url=source_url)
        self.users.append(user_id)
        if ingest:
            with tempfile.NamedTemporaryFile("wb", suffix=".html", delete=False) as fh:  # the task deletes it
                fh.write(SEC_10K.read_bytes())
            with patch("app.tasks.ingestion._SessionLocal", self.sf), \
                 patch("app.tasks.ingestion.openai.OpenAI", return_value=_client()), \
                 patch("app.tasks.ingestion.time.sleep"), patch.object(settings, "RETAIN_UPLOADS", retain):
                ingest_document.apply(args=[str(doc_id), fh.name, "html", str(conv_id)], kwargs={"chunker_version": 1})
        return doc_id

    def reingest(self, doc_id, target=2, client=None, fetch=_copy_fixture):
        """Only this module's openai, time and fetch are patched (other threads keep the real ones)."""
        with patch.object(R, "openai", MagicMock(OpenAI=MagicMock(return_value=client or _client()))), \
             patch.object(R, "time"), patch.object(R, "_fetch_sec", side_effect=fetch) as fetched:
            return R.reingest_document(doc_id, target, session_factory=self.sf), fetched

    def state(self, doc_id):
        with self.sf() as s:
            doc = s.get(Document, doc_id)
            rows = s.execute(select(DocumentChunk.id, DocumentChunk.content, DocumentChunk.chunker_version)
                             .where(DocumentChunk.document_id == doc_id).order_by(DocumentChunk.chunk_index)).all()
            return (doc.status, doc.chunk_count, doc.chunker_version, doc.fiscal_year), [tuple(r) for r in rows]


@pytest.fixture
def env():
    # lock_timeout: a test that waits on a row lock fails instead of hanging the suite.
    engine = create_engine(sync_test_db_url(), poolclass=NullPool, connect_args={"options": "-c lock_timeout=30000"})
    assert engine.url.database == TEST_DATABASE_NAME
    e = Env(sessionmaker(bind=engine))
    yield e  # pytest runs the teardown below after a failed test as well
    for user_id in e.users:
        delete_user(e.sf, user_id)
    engine.dispose()


@pytest.mark.parametrize("client", [_client(fail=RuntimeError("embedding down")), _client(dims=3)], ids=["embed", "insert"])
def test_reingest_swap_atomic(env, client):  # a failure at the embed step, then inside the transaction
    doc_id = env.document()
    before = env.state(doc_id)
    result, _ = env.reingest(doc_id, client=client)
    assert result.status == "failed" and result.reason and "\n" not in result.reason  # no SQL parameters
    assert env.state(doc_id) == before and before[0][:3] == (DocumentStatus.ready, len(before[1]), 1)


def test_reingest_idempotent(env):
    doc_id = env.document()
    v1_rows = env.state(doc_id)[1]
    result, _ = env.reingest(doc_id)
    after = env.state(doc_id)
    assert (result.status, result.from_version, result.to_version, result.chunk_count) == ("replaced", 1, 2, len(after[1]))
    assert after[0][:3] == (DocumentStatus.ready, len(after[1]), 2) and {r[2] for r in after[1]} == {2}
    again, _ = env.reingest(doc_id)
    assert again.status == "skipped_current" and env.state(doc_id) == after
    back, _ = env.reingest(doc_id, target=1)  # the rollback path: v1 again, facts cleared
    (_, _, version, fiscal_year), rows = env.state(doc_id)
    assert (back.status, version, fiscal_year, [r[1] for r in rows]) == ("replaced", 1, None, [r[1] for r in v1_rows])


def test_reingest_concurrent_skips(env):
    doc_id = env.document()
    holder = env.sf()  # another run that holds the row lock and reaches v2 first
    holder.execute(select(Document.id).where(Document.id == doc_id).with_for_update())
    holder.execute(update(Document).where(Document.id == doc_id).values(chunker_version=2))
    out = []
    worker = threading.Thread(target=lambda: out.append(env.reingest(doc_id)[0]))
    waiting = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                   "AND wait_event_type = 'Lock'")
    try:
        worker.start()
        for _ in range(600):  # up to 30 s for the worker to block on the row lock
            with env.sf() as s:
                if not worker.is_alive() or s.execute(waiting).scalar():
                    break
            time.sleep(0.05)
        assert worker.is_alive(), "the re-ingestion did not wait for the lock"
        holder.commit()
    finally:
        holder.close()
        worker.join(timeout=30)
    (result,) = out
    assert result.status == "skipped_current" and "first" in result.reason
    assert {r[2] for r in env.state(doc_id)[1]} == {1}  # the waiting run wrote nothing


def test_reingest_scope_from_document(env):
    # Also: a retained upload re-ingests from its stored bytes, which stay as they were.
    doc_id = env.document()
    result, fetched = env.reingest(doc_id)
    with env.sf() as s:
        doc = s.get(Document, doc_id)
        scopes = set(s.execute(select(DocumentChunk.user_id, DocumentChunk.conversation_id, DocumentChunk.ticker,
                                      DocumentChunk.form_type).where(DocumentChunk.document_id == doc_id)).all())
        stored = s.execute(select(DocumentSource.content).where(DocumentSource.document_id == doc_id)).scalar_one()
    assert result.status == "replaced" and scopes == {(doc.user_id, doc.conversation_id, "EXMP", doc.doc_type)}
    assert not fetched.called and stored == SEC_10K.read_bytes()


@pytest.mark.parametrize("kwargs, status, reason", [
    ({"retain": False}, "skipped_no_source", "upload predates retention; left at v1"),
    ({"source_url": "https://example.com/exmp-10k.htm"}, "skipped_unsupported_source", "source_url is not on sec.gov"),
    ({"filename": "notes.docx", "ingest": False}, "skipped_current", "already at v1"),  # v2 never covers DOCX
])
def test_a_skip_changes_nothing(env, kwargs, status, reason):
    doc_id = env.document(**kwargs)
    before = env.state(doc_id)
    result, fetched = env.reingest(doc_id)
    assert (result.status, result.reason) == (status, reason)
    assert not fetched.called and env.state(doc_id) == before


def test_a_sec_url_is_fetched_to_a_temp_file_that_is_deleted(env):
    doc_id = env.document(source_url=SEC_URL)
    result, fetched = env.reingest(doc_id)
    ((url, dest), _), = fetched.call_args_list
    assert result.status == "replaced" and url == SEC_URL and dest.endswith(".html") and not os.path.exists(dest)


@pytest.mark.parametrize("url, ok", [
    ("https://www.sec.gov/Archives/x.htm", True), ("https://SEC.gov/x.htm", True),
    ("http://www.sec.gov/x.htm", False), ("https://sec.gov.evil.example/x.htm", False),
    ("https://evil.example/www.sec.gov/x.htm", False), (None, False),
])
def test_is_sec_url(url, ok):
    assert R.is_sec_url(url) is ok


def test_fetch_sends_the_edgar_user_agent():
    response = MagicMock(content=b"<html></html>")
    with patch("app.services.sec_edgar.edgar_user_agent", return_value="FinCopilot test@example.com"), \
         patch.object(R.httpx, "Client") as client_cls, tempfile.TemporaryDirectory() as tmp:
        client_cls.return_value.__enter__.return_value.get.return_value = response
        R._fetch_sec(SEC_URL, os.path.join(tmp, "f.html"))
        with open(os.path.join(tmp, "f.html"), "rb") as fh:
            assert fh.read() == b"<html></html>"
    assert client_cls.call_args.kwargs["headers"]["User-Agent"] == "FinCopilot test@example.com"
    assert client_cls.call_args.kwargs["follow_redirects"] is False


# ── CLI (plan S8-2) ───────────────────────────────────────────────────────────

def _conv(env, doc_id):
    with env.sf() as s:
        return s.get(Document, doc_id).conversation_id


def _second_document(env, doc_id):
    """A DOCX in the same conversation, created later: v2 never covers it, so it is skipped_current."""
    with env.sf() as s:
        first = s.get(Document, doc_id)
        s.add(Document(user_id=first.user_id, conversation_id=first.conversation_id, filename="later.docx",
                       doc_type=first.doc_type))
        s.commit()


def _main(env, *argv, client=None, database_url=None):
    """The CLI on the test database; DATABASE_URL names it too, so the production guard passes."""
    with patch.object(settings, "DATABASE_URL", database_url or sync_test_db_url()), \
         patch.object(R, "openai", MagicMock(OpenAI=MagicMock(return_value=client or _client()))), \
         patch.object(R, "time"), patch.object(R, "_fetch_sec", side_effect=_copy_fixture):
        return R.main([str(a) for a in argv], session_factory=env.sf)


def test_cli_dry_run_writes_nothing_and_prints_no_text(env, capsys):
    doc_id = env.document()
    before = env.state(doc_id)
    assert _main(env, "--conversation", _conv(env, doc_id), "--to", "v2") == 0
    out = capsys.readouterr().out
    assert env.state(doc_id) == before and "DRY RUN (nothing is written" in out
    assert f"exmp-10k.html  v1  source: retained upload  tokens: {before[0][1] * 800} (estimate)" in out
    assert not any(content[:40] in out for _, content, _ in before[1])


def test_cli_limit(env, capsys):
    doc_id = env.document()
    _second_document(env, doc_id)
    conv = _conv(env, doc_id)
    _main(env, "--conversation", conv, "--to", "v2")
    assert "2 document(s)" in capsys.readouterr().out
    _main(env, "--conversation", conv, "--to", "v2", "--limit", "1")
    out = capsys.readouterr().out
    assert "1 document(s)" in out and "exmp-10k.html" in out and "later.docx" not in out
    with pytest.raises(SystemExit):
        _main(env, "--conversation", conv, "--to", "v2", "--limit", "0")


@pytest.mark.parametrize("client, code, status", [
    (None, 0, "replaced"), (_client(fail=RuntimeError("embedding down")), 1, "failed: embedding down"),
])
def test_cli_apply_exit_codes(env, capsys, client, code, status):
    doc_id = env.document()
    _second_document(env, doc_id)
    assert _main(env, "--conversation", _conv(env, doc_id), "--to", "v2", "--apply", client=client) == code
    out = capsys.readouterr().out
    assert "APPLY: " in out and f"exmp-10k.html  v1  source: retained upload  {status}" in out
    assert "later.docx  v1  source: none  skipped_current: already at v1" in out
    assert env.state(doc_id)[0][2] == (2 if code == 0 else 1)


def test_cli_to_v1_rebuilds_with_the_v1_chunker(env):
    doc_id = env.document()
    v1_rows = env.state(doc_id)[1]
    env.reingest(doc_id)
    assert _main(env, "--conversation", _conv(env, doc_id), "--to", "v1", "--apply") == 0
    (_, _, version, fiscal_year), rows = env.state(doc_id)
    assert (version, fiscal_year, {r[2] for r in rows}, [r[1] for r in rows]) == (1, None, {1}, [r[1] for r in v1_rows])


@pytest.mark.parametrize("url", ["postgresql+asyncpg://u:p@localhost:5432/fincopilot",
                                 "postgresql+asyncpg://u:p@db/fincopilot?ssl=require"])
def test_cli_production_guard(env, capsys, url):
    doc_id = env.document()
    args = ("--conversation", _conv(env, doc_id), "--to", "v2")
    with patch.object(R, "reingest_document") as unit, patch.object(R, "_documents") as listed:
        assert _main(env, *args, "--apply", database_url=url) == 2  # the session factory stays the test DB's
    assert not unit.called and not listed.called and "--i-know-this-is-production" in capsys.readouterr().err
    assert _main(env, *args, "--i-know-this-is-production", database_url=url) == 0  # a dry run, allowed


def test_the_module_runs_as_a_cli_in_a_fresh_interpreter():
    # python -m imports this module first: it must not trip the sec_edgar <-> app.tools import cycle.
    import subprocess
    import sys

    backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    done = subprocess.run([sys.executable, "-m", "app.maintenance.reingest", "--help"], cwd=backend,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and "--i-know-this-is-production" in done.stdout, done.stderr
