from __future__ import annotations

import structlog

from app.config import settings
from app.database import AsyncSessionFactory
from app.schemas.tools.document_retrieval import DocumentRetrievalInput, DocumentRetrievalOutput
from app.services.retrieval import retrieval_service
from app.tools.base import BaseTool

logger = structlog.get_logger(__name__)

# Spec req 60a: the most chunks one tool call asks for; equals the default RERANK_MAX.
TOOL_MAX_TOP_K = 10


class DocumentRetrievalTool(BaseTool[DocumentRetrievalInput, DocumentRetrievalOutput]):
    async def __call__(self, input: DocumentRetrievalInput) -> DocumentRetrievalOutput:  # noqa: A002
        logger.debug("tool_called", tool_name="document_retrieval", query_length=len(input.query))

        top_k = input.top_k
        if top_k > TOOL_MAX_TOP_K:
            logger.warning("top_k_clamped", requested_top_k=top_k, clamped_top_k=TOOL_MAX_TOP_K)
            top_k = TOOL_MAX_TOP_K
        if input._doc_type_ignored:
            logger.info("document_retrieval_filter_ignored", filter="doc_type", reason="unrecognised")
        # Ingestion v2 req 43: fiscal_year reaches retrieve only when FISCAL_FILTER is not off.
        fiscal = {}
        if input.fiscal_year is not None and settings.FISCAL_FILTER == "off":
            logger.info("document_retrieval_filter_ignored", filter="fiscal_year", reason="flag_off")
        elif input.fiscal_year is not None:
            fiscal = {"fiscal_year": input.fiscal_year}

        # Spec req 59: the filters run in SQL on both retrieval legs.
        async with AsyncSessionFactory() as db:
            chunks = await retrieval_service.retrieve(
                db=db,
                user_id=input.user_id,
                conversation_id=input.conversation_id,
                query=input.query,
                top_k=top_k,
                doc_ids=input.doc_ids or None,
                ticker=input.ticker,
                form_type=input.doc_type,
                **fiscal,
            )
        logger.debug(
            "document_retrieval_filters",
            ticker=input.ticker is not None,
            doc_type=input.doc_type is not None,
            doc_ids=bool(input.doc_ids),
            result_count=len(chunks),
        )

        out = DocumentRetrievalOutput(chunks=chunks)
        logger.debug("tool_succeeded", tool_name="document_retrieval", chunk_count=len(chunks))
        return out
