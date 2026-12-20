"""A synchronous session factory on the test database, for ingestion integration tests.

``app.tasks.ingestion._SessionLocal`` is bound at import to ``settings.DATABASE_URL``,
the dev database. Integration tests patch it with this factory, which points at
``TEST_DATABASE_NAME`` only: the name is checked against ``tests._db.ALLOWED`` and the
built URL's database must equal it, before any engine exists.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager

from sqlalchemy import create_engine, delete
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from tests._db import TEST_DATABASE_NAME, TEST_DATABASE_URL, check_test_db_name


def sync_test_db_url() -> str:
    check_test_db_name(TEST_DATABASE_NAME)
    url = TEST_DATABASE_URL.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    if make_url(url).database != TEST_DATABASE_NAME:
        raise RuntimeError(f"refusing {make_url(url).database!r}: not the test database")
    return url


@contextmanager
def sync_session_factory():
    """Yield a ``sessionmaker`` on the test database; dispose the engine afterwards."""
    engine = create_engine(sync_test_db_url(), poolclass=NullPool)
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def make_document(session_factory, *, filename="parity.html", ticker="TEST", source_url=None,
                  doc_type=None):
    """Insert a user, a conversation and a pending document; return their ids."""
    from app.models.conversation import Conversation
    from app.models.document import Document, DocumentType
    from app.models.user import User

    with session_factory() as s:
        user = User(clerk_user_id=f"test_ingest_{uuid.uuid4()}")
        s.add(user)
        s.flush()
        conv = Conversation(user_id=user.id)
        s.add(conv)
        s.flush()
        doc = Document(
            user_id=user.id, conversation_id=conv.id, filename=filename, ticker=ticker,
            doc_type=doc_type or DocumentType.filing_10k, source_url=source_url,
        )
        s.add(doc)
        s.commit()
        return user.id, conv.id, doc.id


def delete_user(session_factory, user_id) -> None:
    from app.models.user import User

    with session_factory() as s:
        s.execute(delete(User).where(User.id == user_id))
        s.commit()
