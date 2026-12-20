from __future__ import annotations

import uuid

from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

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
    top_k: int = Field(5, ge=1)  # no upper bound: the tool clamps to TOOL_MAX_TOP_K (req 60a)
    ticker: str | None = None
    doc_type: DocumentType | None = None
    fiscal_year: int | None = None  # passed to retrieve only when FISCAL_FILTER is not off (ingestion v2 req 43)
    doc_ids: list[uuid.UUID] | None = Field(default=None, max_length=10)

    # True when a doc_type was given but not recognised (req 56); the tool logs it.
    _doc_type_ignored: bool = PrivateAttr(default=False)

    @field_validator("ticker", mode="before")
    @classmethod
    def _normalise_ticker(cls, value: Any) -> str | None:
        return normalise_ticker(value)

    @field_validator("doc_type", mode="before")
    @classmethod
    def _normalise_doc_type(cls, value: Any) -> DocumentType | None:
        return normalise_doc_type(value)

    @model_validator(mode="wrap")
    @classmethod
    def _track_ignored_doc_type(cls, data: Any, handler: Any) -> "DocumentRetrievalInput":
        model = handler(data)
        raw = data.get("doc_type") if isinstance(data, dict) else None
        model._doc_type_ignored = raw is not None and model.doc_type is None
        return model


class DocumentRetrievalOutput(BaseModel):
    chunks: list[ChunkResult]
