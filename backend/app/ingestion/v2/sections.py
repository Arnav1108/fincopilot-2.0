"""Part/Item section detection over v2 blocks (ingestion-v2 spec reqs 19-22).

``detect_sections(blocks)`` returns contiguous, ordered ``Section`` runs that cover every
block exactly once, so each block gets a ``section`` key and ``section_title``. Keys are
``part{N}_item{ID}`` (``part1_item1a``, ``part2_item2``); the part is in the key because
10-Q Parts I and II both have Items 1 and 2. Blocks before the first heading form a run
with ``key=None``. Pure: no settings, no I/O.

Heading rule (req 20): after whitespace and non-breaking-space normalisation the text
matches ``^PART\\s+(I{1,3}|IV)\\b`` or ``^ITEM\\s+(\\d{1,2}[A-C]?)\\s*[.:\\-–—]?``
(case-insensitive) at the start of the block, the block is at most 200 characters and it
is not a table or inside a table cell (``Block.in_table``), so "see Item 7" inside a
sentence is never a heading.

Interpretations (the spec does not say): a Part heading opens no section of its own; it
and any text up to the next Item heading join that Item's section, so "PART II" is not
left at the end of Part I's last Item. An Item heading before any Part heading belongs
to Part I (every 10-K and 10-Q starts with Part I).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from app.ingestion.v2.constants import SHORT_BLOCK_MAX_CHARS
from app.ingestion.v2.html_blocks import Block

PART_RE = re.compile(r"^PART\s+(I{1,3}|IV)\b", re.IGNORECASE)
ITEM_RE = re.compile(r"^ITEM\s+(\d{1,2}[A-C]?)\s*[.:\-–—]?", re.IGNORECASE)
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4}


@dataclass(frozen=True)
class Section:
    key: str | None  # part{N}_item{ID}; None before the first heading or when unsectioned
    title: str | None  # the Item heading's text
    start: int  # first block index (a preceding Part heading included)
    end: int  # one past the last block index


@dataclass(frozen=True)
class Heading:
    index: int
    kind: str  # "part" or "item"
    value: str  # part number as a string ("2"), or the item id lower-cased ("1a")
    text: str


def heading_text(block: Block) -> str:
    """The block text with whitespace collapsed (``str.split`` also splits on U+00A0)."""
    return " ".join(block.text.split())


def classify(block: Block, index: int = 0) -> Heading | None:
    """A ``Heading`` when *block* passes the heading rule, else None."""
    if block.kind != "text" or block.in_table:
        return None
    text = heading_text(block)
    if not text or len(text) > SHORT_BLOCK_MAX_CHARS:
        return None
    if m := PART_RE.match(text):
        return Heading(index, "part", str(ROMAN[m.group(1).upper()]), text)
    if m := ITEM_RE.match(text):
        return Heading(index, "item", m.group(1).lower(), text)
    return None


def find_headings(blocks: Sequence[Block]) -> list[Heading]:
    return [h for i, b in enumerate(blocks) if (h := classify(b, i)) is not None]


def build_sections(n_blocks: int, headings: Sequence[Heading]) -> list[Section]:
    """Turn ordered headings into contiguous runs over ``n_blocks`` blocks."""
    part = "1"
    opens: list[tuple[int, str, str]] = []  # (start index, key, title)
    pending_part: int | None = None  # index of a Part heading not yet followed by an Item
    for h in headings:
        if h.kind == "part":
            part, pending_part = h.value, h.index  # a Part with no Item of its own stays where it was
            continue
        start = pending_part if pending_part is not None else h.index
        opens.append((start, f"part{part}_item{h.value}", h.text))
        pending_part = None
    sections: list[Section] = []
    first = opens[0][0] if opens else n_blocks
    if first > 0:
        sections.append(Section(None, None, 0, first))
    for i, (start, key, title) in enumerate(opens):
        end = opens[i + 1][0] if i + 1 < len(opens) else n_blocks
        sections.append(Section(key, title, start, end))
    return sections


def detect_sections(blocks: Sequence[Block]) -> list[Section]:
    return build_sections(len(blocks), find_headings(blocks))


def section_of(sections: Sequence[Section], index: int) -> Section:
    """The section that holds block *index*."""
    for s in sections:
        if s.start <= index < s.end:
            return s
    raise IndexError(index)
