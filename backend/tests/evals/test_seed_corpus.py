"""Tests for evals.seed_corpus (plan X2; spec tests 14-19a). EDGAR is mocked with
httpx.MockTransport; no network."""
import json
import os
import uuid
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.models.user import User

from evals import seed_corpus
from evals.common import verify_manifest
from evals.seed_corpus import EdgarClient
from tests._db import TEST_DATABASE_URL

UA = "FinCopilot Research Tool test@example.invalid"


class FakeClock:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def __call__(self):
        return self.now


def _client(handler, clock=None):
    clock = clock or FakeClock()
    return EdgarClient(
        user_agent=UA,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock,
    ), clock


def _submissions(ticker, rows):
    """Submissions JSON with ``filings.recent`` built from (form, accession, report, filed, primary) rows."""
    return {
        "tickers": [ticker],
        "filings": {
            "recent": {
                "form": [r[0] for r in rows],
                "accessionNumber": [r[1] for r in rows],
                "reportDate": [r[2] for r in rows],
                "filingDate": [r[3] for r in rows],
                "primaryDocument": [r[4] for r in rows],
            }
        },
    }


# ── EdgarClient: spacing, user agent, retries ──────────────────────────────

def test_requests_carry_user_agent_and_are_spaced():
    seen = []

    def handler(request):
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, json={"ok": True})

    client, clock = _client(handler)
    for _ in range(3):
        assert client.get_json("https://data.sec.gov/x.json") == {"ok": True}
    assert seen == [UA] * 3
    # The first request goes immediately; each later one waits out the 0.2 s gap.
    assert clock.sleeps == [pytest.approx(0.2), pytest.approx(0.2)]


def test_no_extra_wait_when_requests_are_already_far_apart():
    clock = FakeClock()

    def handler(request):
        clock.now += 1.0  # each request itself takes 1 s
        return httpx.Response(200, content=b"x")

    client, _ = _client(handler, clock)
    client.get_bytes("https://www.sec.gov/a")
    client.get_bytes("https://www.sec.gov/b")
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [403, 429])
def test_retry_schedule_then_success(status):
    responses = iter([status, status, status, 200])

    def handler(request):
        return httpx.Response(next(responses), content=b"body")

    client, clock = _client(handler)
    assert client.get_bytes("https://www.sec.gov/doc.htm") == b"body"
    backoffs = [s for s in clock.sleeps if s >= 1]
    assert backoffs == [2, 4, 8]
    assert len(client.requests) == 4


@pytest.mark.parametrize("status", [403, 429])
def test_exhausted_retries_exit_1_naming_url_and_status(status, capsys):
    def handler(request):
        return httpx.Response(status)

    client, clock = _client(handler)
    url = "https://www.sec.gov/Archives/edgar/data/1/2/doc.htm"
    with pytest.raises(SystemExit) as exc:
        client.get(url)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert url in err and str(status) in err
    assert [s for s in clock.sleeps if s >= 1] == [2, 4, 8]
    assert len(client.requests) == 4


def test_other_http_error_exits_1_without_retry(capsys):
    client, clock = _client(lambda request: httpx.Response(404))
    with pytest.raises(SystemExit) as exc:
        client.get("https://www.sec.gov/missing")
    assert exc.value.code == 1
    assert "404" in capsys.readouterr().err
    assert len(client.requests) == 1


def test_connection_error_retries_with_same_backoff_then_exits_1(capsys):
    def handler(request):
        raise httpx.ConnectError("[Errno 11001] getaddrinfo failed", request=request)

    client, clock = _client(handler)
    with pytest.raises(SystemExit) as exc:
        client.get("https://www.sec.gov/down")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "https://www.sec.gov/down" in err and "ConnectError" in err
    assert [s for s in clock.sleeps if s >= 1] == [2, 4, 8]
    assert len(client.requests) == 4


def test_connection_error_then_success():
    outcomes = iter([httpx.ConnectError("dns"), httpx.ReadTimeout("slow"), None])

    def handler(request):
        outcome = next(outcomes)
        if outcome is not None:
            raise type(outcome)(str(outcome), request=request)
        return httpx.Response(200, content=b"ok")

    client, clock = _client(handler)
    assert client.get_bytes("https://data.sec.gov/x") == b"ok"
    assert [s for s in clock.sleeps if s >= 1] == [2, 4]


# ── resolve_corpus ─────────────────────────────────────────────────────────

ROWS = {
    "AAPL": [
        ("8-K", "0000320193-25-000001", "2025-01-30", "2025-01-30", "aapl-8k.htm"),
        ("10-Q", "0000320193-25-000008", "2024-12-28", "2025-01-31", "aapl-20241228.htm"),
        ("10-K/A", "0000320193-24-000200", "2024-09-28", "2024-12-01", "aapl-10ka.htm"),
        ("10-K", "0000320193-24-000123", "2024-09-28", "2024-11-01", "aapl-20240928.htm"),
        ("10-Q", "0000320193-24-000081", "2024-06-29", "2024-08-02", "aapl-20240629.htm"),
        ("10-K", "0000320193-23-000106", "2023-09-30", "2023-11-03", "aapl-20230930.htm"),
    ],
    "MSFT": [
        ("10-K", "0000950170-24-087843", "2024-06-30", "2024-07-30", "msft-10k_20240630.htm"),
        ("10-Q", "0000950170-24-118967", "2024-09-30", "2024-10-30", "msft-10q_20240930.htm"),
    ],
}
CIKS = {"AAPL": 320193, "MSFT": 789019}


def _htm_body(name):
    return f"<html>{name}</html>".encode()


def _edgar_handler(rows_by_ticker, ciks, tickers_field=None, inject=b""):
    """Submissions JSON, new-shape filing indexes (listing each primary document's
    true size) and documents; ``inject`` is appended to served documents as EDGAR's
    CDN does."""
    by_cik = {cik: t for t, cik in ciks.items()}
    primary_by_accession = {r[1]: r[4] for rows in rows_by_ticker.values() for r in rows}

    def handler(request):
        url = str(request.url)
        if url.startswith("https://data.sec.gov/submissions/CIK"):
            cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
            ticker = by_cik[cik]
            data = _submissions(ticker, rows_by_ticker[ticker])
            if tickers_field is not None:
                data["tickers"] = tickers_field
            return httpx.Response(200, json=data)
        if url.endswith("-index.json"):
            accession = url.rsplit("/", 1)[1].removesuffix("-index.json")
            primary = primary_by_accession[accession]
            return httpx.Response(200, json=_new_index("10-K", primary, len(_htm_body(primary))))
        if url.endswith(".htm"):
            return httpx.Response(200, content=_htm_body(url.rsplit("/", 1)[1]) + inject)
        return httpx.Response(404)

    return handler


def _new_index(form, primary, size):
    """A trimmed filing index in EDGAR's current shape (plan A20)."""
    return {"filingInfo": {"type": form}, "filingDocs": {"format-files": {"files": [
        {"seq": 1, "type": form, "doc": primary, "size": size, "desc": form},
        {"seq": 2, "type": "EX-31.1", "doc": "exhibit311.htm", "size": 10548, "desc": "EX-31.1"},
    ]}}}


def test_resolve_picks_first_10k_and_10q_in_array_order():
    client, _ = _client(_edgar_handler(ROWS, CIKS))
    entries = seed_corpus.resolve_corpus(client, CIKS)
    assert [(e["ticker"], e["form"]) for e in entries] == [
        ("AAPL", "10-K"), ("AAPL", "10-Q"), ("MSFT", "10-K"), ("MSFT", "10-Q"),
    ]
    aapl_k, aapl_q = entries[0], entries[1]
    # 10-K/A is skipped; the first exact 10-K wins over the older one.
    assert aapl_k["accession"] == "0000320193-24-000123"
    assert aapl_k["primary_document"] == "aapl-20240928.htm"
    assert aapl_q["accession"] == "0000320193-25-000008"
    assert aapl_k == {
        "ticker": "AAPL",
        "cik": 320193,
        "form": "10-K",
        "accession": "0000320193-24-000123",
        "period_of_report": "2024-09-28",
        "filing_date": "2024-11-01",
        "primary_document": "aapl-20240928.htm",
        "sha256": seed_corpus.sha256_bytes(b"<html>aapl-20240928.htm</html>"),
        "document": "AAPL_10-K_2024-09-28.htm",
    }
    assert list(aapl_k) == list(seed_corpus.CORPUS_ENTRY_KEYS)
    json.dumps(entries)


def test_resolve_downloads_primary_document_by_accession_path():
    client, _ = _client(_edgar_handler(ROWS, CIKS))
    seed_corpus.resolve_corpus(client, {"AAPL": 320193})
    assert client.requests == [
        "https://data.sec.gov/submissions/CIK0000320193.json",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/0000320193-24-000123-index.json",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000008/0000320193-25-000008-index.json",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000008/aapl-20241228.htm",
    ]


def test_resolve_pins_sha256_of_stripped_bytes():
    """Plan A21: the pin is over the document without EDGAR's bot-protection tag."""
    client, _ = _client(_edgar_handler(ROWS, CIKS, inject=BOT_TAG))
    entries = seed_corpus.resolve_corpus(client, {"AAPL": 320193})
    assert entries[0]["sha256"] == seed_corpus.sha256_bytes(_htm_body("aapl-20240928.htm"))


def test_resolve_exits_1_when_form_missing(capsys):
    rows = {"MSFT": [r for r in ROWS["MSFT"] if r[0] != "10-Q"]}
    client, _ = _client(_edgar_handler(rows, {"MSFT": 789019}))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.resolve_corpus(client, {"MSFT": 789019})
    assert exc.value.code == 1
    assert "10-Q" in capsys.readouterr().err


def test_resolve_accepts_empty_tickers_list():
    """EDGAR leaves ``tickers`` empty for some companies (XOM's is)."""
    client, _ = _client(_edgar_handler(ROWS, CIKS, tickers_field=[]))
    entries = seed_corpus.resolve_corpus(client, {"AAPL": 320193})
    assert [(e["ticker"], e["form"]) for e in entries] == [("AAPL", "10-K"), ("AAPL", "10-Q")]


def test_resolve_exits_1_on_ticker_mismatch():
    client, _ = _client(_edgar_handler(ROWS, CIKS, tickers_field=["OTHER"]))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.resolve_corpus(client, {"AAPL": 320193})
    assert exc.value.code == 1


def test_url_helpers():
    entry = {"cik": 320193, "accession": "0000320193-24-000123", "primary_document": "aapl-20240928.htm"}
    assert seed_corpus.index_url(entry) == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/0000320193-24-000123-index.json"
    )
    assert seed_corpus.primary_document_url(entry) == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
    )


# ── seed preconditions (tests 15, spec reqs 12, 20, 21) ─────────────────────

DEV_URL = "postgresql+asyncpg://u:p@localhost:5432/fincopilot"


@pytest.fixture
def seed_env(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "DATABASE_URL", DEV_URL)
    monkeypatch.setattr(settings, "SEC_EDGAR_CONTACT_EMAIL", "eval@example.invalid")
    return settings


def test_environment_ok(seed_env):
    seed_corpus.check_environment()


def test_production_refused(seed_env, monkeypatch, capsys):
    monkeypatch.setattr(seed_env, "APP_ENV", "production")
    with pytest.raises(SystemExit) as exc:
        seed_corpus.check_environment()
    assert exc.value.code == 2
    assert "production" in capsys.readouterr().err


@pytest.mark.parametrize("db", ["fincopilot_test", "fincopilot_test_mig", "fincopilot_test_p1"])
def test_test_database_refused(seed_env, monkeypatch, db):
    monkeypatch.setattr(seed_env, "DATABASE_URL", f"postgresql+asyncpg://u:p@localhost:5432/{db}")
    with pytest.raises(SystemExit) as exc:
        seed_corpus.check_environment()
    assert exc.value.code == 2


def test_missing_contact_email_exits_2_before_any_request(seed_env, monkeypatch):
    monkeypatch.setattr(seed_env, "SEC_EDGAR_CONTACT_EMAIL", "")
    with pytest.raises(SystemExit) as exc:
        seed_corpus.check_environment()
    assert exc.value.code == 2


def test_database_name_parsing():
    assert seed_corpus.database_name(DEV_URL) == "fincopilot"
    assert seed_corpus.database_name("postgresql+asyncpg://u:p@h/fincopilot_test?ssl=x") == "fincopilot_test"


def test_cli_rejects_allow_production_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        seed_corpus.build_parser().parse_args(["seed", "--allow-production"])
    assert exc.value.code == 2


def test_cmd_seed_stops_at_guards_without_network(seed_env, monkeypatch):
    monkeypatch.setattr(seed_env, "APP_ENV", "production")
    monkeypatch.setattr(seed_corpus, "EdgarClient", lambda: pytest.fail("network client built"))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.main(["seed"])
    assert exc.value.code == 2


async def test_schema_problems_on_test_db_without_hnsw_index(db):
    # The test schema comes from create_all: the column exists, the HNSW index does not (F22).
    assert await seed_corpus.schema_problems(db) == [f"index {seed_corpus.SCHEMA_INDEX} is missing"]


async def test_schema_problems_empty_when_index_exists(db):
    from sqlalchemy import text

    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS {seed_corpus.SCHEMA_INDEX} ON document_chunks "
        "USING hnsw (embedding vector_cosine_ops)"
    ))
    await db.commit()
    try:
        assert await seed_corpus.schema_problems(db) == []
    finally:
        await db.execute(text(f"DROP INDEX IF EXISTS {seed_corpus.SCHEMA_INDEX}"))
        await db.commit()


async def test_schema_problems_reports_missing_column(db):
    from sqlalchemy import text

    await db.execute(text("ALTER TABLE document_chunks DROP COLUMN content_tsv"))
    await db.commit()
    try:
        problems = await seed_corpus.schema_problems(db)
        assert "column document_chunks.content_tsv is missing" in problems
    finally:
        await db.execute(text(
            "ALTER TABLE document_chunks ADD COLUMN content_tsv tsvector "
            "GENERATED ALWAYS AS (to_tsvector('english', content)) STORED"
        ))
        await db.commit()


_FILTER_INDEX_DDL = (
    f"CREATE INDEX IF NOT EXISTS {seed_corpus.FILTER_INDEX} "
    "ON document_chunks (conversation_id, ticker, form_type)"
)


async def test_schema_problems_reports_missing_filter_index(db):
    # Plan S2-2: an at-head check requires the 0012 index (the test schema has it via create_all).
    from sqlalchemy import text

    await db.execute(text(f"DROP INDEX {seed_corpus.FILTER_INDEX}"))
    await db.commit()
    try:
        assert await seed_corpus.schema_problems(db) == [
            f"index {seed_corpus.SCHEMA_INDEX} is missing", f"index {seed_corpus.FILTER_INDEX} is missing",
        ]
    finally:
        await db.execute(text(_FILTER_INDEX_DDL))
        await db.commit()


async def test_schema_problems_reports_each_missing_0013_element(db):
    # Ingestion v2 plan S1-2 (req 49): every 0013 column, the fiscal index and the
    # document_sources table are required. The DDL runs in one transaction that is
    # rolled back, so the shared test schema is never left changed.
    from sqlalchemy import text

    try:
        await db.execute(text("DROP TABLE document_sources"))
        await db.execute(text(f"DROP INDEX {seed_corpus.FISCAL_INDEX}"))
        for table, column in seed_corpus.CHUNKER_COLUMNS:
            await db.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        problems = await seed_corpus.schema_problems(db)
    finally:
        await db.rollback()
    expected = {f"column {t}.{c} is missing" for t, c in seed_corpus.CHUNKER_COLUMNS}
    expected |= {f"index {seed_corpus.FISCAL_INDEX} is missing", "table document_sources is missing"}
    assert len(seed_corpus.CHUNKER_COLUMNS) == 10
    assert set(problems) == expected | {f"index {seed_corpus.SCHEMA_INDEX} is missing"}
    assert await seed_corpus.schema_problems(db) == [f"index {seed_corpus.SCHEMA_INDEX} is missing"]


@pytest.mark.parametrize("column, ddl", [
    ("ticker", "ALTER TABLE document_chunks ADD COLUMN ticker text"),
    ("form_type", "ALTER TABLE document_chunks ADD COLUMN form_type document_type"),
])
async def test_schema_problems_reports_missing_filter_column(db, column, ddl):
    # Dropping a filter column also drops the 0012 index that covers it.
    from sqlalchemy import text

    await db.execute(text(f"ALTER TABLE document_chunks DROP COLUMN {column}"))
    await db.commit()
    try:
        problems = await seed_corpus.schema_problems(db)
        assert f"column document_chunks.{column} is missing" in problems
        assert f"index {seed_corpus.FILTER_INDEX} is missing" in problems
    finally:
        await db.execute(text(ddl))
        await db.execute(text(_FILTER_INDEX_DDL))
        await db.commit()


# ── download and verify (test 14, spec reqs 11, 13) ─────────────────────────

BODY = b"<html>apple 10-K</html>"
ENTRY = {
    "ticker": "AAPL", "cik": 320193, "form": "10-K", "accession": "0000320193-24-000123",
    "period_of_report": "2024-09-28", "filing_date": "2024-11-01",
    "primary_document": "aapl-20240928.htm", "sha256": seed_corpus.sha256_bytes(BODY),
    "document": "AAPL_10-K_2024-09-28.htm",
}
INDEX = {"directory": {"item": [
    {"name": "R1.htm", "type": ""},
    {"name": "aapl-20240928.htm", "type": "10-K", "size": str(len(BODY))},
]}}
# The tag EDGAR's CDN appended to the AAPL 10-K on 2026-12-09 (plan A21), verbatim.
BOT_TAG = (b'<script type="text/javascript"  src="/ak9-uWlctC/eFZI/hMGBCf/a9YuDVk4tNhbp6/'
           b'UApRcXVcJg/a34A/UmkfViY"></script>')


def _filing_handler(index=INDEX, body=BODY, index_status=200):
    def handler(request):
        url = str(request.url)
        if url.endswith("-index.json"):
            return httpx.Response(index_status, json=index)
        return httpx.Response(200, content=body)

    return handler


def test_fetch_downloads_verifies_and_caches(tmp_path):
    client, _ = _client(_filing_handler())
    path = seed_corpus.fetch_filing(client, ENTRY, tmp_path)
    assert path == tmp_path / "0000320193-24-000123_aapl-20240928.htm"
    assert path.read_bytes() == BODY
    assert not list(tmp_path.glob("*.part"))
    assert client.requests == [
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/0000320193-24-000123-index.json",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm",
    ]


def test_fetch_uses_verified_cache_without_requests(tmp_path):
    (tmp_path / "0000320193-24-000123_aapl-20240928.htm").write_bytes(BODY)
    client, _ = _client(lambda request: pytest.fail("network used"))
    assert seed_corpus.fetch_filing(client, ENTRY, tmp_path).read_bytes() == BODY
    assert client.requests == []


def test_fetch_redownloads_when_cached_sha_differs(tmp_path):
    cached = tmp_path / "0000320193-24-000123_aapl-20240928.htm"
    cached.write_bytes(b"tampered")
    client, _ = _client(_filing_handler())
    assert seed_corpus.fetch_filing(client, ENTRY, tmp_path).read_bytes() == BODY
    assert cached.read_bytes() == BODY


def test_primary_document_name_mismatch_exits_1_showing_both(tmp_path, capsys):
    index = {"directory": {"item": [{"name": "exhibit99.htm", "type": "10-K"}]}}
    client, _ = _client(_filing_handler(index=index))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, ENTRY, tmp_path)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "exhibit99.htm" in err and "aapl-20240928.htm" in err
    assert not list(tmp_path.iterdir())


def test_sha256_mismatch_exits_1_and_caches_nothing(tmp_path, capsys):
    different = b"<html>apple 10-Q</html>"  # same length as BODY, so only the hash differs
    assert len(different) == len(BODY)
    client, _ = _client(_filing_handler(body=different))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, ENTRY, tmp_path)
    assert exc.value.code == 1
    assert "SHA-256" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


# ── EDGAR bot-protection tag (plan A21) ────────────────────────────────────

TAGGED_BODY = b"<html><body><p>apple 10-K</p>" + BOT_TAG + b"</body></html>"
CLEAN_BODY = b"<html><body><p>apple 10-K</p></body></html>"
CLEAN_ENTRY = {**ENTRY, "sha256": seed_corpus.sha256_bytes(CLEAN_BODY)}


@pytest.mark.parametrize("index_shape", ["new", "old"])
def test_tagged_document_is_stripped_size_and_hash_match_and_cached_stripped(tmp_path, index_shape):
    index = (_new_index("10-K", "aapl-20240928.htm", len(CLEAN_BODY)) if index_shape == "new" else
             {"directory": {"item": [{"name": "aapl-20240928.htm", "type": "10-K", "size": str(len(CLEAN_BODY))}]}})
    client, _ = _client(_filing_handler(index=index, body=TAGGED_BODY))
    path = seed_corpus.fetch_filing(client, CLEAN_ENTRY, tmp_path)
    assert path.read_bytes() == CLEAN_BODY  # the stripped bytes are cached, hence ingested
    assert seed_corpus.sha256_bytes(path.read_bytes()) == CLEAN_ENTRY["sha256"]


def test_untagged_document_passes_unchanged(tmp_path):
    client, _ = _client(_filing_handler(index=_new_index("10-K", "aapl-20240928.htm", len(CLEAN_BODY)),
                                        body=CLEAN_BODY))
    assert seed_corpus.fetch_filing(client, CLEAN_ENTRY, tmp_path).read_bytes() == CLEAN_BODY


def test_two_bot_protection_tags_exit_1_and_cache_nothing(tmp_path, capsys):
    body = b"<html><body><p>apple 10-K</p>" + BOT_TAG + BOT_TAG + b"</body></html>"
    client, _ = _client(_filing_handler(index=_new_index("10-K", "aapl-20240928.htm", len(CLEAN_BODY)), body=body))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, CLEAN_ENTRY, tmp_path)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "2 EDGAR bot-protection script tags found, expected 0 or 1" in err and "0000320193-24-000123" in err
    assert not list(tmp_path.iterdir())


def test_size_mismatch_after_stripping_exits_1_and_caches_nothing(tmp_path, capsys):
    client, _ = _client(_filing_handler(index=_new_index("10-K", "aapl-20240928.htm", len(CLEAN_BODY) + 1),
                                        body=TAGGED_BODY))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, CLEAN_ENTRY, tmp_path)
    assert exc.value.code == 1
    assert f"{len(CLEAN_BODY)} bytes after removing the bot-protection tag, the filing index lists " \
           f"{len(CLEAN_BODY) + 1}" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_missing_listed_size_exits_1(tmp_path, capsys):
    index = {"directory": {"item": [{"name": "aapl-20240928.htm", "type": "10-K"}]}}
    client, _ = _client(_filing_handler(index=index, body=CLEAN_BODY))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, CLEAN_ENTRY, tmp_path)
    assert exc.value.code == 1
    assert "lists no size" in capsys.readouterr().err


@pytest.mark.parametrize("other", [
    b"<script>alert(1)</script>",
    b'<script type="text/javascript" src="https://cdn.example.com/a/b/c/d.js"></script>',
    b'<script type="text/javascript"  src="/a/b"></script>',  # too few path segments
    b'<script type="text/javascript"  src="/ak9-x/a/b/c" async></script>',  # extra attribute
    b'<script type="text/javascript"  src="/ak9-x/a/b/c">var x;</script>',  # non-empty body
])
def test_other_script_tags_are_not_stripped(other):
    data = b"<html><body>" + other + b"</body></html>"
    assert seed_corpus.strip_bot_protection_tag(data, "x") == data


def test_listed_size_reads_both_index_shapes():
    assert seed_corpus.listed_size(_new_index("10-K", "a.htm", 123), "a.htm") == 123
    wrapped = {"filingDocs": {"format-files": {"files": [{"file": {"type": "10-Q", "doc": "q.htm", "size": 7}}]}}}
    assert seed_corpus.listed_size(wrapped, "q.htm") == 7
    assert seed_corpus.listed_size({"directory": {"item": [{"name": "a.htm", "size": "42"}]}}, "a.htm") == 42
    assert seed_corpus.listed_size(_new_index("10-K", "a.htm", 123), "other.htm") is None
    assert seed_corpus.listed_size({"directory": {"item": [{"name": "a.htm", "size": ""}]}}, "a.htm") is None


def test_no_primary_document_exits_1_naming_accession(tmp_path, capsys):
    client, _ = _client(_filing_handler(index={"directory": {"item": []}}))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, ENTRY, tmp_path)
    assert exc.value.code == 1
    assert "0000320193-24-000123" in capsys.readouterr().err


def test_index_404_exits_1_naming_url(tmp_path, capsys):
    client, _ = _client(_filing_handler(index_status=404))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.fetch_filing(client, ENTRY, tmp_path)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "0000320193-24-000123-index.json" in err and "404" in err


def test_fetch_corpus_returns_paths_by_document(tmp_path):
    client, _ = _client(_filing_handler())
    assert seed_corpus.fetch_corpus(client, [ENTRY], tmp_path) == {
        "AAPL_10-K_2024-09-28.htm": tmp_path / "0000320193-24-000123_aapl-20240928.htm"
    }


def test_load_corpus_validates_shape(tmp_path):
    good = tmp_path / "corpus.json"
    good.write_text(json.dumps([ENTRY]), encoding="utf-8")
    assert seed_corpus.load_corpus(good) == [ENTRY]
    for bad_text in ("not json", "[]", json.dumps([{"ticker": "AAPL"}])):
        bad = tmp_path / "bad.json"
        bad.write_text(bad_text, encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            seed_corpus.load_corpus(bad)
        assert exc.value.code == 2
    with pytest.raises(SystemExit):
        seed_corpus.load_corpus(tmp_path / "missing.json")


def test_committed_corpus_json_is_valid():
    entries = seed_corpus.load_corpus(Path(__file__).resolve().parents[2] / "evals/golden/corpus.json")
    assert len(entries) == 10
    assert {(e["ticker"], e["form"]) for e in entries} == {
        (t, f) for t in seed_corpus.TICKER_CIKS for f in seed_corpus.FORMS
    }


# ── ingestion and manifest (tests 16-18; DB-backed against fincopilot_test) ─

TEST_URL = TEST_DATABASE_URL
SYNC_TEST_URL = TEST_URL.replace("postgresql+asyncpg://", "postgresql+psycopg2://")


def _entry(i: int, form: str = "10-K") -> dict:
    body = f"<html>filing {i}</html>".encode()
    return {
        "ticker": f"T{i}", "cik": 1000 + i, "form": form, "accession": f"000000{1000 + i}-24-000001",
        "period_of_report": "2024-12-31", "filing_date": "2025-02-01",
        "primary_document": f"t{i}.htm", "sha256": seed_corpus.sha256_bytes(body),
        "document": f"T{i}_{form}_2024-12-31.htm",
    }, body


@pytest.fixture
def clerk_id():
    cid = f"eval:test-{uuid.uuid4()}"
    yield cid
    engine = create_engine(SYNC_TEST_URL)
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.clerk_user_id == cid))
    engine.dispose()


@pytest.fixture
def seed_inputs(tmp_path):
    entries, files = [], {}
    for i in range(3):
        entry, body = _entry(i, "10-K" if i % 2 == 0 else "10-Q")
        path = tmp_path / "cache" / f"{entry['accession']}_{entry['primary_document']}"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(body)
        entries.append(entry)
        files[entry["document"]] = path
    corpus = tmp_path / "corpus.json"
    corpus.write_text(json.dumps(entries), encoding="utf-8")
    return entries, files, corpus


@pytest.fixture
async def session_factory():
    engine = create_async_engine(TEST_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


class FakeIngest:
    """Stands in for ``ingest_document``: a sync call that edits the test DB like the task does."""

    def __init__(self, behaviour="ok", fail_on=1, n_chunks=3):
        self.behaviour, self.fail_on, self.n_chunks = behaviour, fail_on, n_chunks
        self.calls: list[tuple] = []
        self.versions: list[int | None] = []
        self.seen_files: list[bytes] = []

    def __call__(self, document_id, file_path, file_type, conversation_id, chunker_version=None):
        self.calls.append((document_id, file_path, file_type, conversation_id))
        self.versions.append(chunker_version)
        self.seen_files.append(Path(file_path).read_bytes())
        index = len(self.calls) - 1
        engine = create_engine(SYNC_TEST_URL)
        with engine.begin() as conn:
            doc = conn.execute(select(Document.user_id).where(Document.id == uuid.UUID(document_id))).one()
            bad = self.behaviour != "ok" and index == self.fail_on
            if bad and self.behaviour == "failed":
                conn.execute(text("UPDATE documents SET status='failed', error_message='no extractable text' WHERE id=:i"),
                             {"i": document_id})
                engine.dispose()
                return
            for c in range(self.n_chunks):
                conn.execute(DocumentChunk.__table__.insert().values(
                    id=uuid.uuid4(), document_id=uuid.UUID(document_id), user_id=doc.user_id,
                    conversation_id=uuid.UUID(conversation_id) if not (bad and self.behaviour == "stray")
                    else uuid.UUID(self.stray_conversation), chunk_index=c, content=f"chunk {c}",
                    chunker_version=chunker_version or 1,
                ))
            count = self.n_chunks + 1 if bad and self.behaviour == "count" else self.n_chunks
            conn.execute(text("UPDATE documents SET status='ready', chunk_count=:n WHERE id=:i"),
                         {"n": count, "i": document_id})
        engine.dispose()


@pytest.fixture
def fake_ingest(monkeypatch):
    def install(**kwargs):
        fake = FakeIngest(**kwargs)
        monkeypatch.setattr("app.tasks.ingestion.ingest_document", fake)
        return fake

    return install


async def _seed(session_factory, seed_inputs, clerk_id, tmp_path):
    entries, files, corpus = seed_inputs
    return await seed_corpus.seed_documents(
        session_factory, entries, files, clerk_user_id=clerk_id,
        manifest_path=tmp_path / "out" / "manifest.json", corpus_path=corpus,
    )


async def test_seed_happy_path_manifest_and_rows(session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path):
    fake = fake_ingest()
    manifest = await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    entries, files, corpus = seed_inputs

    # Test 18: manifest matches req 19 and equals the file on disk.
    assert list(manifest) == [
        "version", "corpus_sha256", "clerk_user_id", "user_id", "conversation_id",
        "seeded_at", "documents", "chunk_counts", "chunker_version", "chunker_config",
    ]
    assert manifest["version"] == 1
    assert manifest["chunker_version"] == 1 and manifest["chunker_config"] == {"window_tokens": 800, "overlap_tokens": 100}
    assert fake.versions == [1, 1, 1]  # passed explicitly, never left to the CHUNKER setting
    assert manifest["corpus_sha256"] == seed_corpus.sha256_bytes(corpus.read_bytes())
    assert manifest["clerk_user_id"] == clerk_id
    datetime.strptime(manifest["seeded_at"], "%Y-%m-%dT%H:%M:%SZ")
    assert list(manifest["documents"]) == [e["document"] for e in entries]
    assert manifest["chunk_counts"] == {e["document"]: 3 for e in entries}
    on_disk = tmp_path / "out" / "manifest.json"
    assert json.loads(on_disk.read_text(encoding="utf-8")) == manifest
    assert not list((tmp_path / "out").glob("*.tmp"))

    # In-process call: strings only, html, a temp copy that is gone afterwards.
    assert len(fake.calls) == 3
    for (doc_id, path, ftype, conv_id), entry in zip(fake.calls, entries):
        assert doc_id == manifest["documents"][entry["document"]]
        assert ftype == "html" and conv_id == manifest["conversation_id"]
        assert not os.path.exists(path)
        assert Path(path) != files[entry["document"]]
    assert all(f.exists() for f in files.values())

    # Rows follow reqs 14 and 15.
    async with session_factory() as db:
        user = (await db.execute(select(User).where(User.clerk_user_id == clerk_id))).scalar_one()
        assert user.display_name == "RAG eval" and str(user.id) == manifest["user_id"]
        convs = (await db.execute(select(Conversation).where(Conversation.user_id == user.id))).scalars().all()
        assert [c.title for c in convs] == ["RAG eval corpus v1"]
        docs = (await db.execute(select(Document).where(Document.user_id == user.id).order_by(Document.created_at))).scalars().all()
        assert [d.filename for d in docs] == [e["document"] for e in entries]
        assert [d.doc_type.value for d in docs] == ["10-K", "10-Q", "10-K"]
        assert [d.ticker for d in docs] == ["T0", "T1", "T2"]
        assert docs[0].filing_date.isoformat() == "2025-02-01"
        assert docs[0].source_url == seed_corpus.primary_document_url(entries[0])
        assert all(d.status == DocumentStatus.ready for d in docs)


async def test_failed_ingestion_exits_1_prints_message_and_stops(
    session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path, capsys
):
    fake = fake_ingest(behaviour="failed", fail_on=1)
    with pytest.raises(SystemExit) as exc:
        await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    entries = seed_inputs[0]
    assert entries[1]["document"] in err and "failed" in err and "no extractable text" in err
    assert len(fake.calls) == 2  # the third filing was never attempted
    assert not (tmp_path / "out" / "manifest.json").exists()


async def test_chunk_count_mismatch_exits_1(session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path, capsys):
    fake_ingest(behaviour="count", fail_on=0)
    with pytest.raises(SystemExit) as exc:
        await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "3 chunk rows but chunk_count is 4" in err
    assert not (tmp_path / "out" / "manifest.json").exists()


async def test_chunk_in_wrong_conversation_exits_1(
    session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path, capsys, monkeypatch
):
    fake = fake_ingest(behaviour="stray", fail_on=0)
    # The stray conversation can only exist once the eval user does, so create it
    # right after create_eval_rows and point the fake's chunks at it.
    real_create = seed_corpus.create_eval_rows

    async def create_with_stray(*args, **kwargs):
        user_id, conv_id, docs = await real_create(*args, **kwargs)
        async with session_factory() as db:
            stray = Conversation(user_id=user_id, title="stray")
            db.add(stray)
            await db.commit()
            fake.stray_conversation = str(stray.id)
        return user_id, conv_id, docs

    monkeypatch.setattr(seed_corpus, "create_eval_rows", create_with_stray)
    with pytest.raises(SystemExit) as exc:
        await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1
    assert "outside the eval user/conversation" in capsys.readouterr().err


async def test_existing_eval_user_exits_1(session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path):
    fake_ingest()
    await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    with pytest.raises(SystemExit) as exc:
        await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1


def test_manifest_write_is_atomic(tmp_path, monkeypatch):
    target = tmp_path / "manifest.json"
    seed_corpus.write_manifest(target, {"version": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1}

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(seed_corpus.os, "replace", boom)
    with pytest.raises(OSError):
        seed_corpus.write_manifest(target, {"version": 2, "documents": "partial"})
    # The previous manifest is intact and no temp file is left behind.
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 1}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["manifest.json"]

    fresh = tmp_path / "fresh" / "manifest.json"
    with pytest.raises(OSError):
        seed_corpus.write_manifest(fresh, {"version": 1})
    assert not fresh.exists() and list(fresh.parent.iterdir()) == []


def test_print_chunk_table(capsys):
    seed_corpus.print_chunk_table({"chunk_counts": {"A.htm": 12, "BB.htm": 7}})
    out = capsys.readouterr().out
    assert "A.htm" in out and "19" in out


class _FakeLog:
    def __init__(self):
        self.events = []

    def info(self, event, **kw):
        self.events.append((event, kw))


@pytest.fixture
def seed_main_fakes(monkeypatch, tmp_path):
    """``_seed_main`` with every collaborator faked: no network, DB or ingestion."""
    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    async def no_schema_problems():
        return None

    async def fake_seed_documents(session_factory, entries, files, **target):
        return {"chunk_counts": {"A.htm": 12, "B.htm": 7}}

    fake_log = _FakeLog()
    monkeypatch.setattr(seed_corpus, "check_schema", no_schema_problems)
    monkeypatch.setattr(seed_corpus, "EdgarClient", FakeClient)
    monkeypatch.setattr(seed_corpus, "fetch_corpus", lambda client, entries: {"A.htm": tmp_path / "A.htm"})
    monkeypatch.setattr(seed_corpus, "seed_documents", fake_seed_documents)
    monkeypatch.setattr(seed_corpus, "log", fake_log)
    return fake_log


async def test_seed_logs_whole_run_elapsed(seed_main_fakes, monkeypatch, capsys):
    async def go_on(*a, **kw):
        return True

    monkeypatch.setattr(seed_corpus, "prepare_seed", go_on)
    assert await seed_corpus._seed_main([{"document": "A.htm"}], reset=False) == 0
    (event, kw), = [e for e in seed_main_fakes.events if e[0] == "seed_completed"]
    assert kw["documents"] == 2 and kw["total_chunks"] == 19 and kw["smoke"] is False
    assert isinstance(kw["elapsed_s"], float) and kw["elapsed_s"] >= 0
    assert f"seed elapsed_s: {kw['elapsed_s']}" in capsys.readouterr().err


async def test_already_seeded_logs_no_seed_completed(seed_main_fakes, monkeypatch):
    async def already_seeded(*a, **kw):
        return False

    monkeypatch.setattr(seed_corpus, "prepare_seed", already_seeded)
    assert await seed_corpus._seed_main([{"document": "A.htm"}], reset=False) == 0
    assert seed_main_fakes.events == []


# ── idempotent re-run and --reset (test 19) ─────────────────────────────────

async def _prepare(session_factory, seed_inputs, clerk_id, tmp_path, *, reset=False):
    entries, _, _ = seed_inputs
    return await seed_corpus.prepare_seed(
        session_factory, entries, reset=reset, clerk_user_id=clerk_id,
        manifest_path=tmp_path / "out" / "manifest.json",
    )


async def test_rerun_on_complete_seed_is_a_no_op(
    session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path, capsys
):
    fake = fake_ingest()
    manifest = await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    capsys.readouterr()
    assert await _prepare(session_factory, seed_inputs, clerk_id, tmp_path) is False
    assert "already seeded" in capsys.readouterr().err
    assert len(fake.calls) == 3
    assert json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8")) == manifest


async def test_fresh_database_goes_on_to_seed(session_factory, seed_inputs, clerk_id, tmp_path):
    assert await _prepare(session_factory, seed_inputs, clerk_id, tmp_path) is True


async def test_rerun_on_partial_seed_exits_1(
    session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path, capsys
):
    fake_ingest(behaviour="failed", fail_on=1)
    with pytest.raises(SystemExit):
        await _seed(session_factory, seed_inputs, clerk_id, tmp_path)  # leaves user + 2 docs, no manifest
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        await _prepare(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "partial or stale seed" in err and "--reset" in err


async def test_rerun_on_stale_seed_exits_1(session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path, capsys):
    fake_ingest()
    await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    # A document that is no longer ready, or whose chunk_count drifted, makes the seed stale.
    async with session_factory() as db:
        await db.execute(text("UPDATE documents SET chunk_count = chunk_count + 1 WHERE filename = :f"),
                         {"f": seed_inputs[0][0]["document"]})
        await db.commit()
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        await _prepare(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1
    assert "--reset" in capsys.readouterr().err


async def test_seed_with_user_but_no_manifest_is_partial(
    session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path
):
    fake_ingest()
    await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    (tmp_path / "out" / "manifest.json").unlink()
    with pytest.raises(SystemExit) as exc:
        await _prepare(session_factory, seed_inputs, clerk_id, tmp_path)
    assert exc.value.code == 1


async def test_reset_deletes_only_the_eval_user(
    session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path
):
    fake_ingest()
    await _seed(session_factory, seed_inputs, clerk_id, tmp_path)

    other_clerk = f"eval:other-{uuid.uuid4()}"
    other_entries = [_entry(9)[0]]
    other_path = tmp_path / "cache" / "other.htm"
    other_path.write_bytes(_entry(9)[1])
    await seed_corpus.seed_documents(
        session_factory, other_entries, {other_entries[0]["document"]: other_path},
        clerk_user_id=other_clerk, manifest_path=tmp_path / "other-manifest.json", corpus_path=seed_inputs[2],
    )
    try:
        old_user = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))["user_id"]
        assert await _prepare(session_factory, seed_inputs, clerk_id, tmp_path, reset=True) is True
        assert not (tmp_path / "out" / "manifest.json").exists()
        async with session_factory() as db:
            assert (await db.execute(select(User).where(User.id == uuid.UUID(old_user)))).first() is None
            assert (await db.execute(select(Document).where(Document.user_id == uuid.UUID(old_user)))).first() is None
            assert (await db.execute(select(DocumentChunk).where(DocumentChunk.user_id == uuid.UUID(old_user)))).first() is None
            other = (await db.execute(select(User).where(User.clerk_user_id == other_clerk))).scalar_one()
            n_docs = (await db.execute(select(Document).where(Document.user_id == other.id))).scalars().all()
            assert len(n_docs) == 1
    finally:
        await seed_corpus.delete_eval_user(session_factory, other_clerk)


async def test_reset_then_reseed_works(session_factory, seed_inputs, clerk_id, fake_ingest, tmp_path):
    fake_ingest()
    first = await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    assert await _prepare(session_factory, seed_inputs, clerk_id, tmp_path, reset=True) is True
    second = await _seed(session_factory, seed_inputs, clerk_id, tmp_path)
    assert second["user_id"] != first["user_id"]
    assert second["chunk_counts"] == first["chunk_counts"]


def test_reset_flag_is_parsed():
    parser = seed_corpus.build_parser()
    assert parser.parse_args(["seed"]).reset is False
    assert parser.parse_args(["seed", "--reset"]).reset is True


# ── seed --smoke (test 19a) ─────────────────────────────────────────────────

REAL_CORPUS = Path(__file__).resolve().parents[2] / "evals/golden/corpus.json"


def test_smoke_selects_only_the_aapl_10k():
    chosen = seed_corpus.select_entries(seed_corpus.load_corpus(REAL_CORPUS), smoke=True)
    assert [(e["ticker"], e["form"]) for e in chosen] == [("AAPL", "10-K")]
    assert len(seed_corpus.select_entries(seed_corpus.load_corpus(REAL_CORPUS), smoke=False)) == 10


def test_smoke_exits_2_without_exactly_one_aapl_10k():
    entries = [_entry(1)[0]]
    with pytest.raises(SystemExit) as exc:
        seed_corpus.select_entries(entries, smoke=True)
    assert exc.value.code == 2


def test_seed_target_constants():
    assert seed_corpus.seed_target(False) == {
        "clerk_user_id": "eval:rag-golden-v1",
        "conversation_title": "RAG eval corpus v1",
        "manifest_path": Path("evals/golden/manifest.json"),
    }
    assert seed_corpus.seed_target(True) == {
        "clerk_user_id": "eval:rag-golden-v1-smoke",
        "conversation_title": "RAG eval smoke v1",
        "manifest_path": Path("evals/golden/manifest.smoke.json"),
    }


def test_smoke_flag_is_parsed_and_independent():
    parser = seed_corpus.build_parser()
    args = parser.parse_args(["seed", "--smoke", "--reset"])
    assert args.smoke is True and args.reset is True
    assert parser.parse_args(["seed"]).smoke is False
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["seed", "--smoke", "--allow-production"])
    assert exc.value.code == 2


@pytest.fixture
async def clean_eval_users(session_factory):
    """The fixed eval clerk ids exist only in the test DB here; remove them around each test."""
    ids = (seed_corpus.EVAL_CLERK_USER_ID, seed_corpus.SMOKE_CLERK_USER_ID,
           seed_corpus.V2_CLERK_USER_ID, seed_corpus.SMOKE_V2_CLERK_USER_ID)
    for cid in ids:
        await seed_corpus.delete_eval_user(session_factory, cid)
    yield
    for cid in ids:
        await seed_corpus.delete_eval_user(session_factory, cid)


async def _seed_target(session_factory, entries, tmp_path, corpus, smoke, chunker="v1"):
    chosen = seed_corpus.select_entries(entries, smoke)
    files = {}
    for e in chosen:
        path = tmp_path / f"{e['document']}.src"
        path.write_bytes(b"x")
        files[e["document"]] = path
    target = seed_corpus.seed_target(smoke, chunker)
    target["manifest_path"] = tmp_path / target["manifest_path"].name
    return await seed_corpus.seed_documents(session_factory, chosen, files, corpus_path=corpus,
                                            chunker_version=seed_corpus.CHUNKERS[chunker], **target), target


async def test_smoke_seed_ingests_one_filing_into_its_own_user(
    session_factory, fake_ingest, tmp_path, clean_eval_users
):
    fake = fake_ingest()
    real = seed_corpus.load_corpus(REAL_CORPUS)
    manifest, target = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=True)
    assert len(fake.calls) == 1
    assert manifest["clerk_user_id"] == "eval:rag-golden-v1-smoke"
    assert list(manifest["documents"]) == ["AAPL_10-K_2026-09-26.htm"]
    assert list(manifest["chunk_counts"]) == ["AAPL_10-K_2026-09-26.htm"]
    assert json.loads(target["manifest_path"].read_text(encoding="utf-8")) == manifest
    assert target["manifest_path"].name == "manifest.smoke.json"
    async with session_factory() as db:
        conv = (await db.execute(select(Conversation).where(Conversation.id == uuid.UUID(manifest["conversation_id"])))).scalar_one()
        assert conv.title == "RAG eval smoke v1"
        assert (await db.execute(select(User).where(User.clerk_user_id == "eval:rag-golden-v1"))).first() is None


async def test_smoke_and_full_resets_never_touch_each_other(
    session_factory, fake_ingest, tmp_path, clean_eval_users
):
    fake_ingest()
    real = seed_corpus.load_corpus(REAL_CORPUS)
    full, full_target = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=False)
    smoke, smoke_target = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=True)
    assert len(full["documents"]) == 10 and len(smoke["documents"]) == 1

    async def counts(user_id):
        async with session_factory() as db:
            docs = (await db.execute(select(Document).where(Document.user_id == uuid.UUID(user_id)))).scalars().all()
            chunks = (await db.execute(select(DocumentChunk).where(DocumentChunk.user_id == uuid.UUID(user_id)))).scalars().all()
            return len(docs), len(chunks)

    # --smoke --reset removes only the smoke user.
    assert await seed_corpus.prepare_seed(
        session_factory, seed_corpus.select_entries(real, True), reset=True, **{
            k: v for k, v in smoke_target.items() if k != "conversation_title"}) is True
    assert await counts(smoke["user_id"]) == (0, 0)
    assert await counts(full["user_id"]) == (10, 30)

    # And a full --reset leaves a reseeded smoke user alone.
    smoke2, _ = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=True)
    assert await seed_corpus.prepare_seed(
        session_factory, real, reset=True, **{k: v for k, v in full_target.items() if k != "conversation_title"}) is True
    assert await counts(full["user_id"]) == (0, 0)
    assert await counts(smoke2["user_id"]) == (1, 3)


# ── seed --chunker (ingestion v2 plan S7-4a; reqs 48, 50) ─────────────────────

def test_v2_seed_targets_and_flag():
    assert seed_corpus.seed_target(False, "v2") == {
        "clerk_user_id": "eval:rag-golden-v1-chunker-v2", "conversation_title": "RAG eval corpus v1 (chunker v2)",
        "manifest_path": Path("evals/golden/manifest.v2.json")}
    assert seed_corpus.seed_target(True, "v2")["manifest_path"] == Path("evals/golden/manifest.smoke.v2.json")
    assert seed_corpus.seed_target(True, "v2")["clerk_user_id"] != seed_corpus.SMOKE_CLERK_USER_ID
    parser = seed_corpus.build_parser()
    assert parser.parse_args(["seed"]).chunker == "v1" and parser.parse_args(["seed", "--chunker", "v2"]).chunker == "v2"
    with pytest.raises(SystemExit):
        parser.parse_args(["seed", "--chunker", "v3"])


async def test_v2_seed_never_touches_the_v1_user_conversation_or_manifest(
    session_factory, fake_ingest, tmp_path, clean_eval_users
):
    from app.ingestion.v2.config import ChunkerConfig

    fake = fake_ingest()
    real = seed_corpus.load_corpus(REAL_CORPUS)
    v1, v1_target = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=False)
    v1_bytes = v1_target["manifest_path"].read_bytes()
    v2, v2_target = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=False, chunker="v2")
    assert fake.versions == [1] * 10 + [2] * 10
    assert v2_target["manifest_path"].name == "manifest.v2.json" and v1_target["manifest_path"].read_bytes() == v1_bytes
    assert v2["clerk_user_id"] == "eval:rag-golden-v1-chunker-v2" and v2["user_id"] != v1["user_id"]
    assert v2["conversation_id"] != v1["conversation_id"]
    assert (v2["chunker_version"], v2["chunker_config"]) == (2, ChunkerConfig.from_settings().as_dict())
    async with session_factory() as db:
        assert await verify_manifest(db, v1) == [] and await verify_manifest(db, v2) == []
        assert await verify_manifest(db, {**v2, "chunker_version": 1})  # each corpus has only its own version

    # --chunker v2 --reset removes only the v2 user and manifest.
    assert await seed_corpus.prepare_seed(
        session_factory, real, reset=True, chunker_version=2,
        **{k: v for k, v in v2_target.items() if k != "conversation_title"}) is True
    assert not v2_target["manifest_path"].exists() and v1_target["manifest_path"].read_bytes() == v1_bytes
    async with session_factory() as db:
        assert await verify_manifest(db, v1) == []
        assert (await db.execute(select(User).where(User.clerk_user_id == seed_corpus.V2_CLERK_USER_ID))).first() is None


async def test_rerun_of_a_complete_v2_seed_is_a_no_op_and_a_v1_manifest_is_not_complete_for_v2(
    session_factory, fake_ingest, tmp_path, clean_eval_users
):
    fake_ingest()
    real = seed_corpus.load_corpus(REAL_CORPUS)
    _, target = await _seed_target(session_factory, real, tmp_path, REAL_CORPUS, smoke=False, chunker="v2")
    args = {k: v for k, v in target.items() if k != "conversation_title"}
    assert await seed_corpus.prepare_seed(session_factory, real, reset=False, chunker_version=2, **args) is False
    assert not await seed_corpus.is_fully_seeded(session_factory, target["clerk_user_id"], target["manifest_path"],
                                                 real, chunker_version=1)