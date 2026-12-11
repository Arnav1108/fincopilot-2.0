"""Embedding parity check for an alternate embedding endpoint (plan S1-8, EMB-1).

Run from ``backend/`` as::

    python -m evals.embed_parity --n 5 [--manifest PATH]

Reads ``n`` chunks of the manifest's conversation in a fixed order (``chunk_index``,
then ``id``), embeds their content through the configured endpoint (the
``EMBEDDING_*`` settings, via ``retrieval._embed_query``) and prints each cosine
against the stored vector. Exit 0 only if every cosine is >= 0.999, 1 otherwise, and 2
on a configuration, embedding-call or database error. Read-only: it never writes.
"""
from __future__ import annotations

import argparse
import asyncio
import math
import sys
import uuid
from pathlib import Path
from typing import Any

from evals.common import (
    DEFAULT_MANIFEST_PATH,
    EXIT_FAILURE,
    EXIT_OK,
    bootstrap,
    fail,
    load_manifest,
    redact_secrets,
)

PARITY_THRESHOLD = 0.999


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


async def load_parity_chunks(session_factory: Any, conversation_id: uuid.UUID, n: int) -> list[tuple[Any, str, list[float]]]:
    """``(chunk_id, content, stored vector)`` for the first ``n`` chunks, SELECT only."""
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from app.models.document import DocumentChunk

    stmt = (
        select(DocumentChunk.id, DocumentChunk.content, DocumentChunk.embedding)
        .where(DocumentChunk.conversation_id == conversation_id, DocumentChunk.embedding.is_not(None))
        .order_by(DocumentChunk.chunk_index, DocumentChunk.id)
        .limit(n)
    )
    try:
        async with session_factory() as db:
            rows = (await db.execute(stmt)).all()
    except (SQLAlchemyError, OSError) as exc:
        fail(f"database error: {redact_secrets(f'{type(exc).__name__}: {exc}'.splitlines()[0])}")
    return [(cid, content or "", [float(x) for x in stored]) for cid, content, stored in rows]


async def run(args: argparse.Namespace, *, session_factory: Any) -> int:
    from app.config import settings
    from app.services import retrieval
    from evals.common import embedding_base_url_host

    if args.n < 1:
        fail("--n must be at least 1")
    manifest = load_manifest(args.manifest)
    rows = await load_parity_chunks(session_factory, uuid.UUID(str(manifest["conversation_id"])), args.n)
    if not rows:
        fail("the manifest conversation has no embedded chunks")
    print(f"endpoint host: {embedding_base_url_host(settings.EMBEDDING_BASE_URL)}  "
          f"model: {settings.EMBEDDING_MODEL_ID}  chunks: {len(rows)}  threshold: {PARITY_THRESHOLD}")

    low: list[str] = []
    for chunk_id, content, stored in rows:
        try:
            vector = await retrieval._embed_query(content)
        except Exception as exc:  # noqa: BLE001 - any endpoint failure is a configuration problem here
            fail(f"embedding call failed: {redact_secrets(f'{type(exc).__name__}: {exc}'.splitlines()[0])}")
        if len(vector) != len(stored):
            fail(f"chunk {chunk_id}: the endpoint returned {len(vector)} dims, the stored vector has {len(stored)}")
        value = cosine([float(x) for x in vector], stored)
        ok = value >= PARITY_THRESHOLD
        if not ok:
            low.append(str(chunk_id))
        print(f"  {chunk_id}  cosine {value:.6f}  {'ok' if ok else 'BELOW THRESHOLD'}")

    if low:
        print(f"FAIL: {len(low)} of {len(rows)} below {PARITY_THRESHOLD}: {', '.join(low)}")
        return EXIT_FAILURE
    print(f"OK: all {len(rows)} cosines >= {PARITY_THRESHOLD}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.embed_parity", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--n", type=int, default=5, help="number of chunks to compare (default 5)")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH,
                        help=f"seed manifest (default {DEFAULT_MANIFEST_PATH})")
    return parser


async def _main(args: argparse.Namespace) -> int:
    from app.database import AsyncSessionFactory, engine

    try:
        return await run(args, session_factory=AsyncSessionFactory)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    bootstrap(no_trace=True)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
