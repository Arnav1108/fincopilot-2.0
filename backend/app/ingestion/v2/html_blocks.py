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

from app.ingestion.v2.constants import SHORT_BLOCK_MAX_CHARS
from app.ingestion.v2.facts import FiscalFacts, extract_facts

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
    facts: FiscalFacts = field(default_factory=FiscalFacts)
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


# ── Tables (reqs 14-17) ────────────────────────────────────────────────────────
# The serialisation contract keeps golden quotes valid: the table's strings are
# emitted exactly once, in document order (v1's order), with " | " between cells and
# "\n" between rows; nothing is added, dropped or reordered, so
# normalise(serialised) == normalise(table.get_text(" ", strip=True)).

_PREFIX_FILLER = re.compile(r"^[$€£¥(]+$")  # attaches to the following cell
_SUFFIX_FILLER = re.compile(r"^[%)]+$")  # attaches to the preceding cell ("%", ")", ")%")
_DIGIT = re.compile(r"\d")
_HEADING_LIKE = re.compile(r"^\s*(part\s+(i{1,3}|iv)\b|item\s+\d{1,2}[a-c]?\b)", re.IGNORECASE)


def _owner(node, table: Tag) -> tuple[Tag | None, Tag | None]:
    """The outermost row and cell of *table* that contain *node* (nested tables fold into their cell)."""
    row = cell = None
    parent = node.parent
    while parent is not None and parent is not table:
        if parent.name in ("td", "th"):
            cell = parent
        elif parent.name == "tr":
            row = parent
        parent = parent.parent
    return row, cell


def table_rows(table: Tag) -> tuple[list[list[str]], list[bool]]:
    """Rows of cell texts in document order, and per row whether it is a ``<thead>``/all-``<th>`` row.

    Empty cells never appear (they hold no string). A string outside every row (a
    ``<caption>``, stray text) is a one-cell row of its own, at its position.
    """
    rows: list[list[list[str]]] = []
    flags: list[bool] = []
    row_pos: dict[int, int] = {}
    cell_pos: dict[int, dict] = {}
    for s in table.find_all(string=True):
        if not _is_text(s) or not s.strip():
            continue
        row, cell = _owner(s, table)
        if row is None:
            rows.append([[s.strip()]])
            flags.append(False)
            continue
        if id(row) not in row_pos:
            row_pos[id(row)] = len(rows)
            cell_pos[id(row)] = {}
            rows.append([])
            cells = row.find_all(["td", "th"], recursive=False)
            flags.append(row.find_parent("thead") is not None or bool(cells) and all(c.name == "th" for c in cells))
        r = rows[row_pos[id(row)]]
        key = id(cell) if cell is not None else ("loose", id(s))
        if key not in cell_pos[id(row)]:
            cell_pos[id(row)][key] = len(r)
            r.append([])
        r[cell_pos[id(row)][key]].append(s.strip())
    return [[collapse(" ".join(c)) for c in r] for r in rows], flags


def is_layout_table(rows: list[list[str]]) -> bool:
    """Req 17: one row, one non-empty column, or fewer than 4 non-empty cells in total."""
    return len(rows) <= 1 or all(len(r) <= 1 for r in rows) or sum(len(r) for r in rows) < 4


def merge_fillers(cells: list[str]) -> list[str]:
    """Req 14: a ``$``/``(`` cell joins the next cell, a ``%``/``)`` cell the previous one (order kept)."""
    out: list[str] = []
    pending: list[str] = []
    for c in cells:
        if _PREFIX_FILLER.match(c):
            pending.append(c)
        elif _SUFFIX_FILLER.match(c) and out and not pending:
            out[-1] = f"{out[-1]} {c}"
        else:
            out.append(" ".join([*pending, c]))
            pending = []
    if pending:
        if out:
            out[-1] = " ".join([out[-1], *pending])
        else:
            out.append(" ".join(pending))
    return out


def serialise_rows(rows) -> str:
    return "\n".join(" | ".join(r) for r in rows)


def count_header_rows(rows: list[list[str]], flags: list[bool]) -> int:
    """Req 15: leading ``<thead>``/``<th>`` rows; else row 0 when it is all non-numeric and row 1 numeric."""
    n = 0
    while n < len(flags) and flags[n]:
        n += 1
    if n == 0 and len(rows) >= 2:
        if not any(_DIGIT.search(c) for c in rows[0]) and any(_DIGIT.search(c) for c in rows[1]):
            n = 1
    return n


class _Walker:
    def __init__(self) -> None:
        self.blocks: list[Block] = []

    def text_block(self, pieces: list, tag: str = "", in_table: bool = False) -> None:
        words = [s for p in pieces for s in _strings(p)]
        text = collapse(" ".join(words))
        if text:
            self.blocks.append(Block(kind="text", text=text, tag=tag, in_table=in_table))

    def table_block(self, table: Tag) -> None:
        rows, header_flags = table_rows(table)
        if not rows:
            return
        if is_layout_table(rows):
            # Req 17: emitted as text, flagged so section detection can tell (req 20).
            self.text_block([table], tag="table", in_table=True)
            return
        merged = tuple(tuple(merge_fillers(r)) for r in rows)
        self.blocks.append(Block(
            kind="table", text=serialise_rows(merged), tag="table", rows=merged,
            header_rows=count_header_rows(rows, header_flags), title=self._title(),
        ))

    def _title(self) -> str | None:
        """Req 16: the immediately preceding short text block, unless it looks like a heading."""
        if not self.blocks:
            return None
        prev = self.blocks[-1]
        if prev.kind != "text" or prev.in_table or len(prev.text) > SHORT_BLOCK_MAX_CHARS:
            return None
        return None if _HEADING_LIKE.match(prev.text) else prev.text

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
    facts = extract_facts(soup)  # before drop_hidden: the year/period focus live in ix:header
    drop_hidden(soup)
    root = soup.body or soup
    walker = _Walker()
    walker.walk(root)
    return ParsedDocument(blocks=walker.blocks, facts=facts)
