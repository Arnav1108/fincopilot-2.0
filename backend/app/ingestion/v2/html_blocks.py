"""v2 HTML parser: ordered leaf blocks with nothing emitted twice (spec reqs 10-17).

``parse_html(raw)`` is pure (D-P2-7): bytes in, a ``ParsedDocument`` out; no
database, network or settings. It never calls or changes v1's ``_parse_html``.

Traversal (req 11): blocks come out in document order. A ``table`` is one table
block and is not descended into. A block-level element (``p``, ``div``, ``li``,
``h1``-``h6`` and the other block tags below) with no block-level descendant is one
text block; one with block descendants is not itself a block, and the inline text
around its block children becomes anonymous text blocks, so no text is lost and none
repeats. Hidden content (req 12) is removed first: ``script``, ``style``,
``ix:header`` and any element whose inline style has ``display:none``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from bs4 import BeautifulSoup, CData, NavigableString, Tag

BLOCK_TAGS = frozenset({
    "p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table",
    "ul", "ol", "dl", "dt", "dd", "blockquote", "section", "article", "center", "pre", "hr",
})
HIDDEN_TAGS = ("script", "style", "ix:header", "head", "noscript", "template")
_DISPLAY_NONE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
_TEXT_TYPES = (NavigableString, CData)


@dataclass
class Block:
    kind: Literal["text", "table"]
    text: str  # text: whitespace-collapsed; table: the serialised table (req 14)
    tag: str = ""
    in_table: bool = False  # a text block that came from a layout table (req 17)
    rows: tuple[tuple[str, ...], ...] = ()  # table cells per row, after filler merging
    header_rows: int = 0  # leading rows that are header rows (req 15)
    title: str | None = None  # table caption from the preceding short block (req 16)
    page: int | None = None  # 0-based page (PDF only)


@dataclass
class ParsedDocument:
    blocks: list[Block]
    facts: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def decode(raw: bytes) -> str:
    """Decode once, UTF-8 with replacement (as v1), newlines translated as v1's text-mode read."""
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def collapse(text: str) -> str:
    return " ".join(text.split())


def _is_text(node) -> bool:
    return type(node) in _TEXT_TYPES


def _strings(node) -> list[str]:
    """The stripped, non-empty strings under *node*, in order (v1's ``get_text(" ", strip=True)``)."""
    if _is_text(node):
        s = node.strip()
        return [s] if s else []
    if not isinstance(node, Tag):
        return []
    return [s.strip() for s in node.find_all(string=True) if _is_text(s) and s.strip()]


def drop_hidden(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(HIDDEN_TAGS):
        tag.decompose()
    for tag in soup.find_all(style=_DISPLAY_NONE):
        tag.decompose()


def _has_block_descendant(tag: Tag) -> bool:
    return tag.find(BLOCK_TAGS) is not None


class _Walker:
    def __init__(self) -> None:
        self.blocks: list[Block] = []

    def text_block(self, pieces: list, tag: str = "", in_table: bool = False) -> None:
        words = [s for p in pieces for s in _strings(p)]
        text = collapse(" ".join(words))
        if text:
            self.blocks.append(Block(kind="text", text=text, tag=tag, in_table=in_table))

    def table_block(self, table: Tag) -> None:
        text = collapse(" ".join(_strings(table)))
        if text:
            self.blocks.append(Block(kind="table", text=text, tag="table"))

    def walk(self, node: Tag) -> None:
        run: list = []
        for child in list(node.children):
            if _is_text(child):
                run.append(child)
                continue
            if not isinstance(child, Tag):
                continue  # comments, doctype, processing instructions
            if child.name == "table":
                self.text_block(run)
                run = []
                self.table_block(child)
            elif _has_block_descendant(child):
                self.text_block(run)
                run = []
                self.walk(child)
            elif child.name in BLOCK_TAGS:
                self.text_block(run)
                run = []
                self.text_block([child], tag=child.name)
            else:
                run.append(child)  # inline element with no block inside
        self.text_block(run)


def parse_html(raw: bytes) -> ParsedDocument:
    soup = BeautifulSoup(decode(raw), "html.parser")
    drop_hidden(soup)
    root = soup.body or soup
    walker = _Walker()
    walker.walk(root)
    return ParsedDocument(blocks=walker.blocks)
