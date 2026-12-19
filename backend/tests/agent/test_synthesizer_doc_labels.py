from __future__ import annotations

from app.agent.synthesizer import _SYSTEM_PROMPT_RAG, _doc_label


# ---------------------------------------------------------------------------
# _doc_label helper — pure function tests, no mocks needed
# ---------------------------------------------------------------------------

def test_doc_label_uses_doc_filename():
    assert _doc_label({"doc_filename": "apple_q2_2024.pdf"}) == "apple_q2_2024.pdf"


def test_doc_label_truncates_to_60_chars():
    long_name = "x" * 70
    result = _doc_label({"doc_filename": long_name})
    assert len(result) == 60
    assert result == long_name[:60]


def test_doc_label_falls_back_to_document_id_prefix():
    meta = {"document_id": "a1b2c3d4-0000-0000-0000-000000000000"}
    assert _doc_label(meta) == "a1b2c3d4"


def test_doc_label_unknown_when_no_fields():
    assert _doc_label({}) == "unknown"


def test_doc_label_none_metadata():
    assert _doc_label(None) == "unknown"


def test_doc_label_prefers_doc_filename_over_document_id():
    meta = {
        "doc_filename": "apple_q2.pdf",
        "document_id": "a1b2c3d4-0000-0000-0000-000000000000",
    }
    assert _doc_label(meta) == "apple_q2.pdf"


# ---------------------------------------------------------------------------
# _SYSTEM_PROMPT_RAG — comparison rule is present
# ---------------------------------------------------------------------------

def test_system_prompt_rag_has_comparison_rule():
    assert "multiple distinct source documents" in _SYSTEM_PROMPT_RAG


def test_system_prompt_rag_has_source_label_instruction():
    assert "[Source:" in _SYSTEM_PROMPT_RAG


# ---------------------------------------------------------------------------
# SYNTH_CHUNK_LABEL (ingestion v2 plan S7-3; Q4, A5)
# ---------------------------------------------------------------------------

_HEADER = "AAPL | 10-K | FY2026 | Item 7. Management's Discussion and Analysis"
_V2 = {"doc_filename": "aapl-20260926.htm", "context_header": _HEADER}
_V1 = {"doc_filename": "aapl-20260926.htm", "context_header": None}


def test_default_label_is_the_filename_with_or_without_a_header():
    from app.config import settings

    assert settings.SYNTH_CHUNK_LABEL == "filename"
    assert _doc_label(_V2) == _doc_label(_V1) == "aapl-20260926.htm"


def test_header_mode_labels_v2_by_header_and_v1_by_filename(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "SYNTH_CHUNK_LABEL", "header")
    assert _doc_label(_V2) == _HEADER
    assert _doc_label(_V1) == "aapl-20260926.htm"
    assert _doc_label({"context_header": "", "doc_filename": "f.pdf"}) == "f.pdf"


async def _prompt_through_executor(monkeypatch, label: str) -> str:
    """The synthesizer's user message for chunks normalised by the executor (executor.py's metadata spread)."""
    import uuid
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.agent import synthesizer
    from app.agent.executor import _normalize_chunks
    from app.config import settings
    from app.schemas.document import ChunkResult
    from app.schemas.tools.document_retrieval import DocumentRetrievalOutput

    monkeypatch.setattr(settings, "SYNTH_CHUNK_LABEL", label)
    output = DocumentRetrievalOutput(chunks=[
        ChunkResult(chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), similarity_score=0.9,
                    content="Net sales rose 6%.", metadata=_V2, document_filename="aapl-20260926.htm"),
        ChunkResult(chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), similarity_score=0.8,
                    content="Older v1 text.", metadata=_V1, document_filename="aapl-20260926.htm"),
    ])
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = "answer"
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=response)
    state = {"query": "How did net sales change?", "tool_results": {}, "reranked_chunks": _normalize_chunks(output),
             "analyst_profile": {}, "recent_messages": [], "conversation_summary": ""}
    with patch.object(synthesizer, "openai_client", client):
        await synthesizer.synthesizer_node(state)
    return client.chat.completions.create.call_args.kwargs["messages"][1]["content"]


async def test_header_label_reaches_the_synthesizer_prompt(monkeypatch):
    default = await _prompt_through_executor(monkeypatch, "filename")
    assert "[1] [Source: aapl-20260926.htm] Net sales rose 6%." in default
    assert "[2] [Source: aapl-20260926.htm] Older v1 text." in default and _HEADER not in default
    header = await _prompt_through_executor(monkeypatch, "header")
    assert f"[1] [Source: {_HEADER}] Net sales rose 6%." in header
    assert "[2] [Source: aapl-20260926.htm] Older v1 text." in header
    assert header.replace(_HEADER, "aapl-20260926.htm") == default  # nothing else in the prompt changes