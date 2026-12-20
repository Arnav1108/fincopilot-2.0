"""Record the v1 ingestion parity fixture (ingestion-v2 plan S0-1; spec req 3).

Run once, before any ``backend/app`` edit, from ``backend/``:

    python -m tests.fixtures._record_ingestion_v1

It writes ``tests/fixtures/ingestion_v1_parity.json``: for a synthetic HTML filing
(nested div/p, two tables, about 2,500 tokens of source text) and a mocked 3-page
PDF, the ordered ``content`` and ``page_numbers`` of every chunk the unmodified v1
path (``_parse_html`` / ``_parse_pdf`` -> ``_build_chunks`` -> ``ingest_document``)
stores, and the sizes of the embedding batches it sends at a fixed
``EMBEDDING_BATCH_SIZE``. ``test_v1_output_unchanged`` re-runs the same capture and
compares. The inputs and the capture live here so the recorder and the test can
never drift apart. No database, no network: the session and the embedding client
are mocks.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

FIXTURE_PATH = Path(__file__).with_name("ingestion_v1_parity.json")
EMBEDDING_BATCH_SIZE = 3
NESTED_MARKER = "Marker paragraph nested three levels deep for the duplication check."

_WORDS = (
    "revenue operating margin segment fiscal quarter liquidity capital expenditure "
    "headcount supply chain demand pricing currency exposure guidance outlook "
    "inventory backlog services cloud hardware software licensing regulatory "
    "litigation tax depreciation amortization goodwill impairment dividend buyback"
).split()


def _sentence(seed: int, length: int = 14) -> str:
    words = [_WORDS[(seed * 7 + k * 3) % len(_WORDS)] for k in range(length)]
    return words[0].capitalize() + " " + " ".join(words[1:]) + "."


def _paragraph(seed: int, sentences: int = 5) -> str:
    return " ".join(_sentence(seed * 11 + s) for s in range(sentences))


def synthetic_html() -> bytes:
    """A deterministic SEC-like page: nested div/p blocks, two tables, a script."""
    body: list[str] = ["<html><head><style>.x{color:red}</style>"
                       "<script>var ignored = 1;</script></head><body>"]
    body.append("<div><h2>PART I</h2><div><h3>Item 1. Business</h3>")
    for i in range(6):
        body.append(f"<div><p>{_paragraph(i)}</p></div>")
    body.append(f"<div><div><p>{NESTED_MARKER}</p></div></div>")
    body.append("<p>The company\u2019s results\u00a0improved versus the prior period.</p></div></div>")
    body.append("<div><h3>Item 7. Management\u2019s Discussion and Analysis</h3>")
    for i in range(6, 12):
        body.append(f"<p>{_paragraph(i)}</p>")
    body.append(
        "<table><tr><td>Segment</td><td>2026</td><td></td><td>2025</td></tr>"
        "<tr><td><p>Americas</p></td><td>$</td><td>178,353</td><td>167,045</td></tr>"
        "<tr><td>Greater China</td><td>82,378</td><td>28</td><td>%</td></tr>"
        "<tr><td>Europe</td><td>(4</td><td>)</td><td>101,328</td></tr></table>"
    )
    for i in range(12, 18):
        body.append(f"<div><p>{_paragraph(i)}</p><p>{_paragraph(i + 40, 3)}</p></div>")
    body.append(
        "<table><thead><tr><th>Metric</th><th>Q3</th><th>Q2</th></tr></thead>"
        "<tr><td>Net income</td><td>$ 120,067</td><td>$ 72,880</td></tr>"
        "<tr><td>Diluted EPS</td><td>6.11</td><td>4.02</td></tr></table>"
    )
    for i in range(18, 22):
        body.append(f"<div><span>{_paragraph(i)}</span></div>")
    body.append("</div></body></html>")
    return "\n".join(body).encode("utf-8")


def pdf_pages() -> list[str]:
    """Text of the three mocked PDF pages (about 500, 700 and 300 tokens)."""
    return [
        " ".join(_paragraph(100 + i) for i in range(6)),
        " ".join(_paragraph(200 + i) for i in range(9)),
        " ".join(_paragraph(300 + i) for i in range(4)),
    ]


def _mock_reader(pages: list[str]) -> MagicMock:
    reader = MagicMock()
    reader.pages = []
    for text in pages:
        page = MagicMock()
        page.extract_text.return_value = text
        reader.pages.append(page)
    return reader


def capture_v1(kind: str) -> dict:
    """Run ``ingest_document`` (defaults) on the synthetic input; return what it stored."""
    from app.config import settings
    from app.models.document import DocumentStatus, DocumentType
    from app.tasks.ingestion import ingest_document

    doc_id = str(uuid.uuid4())
    doc = MagicMock()
    doc.id = uuid.UUID(doc_id)
    doc.user_id = uuid.uuid4()
    doc.filename = f"parity.{kind}"
    doc.ticker = "TEST"
    doc.doc_type = DocumentType.filing_10k
    db = MagicMock()
    db.get.return_value = doc

    batches: list[list[str]] = []

    def _embed(model, input):  # noqa: A002 - the OpenAI keyword
        batches.append(list(input))
        return MagicMock(data=[MagicMock(embedding=[0.0] * 1536) for _ in input])

    client = MagicMock()
    client.embeddings.create.side_effect = _embed

    if kind == "html":
        fd, path = tempfile.mkstemp(suffix=".html")
        with os.fdopen(fd, "wb") as fh:  # binary: no newline translation
            fh.write(synthetic_html())
        reader_patch = patch("app.tasks.ingestion.pypdf.PdfReader", side_effect=AssertionError("no pdf"))
    elif kind == "pdf":
        path = "/nonexistent/parity.pdf"
        reader_patch = patch("app.tasks.ingestion.pypdf.PdfReader", return_value=_mock_reader(pdf_pages()))
    else:
        raise ValueError(kind)

    try:
        with patch("app.tasks.ingestion._SessionLocal", return_value=db), reader_patch, \
             patch("app.tasks.ingestion.openai.OpenAI", return_value=client), \
             patch("app.tasks.ingestion.time.sleep"), \
             patch.object(settings, "EMBEDDING_BATCH_SIZE", EMBEDDING_BATCH_SIZE):
            ingest_document.apply(args=[doc_id, path, kind, str(uuid.uuid4())])
    finally:
        if kind == "html" and os.path.exists(path):
            os.remove(path)

    assert doc.status == DocumentStatus.ready, f"v1 {kind} ingestion did not finish: {doc.status!r}"
    stored = db.add_all.call_args.args[0]
    chunks = [{"content": c.content, "page_numbers": c.chunk_metadata["page_numbers"]} for c in stored]
    return {
        "chunks": chunks,
        "embedding_batches": [len(b) for b in batches],
        "embedding_inputs_equal_content": [x for b in batches for x in b] == [c["content"] for c in chunks],
    }


def record() -> dict:
    return {
        "_about": "v1 parity fixture (ingestion-v2 plan S0-1). Recorded by tests/fixtures/"
                  "_record_ingestion_v1.py on the unmodified v1 code. Do not edit by hand.",
        "embedding_batch_size": EMBEDDING_BATCH_SIZE,
        "html": capture_v1("html"),
        "pdf": capture_v1("pdf"),
    }


if __name__ == "__main__":
    data = record()
    FIXTURE_PATH.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    for kind in ("html", "pdf"):
        print(kind, "chunks:", len(data[kind]["chunks"]), "batches:", data[kind]["embedding_batches"])
