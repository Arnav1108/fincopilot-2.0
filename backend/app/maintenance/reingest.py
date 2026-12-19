"""Re-ingest one document with another chunker, atomically (ingestion v2 reqs 56-59, 62; plan S8-1, Q8).

A standalone unit of work for the operator CLI: not a Celery task, no queue. The
source is the retained upload (``document_sources``), else the document's
``source_url`` when it is on sec.gov. Parsing, chunking and embedding write nothing;
the swap is one locked transaction (``_replace_chunks``) that re-checks the version,
so a failure anywhere leaves the chunks, count, status and version as they were. The
scope (user, conversation, ticker, form) is read from the document row only.

CLI (plan S8-2; A2, A10), on the machine that holds the database, outside the worker:
    python -m app.maintenance.reingest --conversation <uuid> --to {v1,v2} [--apply] [--limit N]
A dry run by default: it lists each document and writes nothing. Exit 0 only when no
document failed; 2 for a refused run (the production guard).
"""
from __future__ import annotations

import argparse
import os
import sys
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
from sqlalchemy.engine import make_url

from app.config import settings
from app.ingestion.v2.constants import EMBED_BATCH_MAX_TOKENS_DEFAULT
from app.models.document import Document, DocumentChunk, DocumentSource, DocumentStatus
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
    from app.services.sec_edgar import edgar_user_agent  # lazy: sec_edgar and app.tools import each other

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
        # First line only: a SQLAlchemy error's later lines carry the bound parameters (chunk text).
        reason = (str(exc).splitlines() or [""])[0][:300] or type(exc).__name__
        log.error("reingest_failed", error=reason)
        return ReingestResult(document_id, "failed", reason)
    finally:
        if path is not None:
            try:
                os.remove(path)
            except OSError:
                pass


# ── CLI (plan S8-2) ───────────────────────────────────────────────────────────

PRODUCTION_DATABASE = "fincopilot"
EST_TOKENS_PER_CHUNK = 800  # the v1 window: an estimate, never a count


def _source_label(has_upload: bool, source_url: str | None) -> str:
    if has_upload:
        return "retained upload"
    if source_url:
        return "sec.gov url" if is_sec_url(source_url) else "unsupported url"
    return "none"


def _documents(factory, conversation_id: uuid.UUID, limit: int | None) -> list[tuple]:
    """(id, filename, version, chunk_count, source) per document, oldest first; never any content."""
    with factory() as db:
        rows = db.execute(
            select(Document.id, Document.filename, Document.chunker_version, Document.chunk_count,
                   Document.source_url, DocumentSource.document_id.is_not(None))
            .outerjoin(DocumentSource, DocumentSource.document_id == Document.id)
            .where(Document.conversation_id == conversation_id)
            .order_by(Document.created_at, Document.id).limit(limit)).all()
    return [(i, name, v, n, _source_label(up, url)) for i, name, v, n, url, up in rows]


def _positive(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return int(value)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.maintenance.reingest",
                                description="Re-ingest one conversation's documents with chunker v1 or v2.")
    p.add_argument("--conversation", required=True, type=uuid.UUID)
    p.add_argument("--to", required=True, choices=("v1", "v2"))
    p.add_argument("--apply", action="store_true", help="re-ingest (default: a dry run that writes nothing)")
    p.add_argument("--limit", type=_positive, default=None, help="at most N documents, oldest first")
    p.add_argument("--i-know-this-is-production", action="store_true", dest="production_ok",
                   help="required when DATABASE_URL names the production database")
    return p


def main(argv: list[str] | None = None, *, session_factory=None) -> int:
    args = _parser().parse_args(argv)
    if make_url(settings.DATABASE_URL).database == PRODUCTION_DATABASE and not args.production_ok:
        print("refusing: DATABASE_URL names the production database; pass --i-know-this-is-production",
              file=sys.stderr)
        return 2
    factory = session_factory or ingestion._SessionLocal
    target = int(args.to[1])
    docs = _documents(factory, args.conversation, args.limit)
    mode = "APPLY" if args.apply else "DRY RUN (nothing is written; pass --apply to re-ingest)"
    print(f"{mode}: {len(docs)} document(s) in conversation {args.conversation}, target v{target}")
    failed = 0
    for doc_id, filename, version, chunk_count, source in docs:
        line = f"{doc_id}  {filename}  v{version}  source: {source}"
        if not args.apply:
            print(f"{line}  tokens: {(chunk_count or 0) * EST_TOKENS_PER_CHUNK} (estimate)")
            continue
        result = reingest_document(doc_id, target, session_factory=factory)
        failed += result.status == "failed"
        print(f"{line}  {result.status}" + (f": {result.reason}" if result.reason else ""))
    if not args.apply:
        total = sum(d[3] or 0 for d in docs) * EST_TOKENS_PER_CHUNK
        print(f"embedding tokens: {total} (estimate: chunk_count x {EST_TOKENS_PER_CHUNK})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
