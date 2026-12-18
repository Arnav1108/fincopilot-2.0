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

Req 21-22: the table of contents (``toc_end``) produces no sections and only headings
after it count; of an Item key found twice, the later occurrence with at least 100
following tokens wins (else the first), WARNING ``section_heading_duplicate``; fewer than
3 Item sections give one unsectioned run, WARNING ``section_detection_failed``. Where the
cluster ends is an interpretation: before the first line that repeats a Part or Item it
already listed (the body restarting), so a short first body Item is not swallowed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import takewhile
from typing import Callable, Sequence

from app.ingestion.v2.constants import SHORT_BLOCK_MAX_CHARS
from app.ingestion.v2.html_blocks import Block

PART_RE = re.compile(r"^PART\s+(I{1,3}|IV)\b", re.IGNORECASE)
ITEM_RE = re.compile(r"^ITEM\s+(\d{1,2}[A-C]?)\s*[.:\-–—]?", re.IGNORECASE)
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4}
TOC_MIN_LINES = 5  # req 21: at least 5 Item/Part lines ...
TOC_WINDOW = 60  # ... within 60 consecutive blocks
MIN_FOLLOWING_TOKENS = 100  # req 21: a substantive heading / the winning duplicate
MIN_SECTIONS = 3  # req 22: fewer Item sections -> one unsectioned run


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


def match_line(text: str) -> tuple[str, str] | None:
    """``("part", "2")`` or ``("item", "1a")`` when *text* is a short Part/Item line, else None."""
    text = " ".join(text.split())
    if not text or len(text) > SHORT_BLOCK_MAX_CHARS:
        return None
    if m := PART_RE.match(text):
        return "part", str(ROMAN[m.group(1).upper()])
    if m := ITEM_RE.match(text):
        return "item", m.group(1).lower()
    return None


def classify(block: Block, index: int = 0) -> Heading | None:
    """A ``Heading`` when *block* passes the heading rule, else None."""
    if block.kind != "text" or block.in_table or (m := match_line(block.text)) is None:
        return None
    return Heading(index, m[0], m[1], heading_text(block))


def find_headings(blocks: Sequence[Block]) -> list[Heading]:
    return [h for i, b in enumerate(blocks) if (h := classify(b, i)) is not None]


def keyed(headings: Sequence[Heading]) -> list[tuple[Heading, str | None]]:
    """Each heading with its section key (None for a Part heading); Part I until a Part heading."""
    part, out = "1", []
    for h in headings:
        if h.kind == "part":
            part = h.value
        out.append((h, None if h.kind == "part" else f"part{part}_item{h.value}"))
    return out


def build_sections(n_blocks: int, headings: Sequence[Heading]) -> list[Section]:
    """Turn ordered headings into contiguous runs over ``n_blocks`` blocks."""
    opens: list[tuple[int, str, str]] = []  # (start index, key, title)
    pending_part: int | None = None  # index of a Part heading not yet followed by an Item
    for h, key in keyed(headings):
        if key is None:
            pending_part = h.index  # a Part with no Item of its own stays where it was
            continue
        opens.append((h.index if pending_part is None else pending_part, key, h.text))
        pending_part = None
    sections: list[Section] = []
    first = opens[0][0] if opens else n_blocks
    if first > 0:
        sections.append(Section(None, None, 0, first))
    for i, (start, key, title) in enumerate(opens):
        end = opens[i + 1][0] if i + 1 < len(opens) else n_blocks
        sections.append(Section(key, title, start, end))
    return sections


# ── Table of contents, duplicates, fallback (reqs 21, 22) ───────────────────────

def toc_entries(block: Block) -> list[tuple[str, str]]:
    """The Part/Item lines *block* contributes to a table of contents (each table row counts)."""
    if block.kind == "table":
        return [e for r in block.rows if (e := match_line(" ".join(r)))]
    return [e] if (e := match_line(block.text)) else []


def toc_end(blocks: Sequence[Block], prefix: list[int]) -> int:
    """Index of the last table-of-contents block, or -1 when there is none.

    The cluster starts at the first Part/Item line, before the first substantive
    heading (one followed by at least 100 tokens), that has at least 5 such lines within
    60 consecutive blocks. It ends before the first later line that repeats a Part or
    Item the cluster already listed (the body restarting the sequence), that is followed
    by at least 100 tokens, or that comes more than 60 blocks after the previous line.
    """
    lines = [(i, e) for i, b in enumerate(blocks) if (e := toc_entries(b))]

    def following(k: int) -> int:  # tokens after line k, before the next Part/Item line
        nxt = lines[k + 1][0] if k + 1 < len(lines) else len(blocks)
        return prefix[nxt] - prefix[lines[k][0] + 1]

    first_sub = next((i for k, (i, _) in enumerate(lines)
                      if classify(blocks[i]) and following(k) >= MIN_FOLLOWING_TOKENS), len(blocks))
    start = next((k for k, (i, _) in enumerate(lines) if i < first_sub and sum(
        len(e) for _, e in takewhile(lambda x: x[0] < i + TOC_WINDOW, lines[k:])) >= TOC_MIN_LINES), None)
    if start is None:
        return -1
    seen: set[tuple[str, str]] = set()
    end, part = start, "1"
    for k in range(start, len(lines)):
        i, entries = lines[k]
        if k > start and (i - lines[k - 1][0] > TOC_WINDOW or following(k) >= MIN_FOLLOWING_TOKENS):
            break
        keys = []
        for kind, value in entries:
            part = value if kind == "part" else part
            keys.append(("part", value) if kind == "part" else (f"part{part}", value))
        if k > start and seen.intersection(keys):
            break
        seen.update(keys)
        end = k
    return lines[end][0]


def drop_duplicates(headings: list[Heading], prefix: list[int], n_blocks: int,
                    warnings: list[str]) -> list[Heading]:
    """Req 21: of an Item key found twice, the later one with >= 100 following tokens wins (else the first)."""
    pairs = keyed(headings)
    following = {id(h): prefix[pairs[k + 1][0].index if k + 1 < len(pairs) else n_blocks] - prefix[h.index + 1]
                 for k, (h, _) in enumerate(pairs)}
    by_key: dict[str, list[Heading]] = {}
    for h, key in pairs:
        if key is not None:
            by_key.setdefault(key, []).append(h)
    drop: set[int] = set()
    for key, occurrences in by_key.items():
        if len(occurrences) > 1:
            winner = next((h for h in reversed(occurrences) if following[id(h)] >= MIN_FOLLOWING_TOKENS),
                          occurrences[0])
            drop.update(id(h) for h in occurrences if h is not winner)
            warnings.append(f"section_heading_duplicate:{key}")
    return [h for h in headings if id(h) not in drop]


def _words(text: str) -> int:
    return len(text.split())


def detect_sections(blocks: Sequence[Block], *, count_tokens: Callable[[str], int] | None = None,
                    warnings: list[str] | None = None) -> list[Section]:
    """Sections of *blocks* (reqs 19-22). Warning event names are appended to *warnings*.

    *count_tokens* measures "following tokens" (ingestion passes ``cl100k_base``); the
    default counts whitespace-separated words.
    """
    warnings = warnings if warnings is not None else []
    count = count_tokens or _words
    prefix = [0]
    for b in blocks:
        prefix.append(prefix[-1] + count(b.text))
    last_toc = toc_end(blocks, prefix)
    headings = [h for h in find_headings(blocks) if h.index > last_toc]
    sections = build_sections(len(blocks), drop_duplicates(headings, prefix, len(blocks), warnings))
    if blocks and sum(s.key is not None for s in sections) < MIN_SECTIONS:
        warnings.append("section_detection_failed")
        return [Section(None, None, 0, len(blocks))]
    return sections


def section_of(sections: Sequence[Section], index: int) -> Section:
    """The section that holds block *index*."""
    for s in sections:
        if s.start <= index < s.end:
            return s
    raise IndexError(index)
