from __future__ import annotations

import uuid

from typing import Any

from pydantic import BaseModel, Field

from app.models.document import DocumentType
from app.schemas.document import ChunkResult

# Spec req 56: case-insensitive aliases for the two filing types.
_DOC_TYPE_ALIASES = {
    **{alias: DocumentType.filing_10k for alias in ("10-k", "10k", "10 k", "annual")},
    **{alias: DocumentType.filing_10q for alias in ("10-q", "10q", "10 q", "quarterly")},
}


def normalise_ticker(value: Any) -> str | None:
    """Spec req 57: stripped and upper-cased; empty becomes None."""
    if value is None:
        return None
    return str(value).strip().upper() or None


def normalise_doc_type(value: Any) -> DocumentType | None:
    """Spec req 56: a DocumentType, an alias of 10-K/10-Q, or None for anything else."""
    if value is None or isinstance(value, DocumentType):
        return value
    text = str(value)
    alias = _DOC_TYPE_ALIASES.get(text.strip().lower())
    if alias is not None:
        return alias
    try:
        return DocumentType(text)
    except ValueError:
        return None


class DocumentRetrievalInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=8000)
    user_id: uuid.UUID
    conversation_id: uuid.UUID
    top_k: int = Field(5, ge=1, le=20)
    ticker: str | None = None
    doc_type: str | None = None
    fiscal_year: int | None = None
    doc_ids: list[uuid.UUID] | None = Field(default=None, max_length=10)


class DocumentRetrievalOutput(BaseModel):
    chunks: list[ChunkResult]
