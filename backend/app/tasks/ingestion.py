import csv
import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timezone

import openai
import pypdf
import redis
import structlog
import tiktoken
from bs4 import BeautifulSoup
from celery.exceptions import Retry
from docx import Document as DocxDocument
from docx.oxml.ns import qn as _oxml_qn
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.celery_app import celery_app
from app.config import settings
from app.ingestion.v2.chunker import DocMeta, chunk_v2
from app.ingestion.v2.config import ChunkerConfig
from app.ingestion.v2.constants import EMBED_BATCH_MAX_TOKENS_DEFAULT
from app.ingestion.v2.facts import fact_warnings
from app.ingestion.v2.html_blocks import ParsedDocument, parse_html
from app.ingestion.v2.pdf_blocks import pdf_blocks
from app.ingestion.v2.sections import detect_sections, find_headings
from app.models.document import Document, DocumentChunk, DocumentSource, DocumentStatus, DocumentType

_SYNC_DATABASE_URL = settings.DATABASE_URL.replace(
    "postgresql+asyncpg://", "postgresql+psycopg2://"
)
_engine = create_engine(_SYNC_DATABASE_URL, pool_pre_ping=True)
_SessionLocal = sessionmaker(bind=_engine)
_redis_client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
_task_log = structlog.get_logger(__name__)


# ── Status publisher ──────────────────────────────────────────────────────────

def _publish_status(
    document_id: str,
    status: str,
    chunk_count: int | None = None,
    error_message: str | None = None,
) -> None:
    channel = f"document.{document_id}.status"
    try:
        _redis_client.publish(
            channel,
            json.dumps({"status": status, "chunk_count": chunk_count, "error_message": error_message}),
        )
        _task_log.debug("redis_status_published", document_id=document_id, status=status)
    except Exception as exc:
        _task_log.warning("redis_publish_failed", document_id=document_id, error=str(exc))


# ── Per-format parsers ────────────────────────────────────────────────────────
# Each returns list[tuple[page_num, text]] to fit the existing chunking logic.

def _parse_pdf(file_path: str) -> list[tuple[int, str]]:
    reader = pypdf.PdfReader(file_path)
    return [(i, page.extract_text() or "") for i, page in enumerate(reader.pages)]


def _parse_docx(file_path: str) -> list[tuple[int, str]]:
    doc = DocxDocument(file_path)
    segments: list[str] = []

    # Paragraphs — preserve heading level as Markdown prefix
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = para.style.name
        if style.startswith("Heading 1"):
            segments.append(f"# {text}")
        elif style.startswith("Heading 2"):
            segments.append(f"## {text}")
        elif style.startswith("Heading"):
            segments.append(f"### {text}")
        else:
            segments.append(text)

    # Tables — each cell separated by " | ", rows by newline
    for table in doc.tables:
        rows = [
            " | ".join(cell.text.strip() for cell in row.cells)
            for row in table.rows
        ]
        segments.append("\n".join(rows))

    # Text boxes stored in the body XML
    for txbx in doc.element.body.iter(_oxml_qn("w:txbxContent")):
        text = " ".join(t.text for t in txbx.iter(_oxml_qn("w:t")) if t.text).strip()
        if text:
            segments.append(text)

    # Group segments into pages of ~30 each so page_numbers in metadata are useful
    PAGE_SIZE = 30
    pages: list[tuple[int, str]] = []
    for i in range(0, max(len(segments), 1), PAGE_SIZE):
        group = segments[i : i + PAGE_SIZE]
        pages.append((i // PAGE_SIZE, "\n".join(group)))

    return pages or [(0, "")]


def _parse_csv(file_path: str) -> list[tuple[int, str]]:
    ROWS_PER_PAGE = 10
    pages: list[tuple[int, str]] = []

    with open(file_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        headers = reader.fieldnames or []
        header_line = " | ".join(headers)
        page_num = 0
        batch: list[str] = []

        for row in reader:
            batch.append(" | ".join(str(row.get(h, "")) for h in headers))
            if len(batch) >= ROWS_PER_PAGE:
                pages.append((page_num, header_line + "\n" + "\n".join(batch)))
                page_num += 1
                batch = []

        if batch:
            pages.append((page_num, header_line + "\n" + "\n".join(batch)))

    return pages or [(0, "")]


def _parse_txt(file_path: str) -> list[tuple[int, str]]:
    with open(file_path, encoding="utf-8", errors="replace") as fh:
        return [(0, fh.read())]


def _parse_html(file_path: str) -> list[tuple[int, str]]:
    with open(file_path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    parts: list[str] = []
    for el in soup.find_all(["p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "table"]):
        text = el.get_text(separator=" ", strip=True)
        if text:
            parts.append(text)
    return [(0, "\n".join(parts))]


def _extract_pages(file_path: str, file_type: str) -> list[tuple[int, str]]:
    dispatch = {
        "pdf":  _parse_pdf,
        "docx": _parse_docx,
        "csv":  _parse_csv,
        "txt":  _parse_txt,
        "html": _parse_html,
    }
    parser = dispatch.get(file_type.lower())
    if parser is None:
        raise ValueError(f"Unsupported file_type: {file_type!r}")
    return parser(file_path)


# ── Chunker ───────────────────────────────────────────────────────────────────

def _build_chunks(full_text: str, pages: list[tuple[int, str]]) -> list[dict]:
    enc = tiktoken.get_encoding("cl100k_base")
    all_tokens = enc.encode(full_text)

    # Cumulative char offset at each token boundary
    token_char_offsets = [0]
    running = 0
    for token_id in all_tokens:
        token_bytes = enc.decode_single_token_bytes(token_id)
        try:
            char_len = len(token_bytes.decode("utf-8"))
        except UnicodeDecodeError:
            char_len = len(token_bytes)
        running += char_len
        token_char_offsets.append(running)

    # Character range per page in the concatenated full_text ("\n"-joined)
    page_boundaries: list[tuple[int, int, int]] = []
    cumulative = 0
    for page_num, page_text in pages:
        start = cumulative
        end = cumulative + len(page_text)
        page_boundaries.append((start, end, page_num))
        cumulative = end + 1  # +1 for the "\n" separator between pages

    MAX_TOKENS = 800
    OVERLAP = 100
    chunks: list[dict] = []
    start = 0
    total = len(all_tokens)

    while start < total:
        end = min(start + MAX_TOKENS, total)
        chunk_text = enc.decode(all_tokens[start:end])
        chunk_start_char = token_char_offsets[start]
        chunk_end_char = token_char_offsets[end]

        page_nums = sorted(
            {
                pn
                for (ps, pe, pn) in page_boundaries
                if ps < chunk_end_char and pe > chunk_start_char
            }
        )

        chunks.append(
            {
                "chunk_index": len(chunks),
                "content": chunk_text,
                "page_numbers": page_nums,
            }
        )

        if end == total:
            break
        start = end - OVERLAP

    return chunks


# ── Chunker dispatch (ingestion v2 reqs 8, 9; D-P2-6) ─────────────────────────

V2_FILE_TYPES = frozenset({"html", "pdf"})


def resolve_chunker_version(requested: int | None) -> int:
    """The requested chunker version, or the CHUNKER setting when None; 1 or 2 only."""
    if requested is None:
        return 2 if settings.CHUNKER == "v2" else 1
    if type(requested) is not int or requested not in (1, 2):  # rejects bool, float, str
        raise ValueError(f"chunker_version must be 1 or 2, got {requested!r}")
    return requested


def select_chunker(file_type: str, version: int) -> int:
    """v2 only for HTML and PDF; DOCX, CSV and TXT always use (and record) v1."""
    return 2 if version == 2 and file_type.lower() in V2_FILE_TYPES else 1


# ── v2 path (ingestion v2 reqs 29, 36, 37, 40; plan S6-3) ─────────────────────

def _count_tokens(text: str) -> int:
    return len(tiktoken.get_encoding("cl100k_base").encode(text, disallowed_special=()))


def _v2_parse(file_path: str, file_type: str) -> ParsedDocument:
    if file_type.lower() == "pdf":
        return pdf_blocks(_parse_pdf(file_path))
    with open(file_path, "rb") as fh:
        return parse_html(fh.read())


def _doc_meta(doc, facts) -> DocMeta:
    """Header fields: the caller's ticker and doc_type first (req 18), else the extracted facts."""
    doc_type = getattr(doc.doc_type, "value", doc.doc_type)
    form = doc_type if doc_type not in (None, DocumentType.other.value) else facts.document_type
    ticker = (doc.ticker or "").strip().upper() or facts.trading_symbol
    return DocMeta(ticker, form, facts.fiscal_year, facts.fiscal_period)


def _log_v2_warnings(log, parsed: ParsedDocument, doc, file_type: str, headings: int) -> None:
    for w in parsed.warnings:
        name, _, rest = w.partition(":")
        if name == "section_detection_failed":
            log.warning(name, sections_found=headings)
        elif name == "section_heading_duplicate":
            log.warning(name, section=rest)
        elif name == "table_split":
            parts, _, rows = rest.partition(":")
            log.info(name, parts=int(parts), rows=int(rows))
        else:
            log.info(name)
    facts = parsed.facts
    if file_type.lower() == "html" and (facts.fiscal_year is None or facts.fiscal_period is None):
        log.info("fiscal_facts_missing")
    for w in fact_warnings(facts, doc.ticker):
        log.warning(w)


def _fit_prefix(text: str, budget: int) -> int:
    """The longest prefix length of *text* (cut at a space when one exists) within *budget* tokens."""
    lo, hi = 1, len(text)
    while lo < hi:  # binary search on characters: the largest prefix that fits
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if _count_tokens(text[:mid]) <= budget else (lo, mid - 1)
    space = text.rfind(" ", 0, lo + 1)
    return lo if lo == len(text) or space <= 0 else space


def _split_oversize(chunks: list[dict], limit: int, log) -> list[dict]:
    """Req 26: an embedding input above *limit* tokens is split into chunks, never truncated."""
    out: list[dict] = []
    for c in chunks:
        header = c["columns"]["context_header"]
        if _count_tokens(c["embed_input"]) <= limit:
            out.append(c)
            continue
        budget = limit - (_count_tokens(header) + 1 if header else 0)
        rest, pieces = c["content"], []
        while rest:
            cut = _fit_prefix(rest, budget)
            pieces.append(rest[:cut])
            rest = rest[cut:].lstrip(" ")
        log.warning("embedding_input_split", chunk_index=c["chunk_index"], parts=len(pieces))
        out.extend({**c, "content": p, "embed_input": f"{header}\n{p}" if header else p} for p in pieces)
    return [{**c, "chunk_index": i} for i, c in enumerate(out)]


def _embedding_batches(inputs: list[str], max_tokens: int, max_count: int) -> list[list[str]]:
    """Req 38: consecutive batches of at most *max_count* inputs and *max_tokens* cl100k tokens.

    An input larger than *max_tokens* on its own goes in a batch of one.
    """
    batches: list[list[str]] = []
    cur: list[str] = []
    used = 0
    for text in inputs:
        n = _count_tokens(text)
        if cur and (len(cur) >= max_count or used + n > max_tokens):
            batches.append(cur)
            cur, used = [], 0
        cur.append(text)
        used += n
    if cur:
        batches.append(cur)
    return batches


def _v2_chunks(parsed: ParsedDocument, doc, file_type: str, log) -> list[dict]:
    """Chunk dicts for the v2 path: content, embedding input (header + "\\n" + content), columns, metadata."""
    meta = _doc_meta(doc, parsed.facts)
    sections = detect_sections(parsed.blocks, form=meta.form_type, count_tokens=_count_tokens,
                               warnings=parsed.warnings)
    drafts = chunk_v2(parsed, meta, count_tokens=_count_tokens, config=ChunkerConfig.from_settings(),
                      sections=sections)
    _log_v2_warnings(log, parsed, doc, file_type, len(find_headings(parsed.blocks)))
    facts = parsed.facts
    chunks = [{
        "chunk_index": i, "content": d.content, "page_numbers": d.page_numbers, "chunk_type": d.chunk_type,
        "embed_input": f"{d.context_header}\n{d.content}" if d.context_header else d.content,
        "columns": {"section": d.section, "fiscal_year": facts.fiscal_year, "fiscal_period": facts.fiscal_period,
                    "context_header": d.context_header},
        "metadata": {"section_title": d.section_title, "raw_section_title": d.raw_section_title, "page": d.page,
                     "table_title": d.table_title, "table_part": d.table_part, "chunker_version": 2},
    } for i, d in enumerate(drafts)]
    chunks = _split_oversize(chunks, settings.EMBEDDING_INPUT_MAX_TOKENS, log)
    log.info("chunking_complete", chunk_count=len(chunks), chunker_version=2,
             section_count=sum(1 for s in sections if s.key),
             table_chunk_count=sum(1 for c in chunks if c["chunk_type"] == "table"),
             max_chunk_tokens=max((_count_tokens(c["embed_input"]) for c in chunks), default=0))
    return chunks


# ── Replace-on-rerun write (ingestion v2 req 41 amended by Q14) ───────────────

def _replace_chunks(db, document_id: uuid.UUID, chunks: list, doc_fields: dict, source=None,
                    unless_version: int | None = None):
    """Lock the document row, delete its chunks, insert *chunks*, set *doc_fields*, commit.

    One transaction: a failure anywhere before the commit (the caller rolls back) leaves
    the old chunks and document fields as they were. ``SELECT ... FOR UPDATE`` makes a
    concurrent rerun of the same document wait for this one. A *source* row (retained
    upload, Q1) replaces the document's previous one in the same transaction. Returns
    the document; with *unless_version* (re-ingestion, plan S8-1), returns None and
    changes nothing when the locked row already has that ``chunker_version``.
    """
    if unless_version is not None:  # a scalar read under the lock: never a stale ORM copy
        current = db.execute(select(Document.chunker_version).where(Document.id == document_id)
                             .with_for_update()).scalar_one_or_none()
        if current == unless_version:
            db.rollback()
            return None
    doc = db.get(Document, document_id, with_for_update=True)
    if doc is None:
        raise LookupError(f"document {document_id} disappeared before its chunks were written")
    db.execute(delete(DocumentChunk).where(DocumentChunk.document_id == document_id))
    if source is not None:
        db.execute(delete(DocumentSource).where(DocumentSource.document_id == document_id))
        db.add(source)
    db.add_all(chunks)
    db.flush()
    for name, value in doc_fields.items():
        setattr(doc, name, value)
    db.commit()
    return doc


def _upload_source(doc, file_path: str, log):
    """Q1: a ``DocumentSource`` row for an upload (no ``source_url``) within the size cap, else None.

    Logs the size and SHA-256, never the bytes. An unreadable file is not retained and
    does not fail the ingestion (its chunks were already built from it).
    """
    if not settings.RETAIN_UPLOADS or doc.source_url:
        return None
    try:
        size = os.path.getsize(file_path)
        if size > settings.RETAIN_UPLOADS_MAX_BYTES:
            log.warning("upload_not_retained", size_bytes=size, max_bytes=settings.RETAIN_UPLOADS_MAX_BYTES)
            return None
        with open(file_path, "rb") as fh:
            content = fh.read()
    except OSError as exc:
        log.warning("upload_not_retained", error=str(exc))
        return None
    sha256 = hashlib.sha256(content).hexdigest()
    log.info("upload_retained", size_bytes=len(content), sha256=sha256)
    return DocumentSource(document_id=doc.id, content=content, size_bytes=len(content), sha256=sha256)


# ── Failure handling (ingestion v2 req 55, Q6, A4) ────────────────────────────

def _is_retryable(exc: BaseException) -> bool:
    """429, 5xx, timeouts and connection errors are retried; every other API error is not (A4)."""
    if isinstance(exc, (openai.RateLimitError, openai.InternalServerError,
                        openai.APITimeoutError, openai.APIConnectionError)):
        return True
    return isinstance(exc, openai.APIStatusError) and exc.status_code >= 500


def _record_failure(db, document_id: str, message: str, log, **fields) -> None:
    """Roll back, mark the document failed with *message* and log it; never raises."""
    log.error("task_failed", error=message, **fields)
    try:
        db.rollback()
        doc = db.get(Document, uuid.UUID(document_id))
        if doc is None:
            log.error("document_row_missing")
            return
        doc.status = DocumentStatus.failed
        doc.error_message = message
        doc.updated_at = datetime.now(timezone.utc)
        db.commit()
        _publish_status(document_id, "failed", error_message=message)
    except Exception as exc:  # the failure itself could not be stored
        log.error("failure_not_recorded", error=str(exc))


# ── Task ──────────────────────────────────────────────────────────────────────

@celery_app.task(bind=True, max_retries=3, name="app.tasks.ingestion.ingest_document")
def ingest_document(
    self,
    document_id: str,
    file_path: str,
    file_type: str,
    conversation_id: str,
    chunker_version: int | None = None,
) -> None:
    log = structlog.get_logger(__name__).bind(
        document_id=document_id, file_type=file_type
    )
    log.info("task_started")

    start_time = time.monotonic()
    db = _SessionLocal()
    # The uploaded temp file is deleted on every exit (success, non-retryable
    # failure, final retry) except when a retry is scheduled, which re-reads it.
    should_delete = True

    try:
        # 0. Which chunker (an invalid request fails the document below, like any error)
        chunker = select_chunker(file_type, resolve_chunker_version(chunker_version))

        # 1. Fetch document and set processing
        doc = db.get(Document, uuid.UUID(document_id))
        if doc is None:
            log.error("document_row_missing")
            return
        doc.status = DocumentStatus.processing
        doc.updated_at = datetime.now(timezone.utc)
        db.commit()
        _publish_status(document_id, "processing")

        # 2. Parse into (page_num, text) tuples — format-aware (v2: blocks)
        if chunker == 2:
            parsed = _v2_parse(file_path, file_type)
            full_text = "\n".join(b.text for b in parsed.blocks)
            log.info("extraction_complete", block_count=len(parsed.blocks), char_count=len(full_text))
        else:
            pages = _extract_pages(file_path, file_type)
            full_text = "\n".join(text for _, text in pages)
            log.info(
                "extraction_complete",
                page_count=len(pages),
                char_count=len(full_text),
            )

        # 3. Guard: not enough extractable text
        if len(full_text.strip()) < 50:
            log.warning("no_extractable_text", char_count=len(full_text))
            doc.status = DocumentStatus.failed
            doc.error_message = "no extractable text"
            doc.updated_at = datetime.now(timezone.utc)
            db.commit()
            _publish_status(document_id, "failed", error_message="no extractable text")
            return

        # 4. Chunk: v1 sliding window (800 tokens, 100 overlap) or v2 blocks
        if chunker == 2:
            chunk_dicts = _v2_chunks(parsed, doc, file_type, log)
        else:
            chunk_dicts = _build_chunks(full_text, pages)
            log.info("chunking_complete", chunk_count=len(chunk_dicts), chunker_version=1)

        # 5. Embed chunks in batches: v1 by EMBEDDING_BATCH_SIZE; v2 also by tokens (req 38)
        BATCH_SIZE = settings.EMBEDDING_BATCH_SIZE
        if chunker == 2:
            batches = _embedding_batches([c["embed_input"] for c in chunk_dicts],
                                         settings.EMBEDDING_BATCH_MAX_TOKENS or EMBED_BATCH_MAX_TOKENS_DEFAULT,
                                         BATCH_SIZE)
        else:
            batches = [[c["content"] for c in chunk_dicts[i:i + BATCH_SIZE]]
                       for i in range(0, len(chunk_dicts), BATCH_SIZE)]
        all_embeddings = []
        client = openai.OpenAI(**settings.embedding_client_kwargs())
        try:
            for n, batch in enumerate(batches):
                response = client.embeddings.create(
                    model=settings.EMBEDDING_MODEL_ID,
                    input=batch,
                )
                all_embeddings.extend([e.embedding for e in response.data])
                if n + 1 < len(batches):
                    time.sleep(1)
        except openai.APIError as exc:
            retryable = _is_retryable(exc)
            if retryable and self.request.retries < self.max_retries:
                db.rollback()  # the document stays processing until the retry
                log.warning("task_failed_retrying", error=str(exc), retry_number=self.request.retries)
                raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))
            _record_failure(db, document_id, str(exc), log, retryable=retryable,
                            status_code=getattr(exc, "status_code", None), retries=self.request.retries)
            return

        log.info("embedding_complete")

        # 6. Build DocumentChunk objects
        conv_uuid = uuid.UUID(conversation_id)
        # Req 70 / plan A32: stripped and upper-cased; empty or whitespace-only -> None.
        chunk_ticker = (doc.ticker or "").strip().upper() or None
        chunks = [
            DocumentChunk(
                document_id=doc.id,
                user_id=doc.user_id,
                conversation_id=conv_uuid,
                chunk_index=c["chunk_index"],
                content=c["content"],
                embedding=all_embeddings[i],
                ticker=chunk_ticker,
                form_type=doc.doc_type,
                # 0013 (ingestion v2 req 36): v1 writes its version and type explicitly;
                # v2 adds section, fiscal and header columns and metadata keys.
                chunker_version=chunker,
                chunk_type=c.get("chunk_type", "text"),
                chunk_metadata={
                    "page_numbers": c["page_numbers"],
                    "chunk_index": c["chunk_index"],
                    "source_filename": doc.filename,
                    "file_type": file_type,
                    **c.get("metadata", {}),
                },
                **c.get("columns", {}),
            )
            for i, c in enumerate(chunk_dicts)
        ]
        doc_fields = {"chunker_version": chunker}
        if chunker == 2:  # req 37: the extracted facts, in the same transaction as the chunks
            facts = parsed.facts
            doc_fields.update(fiscal_year=facts.fiscal_year, fiscal_period=facts.fiscal_period,
                              period_end=facts.period_end)

        # 7-8. Replace the document's chunks and mark it ready, in one locked transaction (Q14)
        doc = _replace_chunks(db, doc.id, chunks, {
            **doc_fields, "chunk_count": len(chunks),
            "status": DocumentStatus.ready, "updated_at": datetime.now(timezone.utc),
        }, source=_upload_source(doc, file_path, log))
        _publish_status(document_id, "ready", chunk_count=len(chunks))

        elapsed = time.monotonic() - start_time
        log.info(
            "task_succeeded",
            chunk_count=len(chunks),
            elapsed_seconds=round(elapsed, 2),
        )

    except Retry:
        should_delete = False
        raise

    except Exception as exc:
        _record_failure(db, document_id, str(exc), log)

    finally:
        db.close()
        if should_delete:
            try:
                os.remove(file_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("temp_file_cleanup_failed", file_path=file_path, error=str(exc))
