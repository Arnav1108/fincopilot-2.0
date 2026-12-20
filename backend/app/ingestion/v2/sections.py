"""Part/Item section detection over v2 blocks (ingestion-v2 spec reqs 19-22).

``detect_sections(blocks)`` returns contiguous, ordered ``Section`` runs that cover every
block exactly once, so each block gets a ``section`` key and ``section_title``. Keys are
``part{N}_item{ID}`` (``part1_item1a``, ``part2_item2``); the part is in the key because
10-Q Parts I and II both have Items 1 and 2. Blocks before the first heading form a run
with ``key=None``. Pure: no settings, no I/O.

Heading rule (req 20): after whitespace and non-breaking-space normalisation the text
matches ``^PART\\s+(I{1,3}|IV)\\b`` or ``^ITEM\\s+(\\d{1,2}[A-C]?)\\s*[.:\\-–—]?``
(case-insensitive) at the start of the block, the block is at most 200 characters and it
is a text block, so "see Item 7" inside a sentence is never a heading. Amended
2026-12-19 (plan A15, A18): a layout-table text block (``in_table``) may be a heading
(XOM puts every Item heading in a one-row table); only data-table rows never are; and an
Item id followed by a lower-case word ("Item 7A of the registrant's ...") is no heading.

A Part heading opens no section of its own. It joins the next Item's section only when
at most 20 tokens lie between them (plan A17), so "PART II" is not left at the end of
Part I's last Item while a running "Part I" page header does not pull body text into
the next Item. An Item heading before any Part heading belongs to Part I.

Req 21-22: the table of contents (``toc_end``) produces no sections and only headings
after it count; of an Item key found more than once, the first occurrence with at least
100 following tokens wins, else the first (plan A16: running page headers repeat a key
on every page), WARNING ``section_heading_duplicate``; fewer than 3 Item sections give
one unsectioned run, WARNING ``section_detection_failed``. The cluster ends before the
first line that repeats a Part or Item it already listed (the body restarting), so a
short first body Item is not swallowed.

With ``form`` (plan A19, A20): a 10-K item's part comes from its number, overriding
detected Part lines; 10-Q keeps detected parts. A standard 10-K/10-Q item's
``Section.title`` is the official SEC title (``sec_items``) and ``raw_title`` keeps the
extracted heading; other items keep the raw heading as their title.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Sequence

from app.ingestion.v2.constants import SHORT_BLOCK_MAX_CHARS
from app.ingestion.v2.html_blocks import Block
from app.ingestion.v2.sec_items import canonical_title, form_family, ten_k_part

PART_RE = re.compile(r"^PART\s+(I{1,3}|IV)\b", re.IGNORECASE)
# The id must not run on into a lower-case word (A18); (?-i:...) keeps that check case-sensitive.
ITEM_RE = re.compile(r"^ITEM\s+(\d{1,2}[A-C]?)\b(?!\s+(?-i:[a-z]))\s*[.:\-–—]?", re.IGNORECASE)
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4}
TOC_MIN_LINES = 5  # req 21: at least 5 Item/Part lines ...
TOC_WINDOW = 60  # ... within 60 consecutive blocks
MIN_FOLLOWING_TOKENS = 100  # req 21: a substantive heading / the winning duplicate
MIN_SECTIONS = 3  # req 22: fewer Item sections -> one unsectioned run
PART_ATTACH_MAX_TOKENS = 20  # A17: a Part line joins the next Item only across at most this many tokens


@dataclass(frozen=True)
class Section:
    key: str | None  # part{N}_item{ID}; None before the first heading or when unsectioned
    title: str | None  # the official item title when standard (A20), else the heading's text
    start: int  # first block index (a preceding Part heading included)
    end: int  # one past the last block index
    raw_title: str | None = None  # the extracted heading text (metadata raw_section_title)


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
    if block.kind != "text" or (m := match_line(block.text)) is None:
        return None
    return Heading(index, m[0], m[1], heading_text(block))


def find_headings(blocks: Sequence[Block]) -> list[Heading]:
    return [h for i, b in enumerate(blocks) if (h := classify(b, i)) is not None]


def keyed(headings: Sequence[Heading], form: str | None = None) -> list[tuple[Heading, str | None]]:
    """Each heading with its section key (None for a Part heading); Part I until a Part heading.

    For a 10-K the part of a standard item comes from its number (A19).
    """
    part, out, ten_k = "1", [], form_family(form) == "10-K"
    for h in headings:
        if h.kind == "part":
            part = h.value
            out.append((h, None))
        else:
            out.append((h, f"part{(ten_k and ten_k_part(h.value)) or part}_item{h.value}"))
    return out


def build_sections(n_blocks: int, headings: Sequence[Heading], prefix: list[int] | None = None,
                   form: str | None = None) -> list[Section]:
    """Turn ordered headings into contiguous runs over ``n_blocks`` blocks.

    *prefix* holds token prefix sums (``prefix[i]`` = tokens before block i); without it
    every Part line counts as directly followed by its Item.
    """
    opens: list[tuple[int, str, Heading]] = []  # (start index, key, heading)
    pending_part: int | None = None  # index of a Part heading not yet followed by an Item
    for h, key in keyed(headings, form):
        if key is None:
            pending_part = h.index  # a Part with no Item of its own stays where it was
            continue
        gap = 0 if prefix is None or pending_part is None else prefix[h.index] - prefix[pending_part + 1]
        attach = pending_part is not None and gap <= PART_ATTACH_MAX_TOKENS
        opens.append((pending_part if attach else h.index, key, h))
        pending_part = None
    sections: list[Section] = []
    first = opens[0][0] if opens else n_blocks
    if first > 0:
        sections.append(Section(None, None, 0, first))
    family = form_family(form)
    for i, (start, key, h) in enumerate(opens):
        end = opens[i + 1][0] if i + 1 < len(opens) else n_blocks
        sections.append(Section(key, canonical_title(family, key, h.value) or h.text, start, end, h.text))
    return sections


# ── Table of contents, duplicates, fallback (reqs 21, 22) ───────────────────────

def toc_entries(block: Block) -> list[tuple[str, str]]:
    """The Part/Item lines *block* contributes to a table of contents (each table row counts)."""
    if block.kind == "table":
        return [e for r in block.rows if (e := match_line(" ".join(r)))]
    return [e] if (e := match_line(block.text)) else []


def toc_end(blocks: Sequence[Block], prefix: list[int]) -> int:
    """Index of the last table-of-contents block, or -1 when there is none.

    A cluster is a walk over Part/Item lines that stops before a line repeating a Part
    or Item the walk already listed (the body restarting the sequence; running page
    headers repeat at once) or coming more than 60 blocks after the previous line, and
    stops with (A16: inclusively) a line followed by at least 100 tokens, so a last
    contents line before cover text is no heading. The table of contents is the first
    cluster that starts before the first substantive heading (one followed by at least
    100 tokens) and lists at least 5 distinct lines within 60 consecutive blocks.
    """
    lines = [(i, e) for i, b in enumerate(blocks) if (e := toc_entries(b))]

    def following(k: int) -> int:  # tokens after line k, before the next Part/Item line
        nxt = lines[k + 1][0] if k + 1 < len(lines) else len(blocks)
        return prefix[nxt] - prefix[lines[k][0] + 1]

    def walk(start: int) -> tuple[int, int]:  # (last line of the cluster, distinct lines within the window)
        seen: set[tuple[str, str]] = set()
        end, part, near = start, "1", 0
        for k in range(start, len(lines)):
            i, entries = lines[k]
            if k > start and i - lines[k - 1][0] > TOC_WINDOW:
                break
            keys = []
            for kind, value in entries:
                part = value if kind == "part" else part
                keys.append(("part", value) if kind == "part" else (f"part{part}", value))
            if k > start and seen.intersection(keys):
                break
            seen.update(keys)
            end = k
            near = len(seen) if i < lines[start][0] + TOC_WINDOW else near
            if k > start and following(k) >= MIN_FOLLOWING_TOKENS:
                break
        return end, near

    first_sub = next((i for k, (i, _) in enumerate(lines)
                      if classify(blocks[i]) and following(k) >= MIN_FOLLOWING_TOKENS), len(blocks))
    for k, (i, _) in enumerate(lines):
        if i >= first_sub:
            break
        end, near = walk(k)
        if near >= TOC_MIN_LINES:
            return lines[end][0]
    return -1

def drop_duplicates(headings: list[Heading], prefix: list[int], n_blocks: int,
                    warnings: list[str], form: str | None = None) -> list[Heading]:
    """Req 21 (A16): of an Item key found twice, the first one with >= 100 following tokens wins, else the first."""
    pairs = keyed(headings, form)
    following = {id(h): prefix[pairs[k + 1][0].index if k + 1 < len(pairs) else n_blocks] - prefix[h.index + 1]
                 for k, (h, _) in enumerate(pairs)}
    by_key: dict[str, list[Heading]] = {}
    for h, key in pairs:
        if key is not None:
            by_key.setdefault(key, []).append(h)
    drop: set[int] = set()
    for key, occurrences in by_key.items():
        if len(occurrences) > 1:
            winner = next((h for h in occurrences if following[id(h)] >= MIN_FOLLOWING_TOKENS), occurrences[0])
            drop.update(id(h) for h in occurrences if h is not winner)
            warnings.append(f"section_heading_duplicate:{key}")
    return [h for h in headings if id(h) not in drop]


def _words(text: str) -> int:
    return len(text.split())


def detect_sections(blocks: Sequence[Block], *, form: str | None = None,
                    count_tokens: Callable[[str], int] | None = None,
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
    kept = drop_duplicates(headings, prefix, len(blocks), warnings, form)
    sections = build_sections(len(blocks), kept, prefix, form)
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
