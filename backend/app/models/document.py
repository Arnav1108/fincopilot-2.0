import enum
import uuid
from datetime import date, datetime
from typing import Optional

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from pgvector.sqlalchemy import Vector

from app.database import Base


class DocumentType(str, enum.Enum):
    filing_10k = "10-K"
    filing_10q = "10-Q"
    transcript = "transcript"
    presentation = "presentation"
    research_note = "research_note"
    other = "other"


class DocumentStatus(str, enum.Enum):
    pending = "pending"
    processing = "processing"
    ready = "ready"
    failed = "failed"


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    filename: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_url: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    doc_type: Mapped[DocumentType] = mapped_column(
        sa.Enum(DocumentType, name="document_type", create_type=False, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    ticker: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    filing_date: Mapped[Optional[date]] = mapped_column(sa.Date, nullable=True)
    status: Mapped[DocumentStatus] = mapped_column(
        sa.Enum(DocumentStatus, name="document_status", create_type=False),
        nullable=False,
        default=DocumentStatus.pending,
        server_default="pending",
    )
    chunk_count: Mapped[Optional[int]] = mapped_column(sa.Integer, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())

    user: Mapped["User"] = relationship("User", back_populates="documents")
    chunks: Mapped[list["DocumentChunk"]] = relationship("DocumentChunk", back_populates="document")


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    # Req 69: declared here so create_all test schemas match migration 0012.
    __table_args__ = (
        sa.Index("ix_document_chunks_conv_ticker_form", "conversation_id", "ticker", "form_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        sa.ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chunk_index: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    content: Mapped[str] = mapped_column(sa.Text, nullable=False)
    content_tsv: Mapped[Optional[str]] = mapped_column(
        TSVECTOR(),
        sa.Computed("to_tsvector('english', content)", persisted=True),
        nullable=True,
        deferred=True,
    )
    embedding: Mapped[Optional[list]] = mapped_column(Vector(1536), nullable=True)
    chunk_metadata: Mapped[Optional[dict]] = mapped_column("metadata", JSONB, nullable=True)
    # Copies of Document.ticker / Document.doc_type for SQL-side filters (reqs 65, 69, 70).
    ticker: Mapped[Optional[str]] = mapped_column(sa.Text, nullable=True)
    form_type: Mapped[Optional[DocumentType]] = mapped_column(
        sa.Enum(DocumentType, name="document_type", create_type=False, values_callable=lambda x: [e.value for e in x]),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())

    document: Mapped["Document"] = relationship("Document", back_populates="chunks")
    user: Mapped["User"] = relationship("User")
