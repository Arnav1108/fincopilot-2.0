"""Promote ticker and form_type to document_chunks for SQL-side filters

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-12

Retrieval v2 (spec reqs 65-68, D7). Adds document_chunks.ticker (TEXT NULL) and
document_chunks.form_type (the existing document_type enum, NULL), backfills them from
documents one document at a time, then creates ix_document_chunks_conv_ticker_form
concurrently. The backfill and the index run in autocommit blocks (the 0007 pattern),
so each document's UPDATE commits on its own and the index build does not hold a
transaction open.

Plan amendment A32: the backfill writes NULLIF(upper(btrim(ticker, E' \\t\\r\\n')), ''), so an
empty or whitespace-only (space, tab, CR, LF) document ticker becomes NULL on its chunks,
as ingestion's str.strip() does (req 70).
"""
import logging

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

INDEX_NAME = "ix_document_chunks_conv_ticker_form"

BACKFILL_ONE_DOCUMENT = sa.text("""
    UPDATE document_chunks
    SET ticker = NULLIF(upper(btrim(d.ticker, E' \\t\\r\\n')), ''), form_type = d.doc_type
    FROM documents d
    WHERE d.id = document_chunks.document_id
      AND document_chunks.document_id = :doc_id
""")


def upgrade() -> None:
    op.add_column("document_chunks", sa.Column("ticker", sa.Text(), nullable=True))
    op.add_column(
        "document_chunks",
        # The existing enum; never re-created here (req 65).
        sa.Column("form_type", postgresql.ENUM(name="document_type", create_type=False), nullable=True),
    )

    # autocommit_block commits the column DDL above, then runs each statement in
    # autocommit mode: one committed UPDATE per document (req 66).
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        doc_ids = bind.execute(
            sa.text("SELECT DISTINCT document_id FROM document_chunks ORDER BY document_id")
        ).scalars().all()
        rows = 0
        for doc_id in doc_ids:
            rows += bind.execute(BACKFILL_ONE_DOCUMENT, {"doc_id": doc_id}).rowcount
        log.info("0012 backfill: %d documents, %d chunk rows updated", len(doc_ids), rows)

    # CONCURRENTLY cannot run inside a transaction block (req 67, pattern of 0007:64-70).
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX_NAME}
            ON document_chunks (conversation_id, ticker, form_type)
        """))


def downgrade() -> None:
    # Req 68: the index first, then form_type, then ticker.
    op.execute(sa.text(f"DROP INDEX IF EXISTS {INDEX_NAME}"))
    op.drop_column("document_chunks", "form_type")
    op.drop_column("document_chunks", "ticker")
