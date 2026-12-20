"""Pin, download and seed the EDGAR eval corpus (spec reqs 9-22, 79a).

Subcommands (run from ``backend/``):

- ``python -m evals.seed_corpus resolve [--write]`` picks each ticker's latest 10-K
  and 10-Q from EDGAR and prints (or writes) ``evals/golden/corpus.json``.
- ``python -m evals.seed_corpus seed [--reset] [--smoke] [--chunker {v1,v2}]`` downloads,
  verifies and ingests the pinned corpus into the eval user's conversation; ``v2``
  (ingestion v2 req 48) has its own user, conversation and ``manifest.v2.json``.

Only ``app.config`` may be imported at module level; everything else under ``app``
is imported after ``bootstrap()`` (spec req 3).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import httpx
import structlog

from evals.common import EXIT_FAILURE, EXIT_OK, bootstrap, fail

# ── Corpus definition (spec req 9) ─────────────────────────────────────────

# Fixed ticker list with SEC CIKs; ``resolve`` cross-checks each against the
# ``tickers`` field of the EDGAR submissions JSON.
TICKER_CIKS: dict[str, int] = {
    "AAPL": 320193,
    "MSFT": 789019,
    "NVDA": 1045810,
    "JPM": 19617,
    "XOM": 34088,
}
FORMS = ("10-K", "10-Q")

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession_nodash}"

CORPUS_PATH = Path("evals/golden/corpus.json")

CORPUS_ENTRY_KEYS = (
    "ticker",
    "cik",
    "form",
    "accession",
    "period_of_report",
    "filing_date",
    "primary_document",
    "sha256",
    "document",
)


def accession_nodash(accession: str) -> str:
    return accession.replace("-", "")


def index_url(entry: dict[str, Any]) -> str:
    """The filing index JSON URL (spec req 11; same pattern as ``sec_filing.py``)."""
    base = ARCHIVES_URL.format(cik=entry["cik"], accession_nodash=accession_nodash(entry["accession"]))
    return f"{base}/{entry['accession']}-index.json"


def primary_document_url(entry: dict[str, Any]) -> str:
    base = ARCHIVES_URL.format(cik=entry["cik"], accession_nodash=accession_nodash(entry["accession"]))
    return f"{base}/{entry['primary_document']}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── EDGAR client (spec req 12; edge case "EDGAR returns 403 or 429") ───────

class EdgarClient:
    """Sequential EDGAR fetches, at least 0.2 s apart, with 403/429 back-off.

    A 403 or 429 is retried after 2, 4 and 8 s. If the fourth attempt still gets
    one, or any request fails otherwise, the process exits 1 naming the URL and
    the status. ``sleep`` and ``clock`` are injectable for tests.
    """

    MIN_INTERVAL_S = 0.2
    RETRY_DELAYS_S = (2, 4, 8)
    RETRY_STATUSES = frozenset({403, 429})
    TIMEOUT_S = 30.0

    def __init__(
        self,
        *,
        user_agent: str | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if user_agent is None:
            # Import app.tools first: importing app.services.sec_edgar on its own hits
            # the existing cycle sec_edgar -> app.tools -> document_finder -> sec_edgar.
            import app.tools  # noqa: F401
            from app.services.sec_edgar import edgar_user_agent

            user_agent = edgar_user_agent()
        self._http = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=self.TIMEOUT_S,
            transport=transport,
            follow_redirects=True,
        )
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.requests: list[str] = []

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> EdgarClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _space(self) -> None:
        if self._last_request is not None:
            wait = self.MIN_INTERVAL_S - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def get(self, url: str) -> httpx.Response:
        """GET ``url``. A 403/429 response, or a connection/DNS/timeout error, is retried
        after 2, 4 and 8 s; anything else that is not HTTP 200 exits 1."""
        for attempt in range(len(self.RETRY_DELAYS_S) + 1):
            self._space()
            self.requests.append(url)
            can_retry = attempt < len(self.RETRY_DELAYS_S)
            try:
                resp = self._http.get(url)
            except httpx.TransportError as exc:
                if can_retry:
                    self._sleep(self.RETRY_DELAYS_S[attempt])
                    continue
                fail(f"EDGAR request failed: {url}: {type(exc).__name__}: {exc}", EXIT_FAILURE)
            except httpx.HTTPError as exc:
                fail(f"EDGAR request failed: {url}: {type(exc).__name__}: {exc}", EXIT_FAILURE)
            if resp.status_code in self.RETRY_STATUSES and can_retry:
                self._sleep(self.RETRY_DELAYS_S[attempt])
                continue
            if resp.status_code != 200:
                fail(f"EDGAR request failed: {url} returned HTTP {resp.status_code}", EXIT_FAILURE)
            return resp
        raise AssertionError("unreachable")  # pragma: no cover

    def get_json(self, url: str) -> Any:
        resp = self.get(url)
        try:
            return resp.json()
        except ValueError as exc:
            fail(f"EDGAR returned invalid JSON: {url}: {exc}", EXIT_FAILURE)

    def get_bytes(self, url: str) -> bytes:
        return self.get(url).content


# ── resolve (spec reqs 9, 10) ──────────────────────────────────────────────

def _pick_filing(recent: dict[str, list], form: str) -> int | None:
    """Index of the first ``form`` filing in ``filings.recent`` array order."""
    return next((i for i, f in enumerate(recent.get("form", [])) if f == form), None)


def resolve_corpus(client: EdgarClient, tickers: dict[str, int] = TICKER_CIKS) -> list[dict[str, Any]]:
    """Build the corpus entries: per ticker, the first 10-K and first 10-Q in
    ``filings.recent`` (most recent first), each pinned by accession and SHA-256.

    Downloads each filing index and primary document, and hashes the document after
    removing EDGAR's bot-protection tag and checking the index-listed size (plan A21).
    Exits 1 when a ticker has no such filing or the submissions JSON does not belong
    to the expected ticker.
    """
    entries: list[dict[str, Any]] = []
    for ticker, cik in tickers.items():
        submissions = client.get_json(SUBMISSIONS_URL.format(cik=cik))
        # EDGAR can leave ``tickers`` empty (XOM's is), so only a non-empty list that
        # lacks the ticker counts as a mismatch.
        listed = submissions.get("tickers")
        if listed and ticker not in listed:
            fail(f"EDGAR CIK {cik} lists tickers {listed}, expected {ticker}", EXIT_FAILURE)
        recent = submissions.get("filings", {}).get("recent", {})
        for form in FORMS:
            i = _pick_filing(recent, form)
            if i is None:
                fail(f"no {form} in EDGAR filings.recent for {ticker} (CIK {cik})", EXIT_FAILURE)
            try:
                accession = recent["accessionNumber"][i]
                period = recent["reportDate"][i]
                filing_date = recent["filingDate"][i]
                primary = recent["primaryDocument"][i]
            except (KeyError, IndexError) as exc:
                fail(f"EDGAR submissions for {ticker} lack field {exc} at index {i}", EXIT_FAILURE)
            if not (accession and period and filing_date and primary):
                fail(f"EDGAR {form} for {ticker} ({accession}) has an empty field", EXIT_FAILURE)
            entry: dict[str, Any] = {
                "ticker": ticker,
                "cik": cik,
                "form": form,
                "accession": accession,
                "period_of_report": period,
                "filing_date": filing_date,
                "primary_document": primary,
            }
            entry["sha256"] = sha256_bytes(download_primary_document(client, entry))
            entry["document"] = f"{ticker}_{form}_{period}.htm"
            entries.append({key: entry[key] for key in CORPUS_ENTRY_KEYS})
    return entries


# ── seed: preconditions (spec reqs 12, 20, 21) ─────────────────────────────

CACHE_DIR = Path("evals/golden/cache")
FORBIDDEN_DB_NAMES = frozenset({"fincopilot_test"})
# Per-worktree test databases (model-migration spec D5; same pattern as tests/_db.py).
TEST_DB_NAME_RE = re.compile(r"^fincopilot_test(_[a-z0-9]+)?$")
SCHEMA_COLUMN = ("document_chunks", "content_tsv")
SCHEMA_INDEX = "ix_document_chunks_embedding_hnsw"
# Migration 0012 (retrieval v2 reqs 65-67, plan S2-2): the chunk filter columns and index.
FILTER_COLUMNS = (("document_chunks", "ticker"), ("document_chunks", "form_type"))
FILTER_INDEX = "ix_document_chunks_conv_ticker_form"
# Migration 0013 (ingestion v2 reqs 30-31, 49; plan S1-2): chunker, section, fiscal and
# header columns, the fiscal index and the retained-upload table.
CHUNKER_COLUMNS = (
    *(("document_chunks", c) for c in (
        "chunker_version", "chunk_type", "section", "fiscal_year", "fiscal_period", "context_header",
    )),
    *(("documents", c) for c in ("fiscal_year", "fiscal_period", "period_end", "chunker_version")),
)
FISCAL_INDEX = "ix_document_chunks_conv_fiscal"
REQUIRED_COLUMNS = (SCHEMA_COLUMN, *FILTER_COLUMNS, *CHUNKER_COLUMNS)
REQUIRED_INDEXES = (SCHEMA_INDEX, FILTER_INDEX, FISCAL_INDEX)
REQUIRED_TABLES = ("document_sources",)


def database_name(url: str) -> str | None:
    from sqlalchemy.engine import make_url

    return make_url(url).database


def check_environment() -> None:
    """Exit 2 for a production environment, the test database, or a missing contact email.

    No flag or environment variable overrides any of these (spec reqs 12, 20).
    """
    from app.config import settings

    if settings.APP_ENV == "production":
        fail("refusing to seed: APP_ENV is production; eval rows never go to production")
    name = database_name(settings.DATABASE_URL)
    if name in FORBIDDEN_DB_NAMES or (name is not None and TEST_DB_NAME_RE.fullmatch(name)):
        fail(f"refusing to seed database {name!r}: the test suite drops its schema")
    _require_contact_email()


async def schema_problems(db: Any) -> list[str]:
    """What is missing for the schema to be at head (spec req 21; retrieval v2 plan S2-2;
    ingestion v2 req 49): the ``content_tsv``, ``ticker`` and ``form_type`` columns, the
    HNSW index, the 0012 filter index, and the 0013 columns, index and table."""
    from sqlalchemy import text

    problems: list[str] = []
    for table in REQUIRED_TABLES:
        has_table = (
            await db.execute(
                text(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() "
                    "AND table_name = :t"
                ),
                {"t": table},
            )
        ).first()
        if has_table is None:
            problems.append(f"table {table} is missing")
    for table, column in REQUIRED_COLUMNS:
        has_column = (
            await db.execute(
                text(
                    "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = :t AND column_name = :c"
                ),
                {"t": table, "c": column},
            )
        ).first()
        if has_column is None:
            problems.append(f"column {table}.{column} is missing")
    for index in REQUIRED_INDEXES:
        has_index = (
            await db.execute(text("SELECT 1 FROM pg_indexes WHERE indexname = :i"), {"i": index})
        ).first()
        if has_index is None:
            problems.append(f"index {index} is missing")
    return problems


async def check_schema() -> None:
    """Exit 2 with "run `alembic upgrade head`" unless the schema is at head (spec req 21)."""
    from app.database import AsyncSessionFactory

    async with AsyncSessionFactory() as db:
        problems = await schema_problems(db)
    if problems:
        fail("schema is not at head (" + "; ".join(problems) + "); run `alembic upgrade head`")


# ── seed: download and verify (spec reqs 11, 13) ───────────────────────────

def load_corpus(path: Path = CORPUS_PATH) -> list[dict[str, Any]]:
    """Read ``corpus.json``; exit 2 when it is missing, unreadable or malformed."""
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read {path}: {exc} (run `python -m evals.seed_corpus resolve --write`)")
    ok = isinstance(entries, list) and entries and all(
        isinstance(e, dict) and all(k in e for k in CORPUS_ENTRY_KEYS) for e in entries
    )
    if not ok:
        fail(f"{path} is not a list of corpus entries with keys {', '.join(CORPUS_ENTRY_KEYS)}")
    return entries


def cache_path(entry: dict[str, Any], cache_dir: Path = CACHE_DIR) -> Path:
    return cache_dir / f"{entry['accession']}_{entry['primary_document']}"


def find_primary_document_url(index_data: dict[str, Any], entry: dict[str, Any]) -> str:
    """``find_primary_document`` for the entry's filing; exits 1 naming the accession on failure."""
    import app.tools  # noqa: F401 - must come first, see EdgarClient.__init__
    from app.services.sec_edgar import find_primary_document
    from app.tools.base import ToolUpstreamError

    try:
        return find_primary_document(index_data, entry["cik"], accession_nodash(entry["accession"]))
    except ToolUpstreamError as exc:
        fail(f"no primary document for accession {entry['accession']}: {exc}", EXIT_FAILURE)


# EDGAR's CDN (Akamai bot protection) appends one tag of exactly this form to served
# filing HTML, e.g.
#   <script type="text/javascript"  src="/ak9-uWlctC/eFZI/hMGBCf/a9YuDVk4tNhbp6/UApRcXVcJg/a34A/UmkfViY"></script>
# Its path token rotates, so the raw bytes (and their SHA-256) change over time while
# the filing does not (plan A21). Only this shape matches: that exact ``type``
# attribute, a root-relative ``src`` of at least four URL-safe path segments, no other
# attribute and an empty body. Any other <script> is left alone, and the index-size
# check below then fails.
BOT_PROTECTION_TAG = re.compile(
    rb'<script type="text/javascript"\s+src="/(?:[A-Za-z0-9_-]+/){3,}[A-Za-z0-9_-]+"></script>'
)


def strip_bot_protection_tag(data: bytes, where: str) -> bytes:
    """Remove EDGAR's injected bot-protection tag. 0 matches: unchanged; 1: removed;
    more than 1: exit 1 rather than guess which one is the injection."""
    matches = list(BOT_PROTECTION_TAG.finditer(data))
    if len(matches) > 1:
        fail(
            f"{where}: {len(matches)} EDGAR bot-protection script tags found, expected 0 or 1; "
            "refusing to guess which to strip",
            EXIT_FAILURE,
        )
    if not matches:
        return data
    return data[: matches[0].start()] + data[matches[0].end():]


def listed_size(index_data: dict[str, Any], primary_document: str) -> int | None:
    """The size EDGAR's filing index lists for ``primary_document``, in either index
    shape (``filingDocs.format-files`` or ``directory.item``); ``None`` if absent."""
    files = ((index_data.get("filingDocs") or {}).get("format-files") or {}).get("files") or []
    candidates = []
    for f in files:
        f = f.get("file", f) if isinstance(f, dict) else {}
        if isinstance(f, dict) and f.get("doc") == primary_document:
            candidates.append(f.get("size"))
    for item in (index_data.get("directory") or {}).get("item") or []:
        if isinstance(item, dict) and item.get("name") == primary_document:
            candidates.append(item.get("size"))
    for size in candidates:
        try:
            return int(size)
        except (TypeError, ValueError):
            continue
    return None


def download_primary_document(client: EdgarClient, entry: dict[str, Any]) -> bytes:
    """Fetch the filing index and the primary document; return the document's bytes
    with the bot-protection tag removed.

    Exits 1 when the index's primary document is not the pinned filename (req 11), when
    more than one bot-protection tag is found, or when the stripped size differs from
    the size the index lists (plan A21).
    """
    index_data = client.get_json(index_url(entry))
    url = find_primary_document_url(index_data, entry)
    found = url.rsplit("/", 1)[-1]
    if found != entry["primary_document"]:
        fail(
            f"{entry['accession']}: find_primary_document returned {found!r}, "
            f"corpus.json pins {entry['primary_document']!r}",
            EXIT_FAILURE,
        )
    where = f"{entry['accession']} {entry['primary_document']}"
    data = strip_bot_protection_tag(client.get_bytes(url), where)
    size = listed_size(index_data, entry["primary_document"])
    if size is None:
        fail(f"{where}: the filing index lists no size for the primary document", EXIT_FAILURE)
    if len(data) != size:
        fail(
            f"{where}: {len(data)} bytes after removing the bot-protection tag, "
            f"the filing index lists {size}",
            EXIT_FAILURE,
        )
    return data


def fetch_filing(client: EdgarClient, entry: dict[str, Any], cache_dir: Path = CACHE_DIR) -> Path:
    """Return the cached, SHA-verified primary document of one corpus entry.

    A cached file is used only if its SHA-256 equals ``corpus.json``'s (req 13). Otherwise
    the filing index is fetched and its primary document must have the pinned filename
    (req 11); the downloaded bytes, with EDGAR's bot-protection tag removed, must have
    the index-listed size and the pinned SHA-256 (plan A21), or the process exits 1.
    The stripped bytes are what is cached and ingested.
    """
    path = cache_path(entry, cache_dir)
    if path.is_file() and sha256_bytes(path.read_bytes()) == entry["sha256"]:
        return path

    data = download_primary_document(client, entry)
    actual = sha256_bytes(data)
    if actual != entry["sha256"]:
        fail(
            f"{entry['accession']} {entry['primary_document']}: SHA-256 is {actual}, "
            f"corpus.json pins {entry['sha256']}",
            EXIT_FAILURE,
        )
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return path


def fetch_corpus(
    client: EdgarClient, entries: list[dict[str, Any]], cache_dir: Path = CACHE_DIR
) -> dict[str, Path]:
    """Fetch every entry in corpus order; returns ``{document filename: cached path}``."""
    return {e["document"]: fetch_filing(client, e, cache_dir) for e in entries}


# ── seed: ingestion and manifest (spec reqs 14-19, 84) ──────────────────────

EVAL_CLERK_USER_ID = "eval:rag-golden-v1"
EVAL_DISPLAY_NAME = "RAG eval"
EVAL_CONVERSATION_TITLE = "RAG eval corpus v1"
MANIFEST_PATH = Path("evals/golden/manifest.json")
MANIFEST_VERSION = 1

# Smoke seed (spec req 79a): the AAPL 10-K only, in its own user, conversation and manifest.
SMOKE_CLERK_USER_ID = "eval:rag-golden-v1-smoke"
SMOKE_CONVERSATION_TITLE = "RAG eval smoke v1"
SMOKE_MANIFEST_PATH = Path("evals/golden/manifest.smoke.json")
SMOKE_TICKER, SMOKE_FORM = "AAPL", "10-K"

# Ingestion v2 (plan S7-4a; reqs 48, 50): a v2 seed has its own users, conversations and
# manifests, so it never touches the v1 corpus.
CHUNKERS = {"v1": 1, "v2": 2}
V2_CLERK_USER_ID = "eval:rag-golden-v1-chunker-v2"
V2_CONVERSATION_TITLE = "RAG eval corpus v1 (chunker v2)"
V2_MANIFEST_PATH = Path("evals/golden/manifest.v2.json")
SMOKE_V2_CLERK_USER_ID = "eval:rag-golden-v1-smoke-chunker-v2"
SMOKE_V2_CONVERSATION_TITLE = "RAG eval smoke v1 (chunker v2)"
SMOKE_V2_MANIFEST_PATH = Path("evals/golden/manifest.smoke.v2.json")
V1_CHUNKER_CONFIG = {"window_tokens": 800, "overlap_tokens": 100}  # v1's fixed sliding window


def chunker_config(version: int) -> dict[str, int]:
    """The chunker configuration a seed of *version* uses, as recorded in its manifest (A11)."""
    if version == 1:
        return dict(V1_CHUNKER_CONFIG)
    from app.ingestion.v2.config import ChunkerConfig

    return ChunkerConfig.from_settings().as_dict()


def select_entries(entries: list[dict[str, Any]], smoke: bool) -> list[dict[str, Any]]:
    """All entries, or for ``--smoke`` only the AAPL 10-K (exits 2 if corpus.json lacks it)."""
    if not smoke:
        return entries
    chosen = [e for e in entries if e["ticker"] == SMOKE_TICKER and e["form"] == SMOKE_FORM]
    if len(chosen) != 1:
        fail(f"corpus.json must hold exactly one {SMOKE_TICKER} {SMOKE_FORM} for --smoke, found {len(chosen)}")
    return chosen


def seed_target(smoke: bool, chunker: str = "v1") -> dict[str, Any]:
    """The user, conversation title and manifest path a seed run writes to."""
    if chunker == "v2":
        return {
            "clerk_user_id": SMOKE_V2_CLERK_USER_ID if smoke else V2_CLERK_USER_ID,
            "conversation_title": SMOKE_V2_CONVERSATION_TITLE if smoke else V2_CONVERSATION_TITLE,
            "manifest_path": SMOKE_V2_MANIFEST_PATH if smoke else V2_MANIFEST_PATH,
        }
    if smoke:
        return {
            "clerk_user_id": SMOKE_CLERK_USER_ID,
            "conversation_title": SMOKE_CONVERSATION_TITLE,
            "manifest_path": SMOKE_MANIFEST_PATH,
        }
    return {
        "clerk_user_id": EVAL_CLERK_USER_ID,
        "conversation_title": EVAL_CONVERSATION_TITLE,
        "manifest_path": MANIFEST_PATH,
    }

log = structlog.get_logger("evals.seed_corpus")


def corpus_sha256(path: Path = CORPUS_PATH) -> str:
    return sha256_bytes(path.read_bytes())


def seed_failed(document: str, reason: str, *, status: str | None = None, error: str | None = None) -> NoReturn:
    """Log ``seed_failed``, print what went wrong and exit 1 (spec req 17, edge cases)."""
    log.error("seed_failed", document=document, status=status, error=error or reason)
    detail = f" (status={status}, error_message={error})" if status is not None else ""
    fail(f"{document}: {reason}{detail}", EXIT_FAILURE)


async def create_eval_rows(
    session_factory: Any,
    entries: list[dict[str, Any]],
    *,
    clerk_user_id: str,
    conversation_title: str,
) -> tuple[uuid.UUID, uuid.UUID, dict[str, uuid.UUID]]:
    """Create the eval user, one conversation and a ``pending`` Document per entry (reqs 14, 15).

    Exits 1 if the eval user already exists; ``prepare_seed`` decides about that first.
    """
    from datetime import date

    from sqlalchemy import select

    from app.models.conversation import Conversation
    from app.models.document import Document, DocumentStatus, DocumentType
    from app.models.user import User

    doc_types = {"10-K": DocumentType.filing_10k, "10-Q": DocumentType.filing_10q}
    async with session_factory() as db:
        existing = (await db.execute(select(User.id).where(User.clerk_user_id == clerk_user_id))).first()
        if existing is not None:
            fail(f"eval user {clerk_user_id!r} already exists; seeding again needs --reset", EXIT_FAILURE)
        user = User(clerk_user_id=clerk_user_id, display_name=EVAL_DISPLAY_NAME)
        db.add(user)
        await db.flush()
        conversation = Conversation(user_id=user.id, title=conversation_title)
        db.add(conversation)
        await db.flush()
        docs: dict[str, uuid.UUID] = {}
        for e in entries:
            doc = Document(
                user_id=user.id,
                conversation_id=conversation.id,
                filename=e["document"],
                doc_type=doc_types[e["form"]],
                ticker=e["ticker"],
                filing_date=date.fromisoformat(e["filing_date"]),
                source_url=primary_document_url(e),
                status=DocumentStatus.pending,
            )
            db.add(doc)
            await db.flush()
            docs[e["document"]] = doc.id
        await db.commit()
        return user.id, conversation.id, docs


def run_ingestion(document_id: uuid.UUID, source: Path, conversation_id: uuid.UUID, chunker_version: int = 1) -> None:
    """Call the production ``ingest_document`` task body directly (no Celery, no broker).

    Runs in a worker thread. The task reads a file path and may delete it, so it gets a
    fresh copy; the cached download is never touched. It swallows its own failures, so
    callers must re-read the Document afterwards. ``chunker_version`` is passed explicitly,
    so the ``CHUNKER`` setting never decides which corpus a seed builds.
    """
    from app.tasks import ingestion

    fd, tmp_name = tempfile.mkstemp(suffix=".htm", prefix="eval-seed-")
    os.close(fd)
    try:
        shutil.copyfile(source, tmp_name)
        ingestion.ingest_document(str(document_id), tmp_name, "html", str(conversation_id),
                                  chunker_version=chunker_version)
    finally:
        try:
            os.remove(tmp_name)
        except FileNotFoundError:
            pass


async def verify_ingested(
    session_factory: Any,
    document: str,
    document_id: uuid.UUID,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> int:
    """Re-read the Document in a new session and return its chunk count, or exit 1 (req 17)."""
    from sqlalchemy import func, select

    from app.models.document import Document, DocumentChunk, DocumentStatus

    async with session_factory() as db:
        doc = await db.get(Document, document_id)
        if doc is None:
            seed_failed(document, "document row vanished after ingestion")
        status = getattr(doc.status, "value", doc.status)
        if doc.status != DocumentStatus.ready:
            seed_failed(document, "ingestion did not reach ready", status=status, error=doc.error_message)
        if not doc.chunk_count or doc.chunk_count < 1:
            seed_failed(document, f"chunk_count is {doc.chunk_count}", status=status, error=doc.error_message)
        rows = (
            await db.execute(select(func.count()).select_from(DocumentChunk).where(DocumentChunk.document_id == document_id))
        ).scalar_one()
        if rows != doc.chunk_count:
            seed_failed(document, f"{rows} chunk rows but chunk_count is {doc.chunk_count}", status=status)
        stray = (
            await db.execute(
                select(func.count())
                .select_from(DocumentChunk)
                .where(
                    DocumentChunk.document_id == document_id,
                    (DocumentChunk.conversation_id != conversation_id) | (DocumentChunk.user_id != user_id),
                )
            )
        ).scalar_one()
        if stray:
            seed_failed(document, f"{stray} chunks are outside the eval user/conversation", status=status)
        return int(doc.chunk_count)


def write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    """Write ``manifest`` atomically: a temp file in the same directory, then a rename (req 19)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def delete_eval_user(session_factory: Any, clerk_user_id: str) -> int:
    """Delete only the users row with ``clerk_user_id``; DB-level ON DELETE CASCADE removes its
    conversation, documents and chunks (spec req 22). Returns the number of users deleted."""
    from sqlalchemy import delete

    from app.models.user import User

    async with session_factory() as db:
        result = await db.execute(delete(User).where(User.clerk_user_id == clerk_user_id))
        await db.commit()
        return result.rowcount or 0


async def is_fully_seeded(
    session_factory: Any, clerk_user_id: str, manifest_path: Path, entries: list[dict[str, Any]],
    chunker_version: int = 1,
) -> bool:
    """True when the manifest exists and every corpus document is ``ready`` with the
    recorded ``chunk_count``, in the manifest's own user (spec edge case "already seeded")."""
    from sqlalchemy import select

    from app.models.document import Document, DocumentStatus
    from app.models.user import User

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        documents = manifest["documents"]
        chunk_counts = manifest["chunk_counts"]
        user_id = uuid.UUID(manifest["user_id"])
        if manifest["clerk_user_id"] != clerk_user_id or manifest.get("chunker_version", 1) != chunker_version:
            return False
        if set(documents) != {e["document"] for e in entries} or set(chunk_counts) != set(documents):
            return False
        doc_ids = {name: uuid.UUID(doc_id) for name, doc_id in documents.items()}
    except (OSError, ValueError, KeyError, TypeError):
        return False
    async with session_factory() as db:
        owner = (await db.execute(select(User.id).where(User.clerk_user_id == clerk_user_id))).scalar_one_or_none()
        if owner != user_id:
            return False
        rows = (await db.execute(select(Document).where(Document.id.in_(list(doc_ids.values()))))).scalars().all()
    by_id = {d.id: d for d in rows}
    for name, doc_id in doc_ids.items():
        doc = by_id.get(doc_id)
        if (
            doc is None
            or doc.user_id != owner
            or doc.status != DocumentStatus.ready
            or doc.chunk_count != chunk_counts[name]
        ):
            return False
    return True


async def eval_user_exists(session_factory: Any, clerk_user_id: str) -> bool:
    from sqlalchemy import select

    from app.models.user import User

    async with session_factory() as db:
        return (await db.execute(select(User.id).where(User.clerk_user_id == clerk_user_id))).first() is not None


async def prepare_seed(
    session_factory: Any,
    entries: list[dict[str, Any]],
    *,
    reset: bool,
    clerk_user_id: str = EVAL_CLERK_USER_ID,
    manifest_path: Path = MANIFEST_PATH,
    chunker_version: int = 1,
) -> bool:
    """Decide what to do about an existing eval user. Returns True when seeding should go on.

    - ``reset``: delete that one user (and, by cascade, its rows), remove a stale manifest, go on.
    - no user: go on.
    - user exists and the seed is complete: print "already seeded", return False (exit 0).
    - user exists otherwise: exit 1 "partial or stale seed -- rerun with --reset".
    """
    if reset:
        deleted = await delete_eval_user(session_factory, clerk_user_id)
        manifest_path.unlink(missing_ok=True)
        print(f"--reset: deleted {deleted} eval user ({clerk_user_id})", file=sys.stderr)
        return True
    if not await eval_user_exists(session_factory, clerk_user_id):
        return True
    if await is_fully_seeded(session_factory, clerk_user_id, manifest_path, entries, chunker_version):
        print(f"already seeded ({manifest_path}); use --reset to reseed", file=sys.stderr)
        return False
    fail("partial or stale seed -- rerun with --reset", EXIT_FAILURE)


async def seed_documents(
    session_factory: Any,
    entries: list[dict[str, Any]],
    files: dict[str, Path],
    *,
    clerk_user_id: str = EVAL_CLERK_USER_ID,
    conversation_title: str = EVAL_CONVERSATION_TITLE,
    manifest_path: Path = MANIFEST_PATH,
    corpus_path: Path = CORPUS_PATH,
    chunker_version: int = 1,
) -> dict[str, Any]:
    """Create the eval rows, ingest each filing in corpus order and write the manifest.

    Stops at the first failure (exit 1, no manifest). Returns the manifest.
    """
    user_id, conversation_id, docs = await create_eval_rows(
        session_factory, entries, clerk_user_id=clerk_user_id, conversation_title=conversation_title
    )
    chunk_counts: dict[str, int] = {}
    config = chunker_config(chunker_version)  # read once, before any ingestion
    for e in entries:
        name = e["document"]
        started = time.monotonic()
        await asyncio.to_thread(run_ingestion, docs[name], files[name], conversation_id, chunker_version)
        chunk_counts[name] = await verify_ingested(session_factory, name, docs[name], user_id, conversation_id)
        log.info(
            "seed_document_ingested",
            document=name,
            chunk_count=chunk_counts[name],
            elapsed_s=round(time.monotonic() - started, 1),
        )
    manifest = {
        "version": MANIFEST_VERSION,
        "corpus_sha256": corpus_sha256(corpus_path),
        "clerk_user_id": clerk_user_id,
        "user_id": str(user_id),
        "conversation_id": str(conversation_id),
        "seeded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "documents": {name: str(doc_id) for name, doc_id in docs.items()},
        "chunk_counts": chunk_counts,
        "chunker_version": chunker_version,
        "chunker_config": config,
    }
    write_manifest(manifest_path, manifest)
    return manifest


def print_chunk_table(manifest: dict[str, Any]) -> None:
    width = max(len(name) for name in manifest["chunk_counts"])
    print(f"{'document':<{width}}  chunks")
    for name, n in manifest["chunk_counts"].items():
        print(f"{name:<{width}}  {n:>6}")
    print(f"{'total':<{width}}  {sum(manifest['chunk_counts'].values()):>6}")


# ── CLI ────────────────────────────────────────────────────────────────────

def _require_contact_email() -> None:
    """Exit 2 before any EDGAR request when the SEC contact email is unset (spec req 12)."""
    from app.config import settings

    if not settings.SEC_EDGAR_CONTACT_EMAIL:
        fail("SEC_EDGAR_CONTACT_EMAIL is not set in backend/.env; EDGAR requires a contact address")


def _print_summary(entries: list[dict[str, Any]]) -> None:
    print(f"{'ticker':<6} {'form':<5} {'period':<10} {'filed':<10} accession", file=sys.stderr)
    for e in entries:
        print(
            f"{e['ticker']:<6} {e['form']:<5} {e['period_of_report']:<10} {e['filing_date']:<10} {e['accession']}",
            file=sys.stderr,
        )


def cmd_resolve(args: argparse.Namespace) -> int:
    _require_contact_email()
    with EdgarClient() as client:
        entries = resolve_corpus(client)
    text = json.dumps(entries, indent=2) + "\n"
    if args.write:
        CORPUS_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {len(entries)} entries to {CORPUS_PATH}", file=sys.stderr)
    else:
        print(text, end="")
    _print_summary(entries)
    return EXIT_OK


async def _seed_main(entries: list[dict[str, Any]], *, reset: bool, smoke: bool = False, chunker: str = "v1") -> int:
    """Schema check, download, ingestion and manifest. A completed seed logs
    ``seed_completed`` with the whole-run ``elapsed_s`` (spec req 83; plan A22)."""
    from app.database import AsyncSessionFactory, engine

    started = time.monotonic()
    try:
        await check_schema()

        async def fetch() -> dict[str, Path]:
            with EdgarClient() as client:
                files = await asyncio.to_thread(fetch_corpus, client, entries)
            print(f"{len(files)} filings downloaded and SHA-256 verified in {CACHE_DIR}", file=sys.stderr)
            return files

        # With --reset, download first: a network failure must not cost a good seed.
        files = await fetch() if reset else None
        target, version = seed_target(smoke, chunker), CHUNKERS[chunker]
        if not await prepare_seed(
            AsyncSessionFactory, entries, reset=reset,
            clerk_user_id=target["clerk_user_id"], manifest_path=target["manifest_path"], chunker_version=version,
        ):
            return EXIT_OK
        files = files or await fetch()
        manifest = await seed_documents(AsyncSessionFactory, entries, files, chunker_version=version, **target)
    finally:
        await engine.dispose()
    elapsed_s = round(time.monotonic() - started, 1)
    log.info(
        "seed_completed",
        smoke=smoke,
        chunker=chunker,
        documents=len(manifest["chunk_counts"]),
        total_chunks=sum(manifest["chunk_counts"].values()),
        elapsed_s=elapsed_s,
    )
    print_chunk_table(manifest)
    print(f"wrote {target['manifest_path']}", file=sys.stderr)
    print(f"seed elapsed_s: {elapsed_s}", file=sys.stderr)
    return EXIT_OK


def cmd_seed(args: argparse.Namespace) -> int:
    check_environment()
    entries = select_entries(load_corpus(), args.smoke)
    return asyncio.run(_seed_main(entries, reset=args.reset, smoke=args.smoke, chunker=args.chunker))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.seed_corpus", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    resolve = sub.add_parser("resolve", help="pick each ticker's latest 10-K and 10-Q from EDGAR")
    resolve.add_argument("--write", action="store_true", help=f"overwrite {CORPUS_PATH} (default: print only)")
    resolve.set_defaults(func=cmd_resolve)
    seed = sub.add_parser("seed", help="download, verify and ingest the pinned corpus")
    seed.add_argument("--reset", action="store_true", help="delete the eval user (and its rows), then seed from scratch")
    seed.add_argument("--smoke", action="store_true", help="seed only the AAPL 10-K into the separate smoke user")
    seed.add_argument("--chunker", choices=tuple(CHUNKERS), default="v1",
                      help="chunker to ingest with; v2 seeds its own user and manifest.v2.json (default v1)")
    seed.set_defaults(func=cmd_seed)
    return parser


def main(argv: list[str] | None = None) -> int:
    bootstrap()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
