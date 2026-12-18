"""v2 PDF blocks: page text to text blocks tagged with their 0-based page (spec req 27, Q5, Q11).

``pdf_blocks(pages)`` takes v1's extraction, ``[(page_index, text), ...]`` from
``pypdf`` (``app.tasks.ingestion._parse_pdf``), and returns a ``ParsedDocument`` whose
blocks are the pages' paragraphs (split at blank lines, whitespace collapsed), each with
``page`` set. A blank page yields no block and later pages keep their own index. PDF
tables stay text (Q5). Pure: no I/O, no settings.
"""
from __future__ import annotations

import re
from typing import Iterable

from app.ingestion.v2.html_blocks import Block, ParsedDocument, collapse

_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")


def pdf_blocks(pages: Iterable[tuple[int, str]]) -> ParsedDocument:
    blocks = [Block(kind="text", text=text, tag="p", page=index)
              for index, raw in pages
              for text in (collapse(p) for p in _PARAGRAPH_BREAK.split(raw or ""))
              if text]
    return ParsedDocument(blocks=blocks)
