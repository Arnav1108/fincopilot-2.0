import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from app.config import Settings
from app.models.document import DocumentType
from app.schemas.document import ChunkResult
from app.schemas.tools.document_retrieval import DocumentRetrievalInput
from app.tools.document_retrieval import TOOL_MAX_TOP_K, DocumentRetrievalTool
from tests.test_retrieval_service import db, test_user  # noqa: F401  (DB fixtures)

_TOOL = DocumentRetrievalTool()
_USER_ID = uuid.uuid4()
_CONV_ID = uuid.uuid4()


def _make_chunk(ticker: str | None = None, doc_type: str | None = None) -> ChunkResult:
    meta: dict = {}
    if ticker:
        meta["ticker"] = ticker
    if doc_type:
        meta["doc_type"] = doc_type
    return ChunkResult(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        similarity_score=0.9,
        content="sample content",
        metadata=meta,
    )


def _patch_retrieval(chunks: list[ChunkResult]):
    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)

    mock_factory = MagicMock(return_value=mock_session)

    retrieve_mock = AsyncMock(return_value=chunks)

    return (
        patch("app.tools.document_retrieval.AsyncSessionFactory", mock_factory),
        patch("app.tools.document_retrieval.retrieval_service.retrieve", retrieve_mock),
        retrieve_mock,
    )


@pytest.mark.asyncio
async def test_no_filters_returns_top_k():
    chunks = [_make_chunk() for _ in range(5)]
    p_factory, p_retrieve, retrieve_mock = _patch_retrieval(chunks)
    with p_factory, p_retrieve:
        result = await _TOOL(DocumentRetrievalInput(query="test query", user_id=_USER_ID, conversation_id=_CONV_ID))
    assert len(result.chunks) == 5


@pytest.mark.asyncio
async def test_empty_result_is_not_error():
    p_factory, p_retrieve, _ = _patch_retrieval([])
    with p_factory, p_retrieve:
        result = await _TOOL(DocumentRetrievalInput(query="nothing here", user_id=_USER_ID, conversation_id=_CONV_ID))
    assert result.chunks == []


@pytest.mark.asyncio
async def test_user_id_always_scoped():
    specific_user = uuid.uuid4()
    p_factory, p_retrieve, retrieve_mock = _patch_retrieval([])
    with p_factory, p_retrieve:
        await _TOOL(DocumentRetrievalInput(query="test", user_id=specific_user, conversation_id=_CONV_ID))
    call_kwargs = retrieve_mock.call_args
    assert call_kwargs.kwargs["user_id"] == specific_user


# ── Filter passthrough and top_k clamp (plan S3-11; spec reqs 56-60a) ──────────

def _input(**kwargs) -> DocumentRetrievalInput:
    return DocumentRetrievalInput(query="earnings", user_id=_USER_ID, conversation_id=_CONV_ID, **kwargs)


@pytest.mark.parametrize("raw, expected", [
    ("10-K", DocumentType.filing_10k), ("10-k", DocumentType.filing_10k), ("10K", DocumentType.filing_10k),
    ("10 k", DocumentType.filing_10k), ("Annual", DocumentType.filing_10k),
    ("10-Q", DocumentType.filing_10q), ("10q", DocumentType.filing_10q), ("10 Q", DocumentType.filing_10q),
    ("quarterly", DocumentType.filing_10q), ("transcript", DocumentType.transcript),
    (DocumentType.other, DocumentType.other), ("8-K", None), ("", None), (None, None),
])
def test_doc_type_mapping(raw, expected):
    model = _input(doc_type=raw)
    assert model.doc_type == expected
    assert model._doc_type_ignored is (raw is not None and expected is None)


@pytest.mark.parametrize("raw, expected", [(" aapl ", "AAPL"), ("MSFT", "MSFT"), ("   ", None), ("", None), (None, None)])
def test_ticker_normalised(raw, expected):
    assert _input(ticker=raw).ticker == expected


def test_top_k_has_no_upper_bound_but_must_be_positive():
    assert _input(top_k=50).top_k == 50
    with pytest.raises(ValidationError):
        _input(top_k=0)


def test_tool_max_top_k_equals_default_rerank_max():
    # X2 (req 60a).
    assert TOOL_MAX_TOP_K == Settings.model_fields["RERANK_MAX"].default == 10


@pytest.mark.parametrize("requested, sent, clamped", [(11, 10, True), (50, 10, True), (10, 10, False), (3, 3, False)])
@pytest.mark.asyncio
async def test_top_k_clamped_to_ten(requested, sent, clamped):
    p_factory, p_retrieve, retrieve_mock = _patch_retrieval([])
    with p_factory, p_retrieve, capture_logs() as logs:
        await _TOOL(_input(top_k=requested))
    assert retrieve_mock.call_args.kwargs["top_k"] == sent
    warnings = [e for e in logs if e["event"] == "top_k_clamped"]
    assert warnings == ([{"event": "top_k_clamped", "requested_top_k": requested, "clamped_top_k": 10,
                          "log_level": "warning"}] if clamped else [])


@pytest.mark.asyncio
async def test_filters_passed_as_keywords_and_fiscal_year_ignored():
    p_factory, p_retrieve, retrieve_mock = _patch_retrieval([])
    with p_factory, p_retrieve, capture_logs() as logs:
        await _TOOL(_input(ticker=" aapl ", doc_type="annual", fiscal_year=2024))
    kwargs = retrieve_mock.call_args.kwargs
    assert kwargs["ticker"] == "AAPL" and kwargs["form_type"] == DocumentType.filing_10k
    assert "fiscal_year" not in kwargs and kwargs["doc_ids"] is None
    ignored = [e for e in logs if e["event"] == "document_retrieval_filter_ignored"]
    assert ignored == [{"event": "document_retrieval_filter_ignored", "filter": "fiscal_year",
                        "reason": "flag_off", "log_level": "info"}]  # ingestion v2 req 43
    (filters,) = [e for e in logs if e["event"] == "document_retrieval_filters"]
    assert (filters["ticker"], filters["doc_type"], filters["doc_ids"], filters["result_count"]) == (True, True, False, 0)


@pytest.mark.parametrize("mode", ["lenient", "strict"])
@pytest.mark.asyncio
async def test_fiscal_year_passed_through_when_the_flag_is_on(monkeypatch, mode):
    from app.config import settings

    monkeypatch.setattr(settings, "FISCAL_FILTER", mode)
    p_factory, p_retrieve, retrieve_mock = _patch_retrieval([])
    with p_factory, p_retrieve, capture_logs() as logs:
        await _TOOL(_input(fiscal_year=2026))
        await _TOOL(_input())
    assert retrieve_mock.call_args_list[0].kwargs["fiscal_year"] == 2026
    assert "fiscal_year" not in retrieve_mock.call_args_list[1].kwargs  # none given: nothing passed
    assert not [e for e in logs if e["event"] == "document_retrieval_filter_ignored"]


@pytest.mark.asyncio
async def test_unrecognised_doc_type_is_dropped_and_logged_without_its_value():
    p_factory, p_retrieve, retrieve_mock = _patch_retrieval([])
    with p_factory, p_retrieve, capture_logs() as logs:
        await _TOOL(_input(doc_type="proxy-statement-xyz"))
    assert retrieve_mock.call_args.kwargs["form_type"] is None
    ignored = [e for e in logs if e["event"] == "document_retrieval_filter_ignored"]
    assert ignored == [{"event": "document_retrieval_filter_ignored", "filter": "doc_type",
                        "reason": "unrecognised", "log_level": "info"}]
    assert "proxy-statement-xyz" not in repr(logs)


@pytest.mark.asyncio
async def test_tool_filter_end_to_end(db, test_user):
    # The tool's ticker/doc_type reach the SQL legs of the real retrieve (reqs 55, 59).
    from tests.test_retrieval_service import _mock_openai, _with_cosine, make_chunk, make_conversation, make_document

    conv = await make_conversation(db, test_user.id)
    expected = None
    for i, (ticker, form) in enumerate([("AAPL", DocumentType.filing_10k), ("AAPL", DocumentType.filing_10q),
                                        ("MSFT", DocumentType.filing_10k)]):
        doc = await make_document(db, test_user.id, conv.id)
        doc.ticker, doc.doc_type = ticker, form
        chunk = await make_chunk(db, doc.id, test_user.id, conv.id, "revenue grew", _with_cosine(0.9 - i / 10, i), 0)
        chunk.ticker, chunk.form_type = ticker, form
        await db.commit()
        if (ticker, form) == ("AAPL", DocumentType.filing_10k):
            expected = chunk.id

    @asynccontextmanager
    async def same_session():
        yield db

    query_emb = [0.0] * 1535 + [1.0]
    with patch("app.tools.document_retrieval.AsyncSessionFactory", same_session), \
            patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(query_emb)):
        result = await _TOOL(DocumentRetrievalInput(
            query="revenue", user_id=test_user.id, conversation_id=conv.id, ticker="aapl", doc_type="10-k", top_k=50,
        ))
    assert [c.chunk_id for c in result.chunks] == [expected]
    assert result.chunks[0].metadata["doc_ticker"] == "AAPL" and result.chunks[0].document_type == "10-K"
