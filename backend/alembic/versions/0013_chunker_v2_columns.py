"""Chunker version, section, fiscal and header columns; document_sources

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-18

Ingestion v2 (spec reqs 30-34; plan S1-1; decision Q1 / amendment A3).

Upgrade, in order: six columns on document_chunks and four on documents (the
NOT NULL ones carry a constant default, which PostgreSQL 11+ stores in the
catalogue without rewriting the table; the round-trip test asserts relfilenode is
unchanged); the document_sources table for retained upload bytes; then
ix_document_chunks_conv_fiscal, built CONCURRENTLY in an autocommit block (the 0012
pattern). No CHECK constraints and no backfill (reqs 31-33): the defaults make every
existing row chunker v1, type text.

Downgrade refuses while any row has chunker_version = 2 on either table or
document_sources holds any row (req 34, A3), naming the counts; otherwise it drops
the table, the index, the document columns, then the chunk columns.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_document_chunks_conv_fiscal"
CHUNK_COLUMNS = ("chunker_version", "chunk_type", "section", "fiscal_year", "fiscal_period", "context_header")
DOCUMENT_COLUMNS = ("fiscal_year", "fiscal_period", "period_end", "chunker_version")


def _chunk_columns() -> list[sa.Column]:
    return [
        sa.Column("chunker_version", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("chunk_type", sa.Text(), nullable=False, server_default=sa.text("'text'")),
        sa.Column("section", sa.Text(), nullable=True),
        sa.Column("fiscal_year", sa.SmallInteger(), nullable=True),
        sa.Column("fiscal_period", sa.Text(), nullable=True),
        sa.Column("context_header", sa.Text(), nullable=True),
    ]


def _document_columns() -> list[sa.Column]:
    return [
        sa.Column("fiscal_year", sa.SmallInteger(), nullable=True),
        sa.Column("fiscal_period", sa.Text(), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=True),
        sa.Column("chunker_version", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
    ]


def upgrade() -> None:
    for column in _chunk_columns():
        op.add_column("document_chunks", column)
    for column in _document_columns():
        op.add_column("documents", column)

    op.create_table(
        "document_sources",
        sa.Column(
            "document_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    # CONCURRENTLY cannot run inside a transaction block (0012 pattern).
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX_NAME}
            ON document_chunks (conversation_id, fiscal_year)
        """))


def downgrade() -> None:
    bind = op.get_bind()
    chunks_v2 = bind.execute(sa.text("SELECT count(*) FROM document_chunks WHERE chunker_version = 2")).scalar()
    documents_v2 = bind.execute(sa.text("SELECT count(*) FROM documents WHERE chunker_version = 2")).scalar()
    sources = bind.execute(sa.text("SELECT count(*) FROM document_sources")).scalar()
    if chunks_v2 or documents_v2 or sources:
        raise RuntimeError(
            f"0013 downgrade refused: {chunks_v2} document_chunks rows and {documents_v2} documents rows "
            f"have chunker_version = 2, and document_sources holds {sources} rows. Re-ingest those "
            "documents to v1 first (python -m app.maintenance.reingest --to v1) and remove the "
            "retained sources; the downgrade would otherwise lose that information."
        )

    op.drop_table("document_sources")
    op.execute(sa.text(f"DROP INDEX IF EXISTS {INDEX_NAME}"))
    for name in reversed(DOCUMENT_COLUMNS):
        op.drop_column("documents", name)
    for name in reversed(CHUNK_COLUMNS):
        op.drop_column("document_chunks", name)
