"""Re-ingest one document with another chunker, atomically (ingestion v2 reqs 56-59, 62; plan S8-1, Q8).

A standalone unit of work for the operator CLI: not a Celery task, no queue. The
source is the retained upload (``document_sources``), else the document's
``source_url`` when it is on sec.gov. Parsing, chunking and embedding write nothing;
the swap is one locked transaction (``_replace_chunks``) that re-checks the version,
so a failure anywhere leaves the chunks, count, status and version as they were. The
scope (user, conversation, ticker, form) is read from the document row only.
"""
from __future__ import annotations

import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlparse

import httpx
import openai
import structlog
from sqlalchemy import select

from app.config import settings
from app.ingestion.v2.constants import EMBED_BATCH_MAX_TOKENS_DEFAULT
from app.models.document import Document, DocumentChunk, DocumentSource, DocumentStatus
from app.services.sec_edgar import edgar_user_agent
from app.tasks import ingestion

Status = Literal["replaced", "skipped_current", "skipped_no_source", "skipped_unsupported_source", "failed"]
NO_SOURCE_REASON = "upload predates retention; left at v{version}"
SEC_HOSTS = frozenset({"www.sec.gov", "sec.gov"})
_log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ReingestResult:
    document_id: uuid.UUID
    status: Status
    reason: str = ""
    from_version: int | None = None
    to_version: int | None = None
    chunk_count: int | None = None


def is_sec_url(url: str | None) -> bool:
    """True only for an https URL whose host is sec.gov or www.sec.gov."""
    parsed = urlparse(url or "")
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in SEC_HOSTS


def _fetch_sec(url: str, dest: str) -> None:
    """Download *url* to *dest* with the EDGAR User-Agent; no redirects (they could leave sec.gov)."""
    headers = {"User-Agent": edgar_user_agent(), "Accept-Encoding": "gzip, deflate"}
    with httpx.Client(headers=headers, timeout=60, follow_redirects=False) as client:
        response = client.get(url)
        response.raise_for_status()
    with open(dest, "wb") as fh:
        fh.write(response.content)


def _file_type(doc: Document, has_upload: bool) -> str:
    """An upload's type is its extension (as the upload routes infer it); a URL's is pdf or html."""
    if has_upload or not doc.source_url:
        return doc.filename.rsplit(".", 1)[-1].lower() if "." in doc.filename else ""
    return "pdf" if urlparse(doc.source_url).path.lower().endswith(".pdf") else "html"


def _embed(chunk_dicts: list[dict], chunker: int) -> list:
    """The task's batching: v1 by EMBEDDING_BATCH_SIZE; v2 also by tokens (req 38)."""
    size, cap = settings.EMBEDDING_BATCH_SIZE, settings.EMBEDDING_BATCH_MAX_TOKENS or EMBED_BATCH_MAX_TOKENS_DEFAULT
    batches = (ingestion._embedding_batches([c["embed_input"] for c in chunk_dicts], cap, size) if chunker == 2
               else [[c["content"] for c in chunk_dicts[i:i + size]] for i in range(0, len(chunk_dicts), size)])
    client = openai.OpenAI(**settings.embedding_client_kwargs())
    embeddings: list = []
    for n, batch in enumerate(batches):
        embeddings.extend(e.embedding for e in client.embeddings.create(model=settings.EMBEDDING_MODEL_ID,
                                                                        input=batch).data)
        if n + 1 < len(batches):
            time.sleep(1)
    return embeddings


def _build(doc: Document, path: str, file_type: str, chunker: int, log) -> tuple[list[DocumentChunk], dict]:
    """Parse, chunk and embed with no database write; the rows and document fields to swap in."""
    parsed = ingestion._v2_parse(path, file_type) if chunker == 2 else None
    pages = ingestion._extract_pages(path, file_type) if parsed is None else None
    text = "\n".join(b.text for b in parsed.blocks) if parsed is not None else "\n".join(t for _, t in pages)
    if len(text.strip()) < 50:
        raise ValueError("no extractable text")
    dicts = ingestion._v2_chunks(parsed, doc, file_type, log) if chunker == 2 else ingestion._build_chunks(text, pages)
    embeddings = _embed(dicts, chunker)
    ticker = (doc.ticker or "").strip().upper() or None  # as the task writes it (req 70)
    rows = [DocumentChunk(
        document_id=doc.id, user_id=doc.user_id, conversation_id=doc.conversation_id,
        chunk_index=c["chunk_index"], content=c["content"], embedding=embeddings[i], ticker=ticker,
        form_type=doc.doc_type, chunker_version=chunker, chunk_type=c.get("chunk_type", "text"),
        chunk_metadata={"page_numbers": c["page_numbers"], "chunk_index": c["chunk_index"],
                        "source_filename": doc.filename, "file_type": file_type, **c.get("metadata", {})},
        **c.get("columns", {}),
    ) for i, c in enumerate(dicts)]
    facts = parsed.facts if parsed is not None else None  # v1 clears facts a v2 run left behind
    return rows, {"chunker_version": chunker,
                  **{k: getattr(facts, k, None) for k in ("fiscal_year", "fiscal_period", "period_end")}}


def reingest_document(document_id, target_chunker: int, *, session_factory=None) -> ReingestResult:
    """Rebuild one document's chunks with chunker *target_chunker* (1 or 2); never raises for a document."""
    if type(target_chunker) is not int or target_chunker not in (1, 2):
        raise ValueError(f"target_chunker must be 1 or 2, got {target_chunker!r}")
    document_id = uuid.UUID(str(document_id))
    factory = session_factory or ingestion._SessionLocal  # looked up per call, never bound at import
    log = _log.bind(document_id=str(document_id), target_chunker=target_chunker)
    path = None
    try:
        with factory() as db:
            doc = db.get(Document, document_id)
            if doc is None:
                return ReingestResult(document_id, "failed", "document not found")
            content = db.execute(select(DocumentSource.content)
                                 .where(DocumentSource.document_id == document_id)).scalar_one_or_none()
            db.expunge(doc)
        current = doc.chunker_version
        file_type = _file_type(doc, content is not None)
        chunker = ingestion.select_chunker(file_type, target_chunker)
        done = {"from_version": current, "to_version": chunker}
        if current == chunker:
            return ReingestResult(document_id, "skipped_current", f"already at v{chunker}", **done)
        if content is None and not doc.source_url:
            return ReingestResult(document_id, "skipped_no_source", NO_SOURCE_REASON.format(version=current), **done)
        if content is None and not is_sec_url(doc.source_url):
            return ReingestResult(document_id, "skipped_unsupported_source", "source_url is not on sec.gov", **done)
        fd, path = tempfile.mkstemp(suffix=f".{file_type}")
        os.close(fd)  # reopened by name below: Windows cannot share an open temp file
        if content is not None:
            with open(path, "wb") as fh:
                fh.write(content)
        else:
            _fetch_sec(doc.source_url, path)
        rows, fields = _build(doc, path, file_type, chunker, log)
        with factory() as db:
            swapped = ingestion._replace_chunks(db, document_id, rows, {
                **fields, "chunk_count": len(rows), "status": DocumentStatus.ready, "error_message": None,
                "updated_at": datetime.now(timezone.utc)}, unless_version=chunker)
        if swapped is None:
            return ReingestResult(document_id, "skipped_current", f"another run reached v{chunker} first", **done)
        log.info("reingest_replaced", from_version=current, to_version=chunker, chunk_count=len(rows))
        return ReingestResult(document_id, "replaced", "", chunk_count=len(rows), **done)
    except Exception as exc:  # the session closed without a commit: nothing changed
        log.error("reingest_failed", error=str(exc))
        return ReingestResult(document_id, "failed", str(exc))
    finally:
        if path is not None:
            try:
                os.remove(path)
            except OSError:
                pass
