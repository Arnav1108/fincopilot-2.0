"""v2 chunker: section-bound chunks from parsed blocks (ingestion-v2 spec reqs 23-27).

``chunk_v2(parsed, doc_meta, *, count_tokens, config)`` is pure: blocks in, ``ChunkDraft``
list out. Text (req 25): within one section consecutive text blocks are packed up to
``config.text_target``; a heading attaches to the text after it; a block too large for
``config.chunk_max`` on its own is split at sentence boundaries (at words only when one
sentence is larger still), with no overlap; nothing else is cut. A chunk never crosses a
section and never holds a table. A chunk under 20 tokens merges into the previous chunk
of its section when the result still fits. Size accounting (req 26) counts the header:
``header + "\\n" + content`` stays within ``chunk_max``.

Tables (req 24): one table block is one ``chunk_type="table"`` chunk when it fits
``config.table_max``; above that it is split at row boundaries into parts that each
start with the table's header rows (``table_part`` "i/n", warning ``table_split``); a
single row above the cap is split at cell boundaries (warning ``table_row_split``);
``table_split`` carries ``:parts:rows``.

Pages (req 27, Q11): a chunk's ``page_numbers`` is the sorted set of its blocks' 0-based
pages and ``page`` the first one, 1-based; a chunk may span pages. HTML blocks have no
page: ``page_numbers`` is ``[0]`` as in v1 and ``page`` is None. PDF (``pdf_blocks``)
has no table chunks (Q5).

Context header (req 28, ``HEADER_FORMAT_VERSION`` 1): ``ticker | form | fiscal |
section_title`` plus `` | Table: title`` for tables, absent parts omitted, at most 200
characters. It goes into ``ChunkDraft.context_header``; ingestion embeds
``header + "\\n" + content`` (S6-3); ``content`` never holds it.

Interpretations: a "heading" for attachment is a Part/Item heading or a short text
block (at most 120 characters) that does not end in sentence punctuation, i.e. a
sub-heading. The fiscal part needs the fiscal year (``FY2026``, ``Q1 FY2027``); a year
without a period is omitted, not guessed as annual. The header is counted against table
parts too (so ``header + table`` always fits ``table_max`` and the embedding limit). A
header over 200 characters is cut at 200. Header rows are not repeated when they take
more than half a part's budget.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Callable, Literal, Sequence

from app.ingestion.v2.config import ChunkerConfig
from app.ingestion.v2.constants import HEADER_FORMAT_VERSION, HEADER_MAX_CHARS, MIN_CHUNK_TOKENS
from app.ingestion.v2.html_blocks import Block, ParsedDocument
from app.ingestion.v2.sections import Section, classify, detect_sections

JOINER = "\n"  # between blocks of one chunk, as v1 joins blocks
SUBHEADING_MAX_CHARS = 120
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
_SENTENCE_PUNCT = (".", "!", "?", ":", ";")

CountTokens = Callable[[str], int]


@dataclass(frozen=True)
class DocMeta:
    ticker: str | None = None
    form_type: str | None = None
    fiscal_year: int | None = None
    fiscal_period: str | None = None  # FY, Q1-Q4


@dataclass
class ChunkDraft:
    """One chunk before embedding (req 23; ``raw_section_title`` per plan A20)."""

    content: str
    chunk_type: Literal["text", "table"]
    section: str | None = None
    section_title: str | None = None
    raw_section_title: str | None = None
    page_numbers: list[int] = field(default_factory=lambda: [0])
    page: int | None = None  # 1-based first page (PDF); None for HTML
    context_header: str | None = None
    table_title: str | None = None
    table_part: str | None = None  # "i/n" for a split table


def is_heading(block: Block) -> bool:
    if block.kind != "text":
        return False
    text = block.text.strip()
    return classify(block) is not None or (len(text) <= SUBHEADING_MAX_CHARS and not text.endswith(_SENTENCE_PUNCT))


def _greedy(parts: list[str], budget: int, count: CountTokens) -> list[str]:
    out, cur = [], ""
    for p in parts:
        cand = f"{cur} {p}" if cur else p
        if cur and count(cand) > budget:
            out.append(cur)
            cand = p
        cur = cand
    return [*out, cur] if cur else out


def split_block(text: str, budget: int, count: CountTokens) -> list[str]:
    """Pieces of *text* of at most *budget* tokens, cut at sentence ends (words as a last resort).

    Joining the pieces with single spaces gives back the (whitespace-collapsed) text.
    """
    pieces: list[str] = []
    for sentence_run in _greedy(_SENTENCE_BREAK.split(text), budget, count):
        if count(sentence_run) <= budget:
            pieces.append(sentence_run)
        else:  # one sentence larger than the budget
            pieces.extend(_greedy(sentence_run.split(" "), budget, count))
    return pieces


Item = tuple[str, bool, "int | None"]  # (text, is_heading, 0-based page or None)
Packed = tuple[str, tuple[int, ...]]  # (content, sorted 0-based pages of its blocks)


def _pages(items) -> tuple[int, ...]:
    return tuple(sorted({p for *_, p in items if p is not None}))


def pack_text(items: Sequence[Item], *, target: int, maximum: int, count: CountTokens) -> list[Packed]:
    """Pack the text items of one section run into chunk contents with their pages (req 25, 27)."""
    chunks: list[Packed] = []
    cur: list[Item] = []

    def joined(items_) -> str:
        return JOINER.join(t for t, *_ in items_)

    def flush(carry_headings: bool) -> None:
        nonlocal cur
        carry: list[Item] = []
        while carry_headings and cur and cur[-1][1]:
            carry.insert(0, cur.pop())
        if cur:
            chunks.append((joined(cur), _pages(cur)))
        cur = carry

    for item in items:
        if count(joined([*cur, item])) <= target:
            cur.append(item)
            continue
        if any(not h for _, h, _ in cur):
            flush(carry_headings=True)
        if count(joined([*cur, item])) <= maximum:
            cur.append(item)
            continue
        prefix = joined(cur)
        room = maximum - (count(prefix + JOINER) if prefix else 0)
        if prefix and room < MIN_CHUNK_TOKENS:
            flush(carry_headings=False)
            prefix, room = "", maximum
        pieces = split_block(item[0], room, count)
        pages = _pages([*cur, item])
        chunks.append((f"{prefix}{JOINER}{pieces[0]}" if prefix else pieces[0], pages))
        rest = split_block(" ".join(pieces[1:]), maximum, count) if len(pieces) > 1 else []
        chunks.extend((r, _pages([item])) for r in rest)
        cur = []
    flush(carry_headings=False)
    return merge_tiny(chunks, maximum, count)


def merge_tiny(chunks: list[Packed], maximum: int, count: CountTokens) -> list[Packed]:
    out: list[Packed] = []
    for content, pages in chunks:
        if out and count(content) < MIN_CHUNK_TOKENS and count(out[-1][0] + JOINER + content) <= maximum:
            out[-1] = (out[-1][0] + JOINER + content, tuple(sorted({*out[-1][1], *pages})))
        else:
            out.append((content, pages))
    return out

# ── Context header (req 28) ────────────────────────────────────────────────────

def fiscal_label(year: int | None, period: str | None) -> str | None:
    if year is None or period is None:
        return None
    return f"FY{year}" if period == "FY" else f"{period} FY{year}"


def format_header(meta: DocMeta, section_title: str | None, table_title: str | None = None) -> str | None:
    parts = [meta.ticker, meta.form_type, fiscal_label(meta.fiscal_year, meta.fiscal_period), section_title]
    if table_title:
        parts.append(f"Table: {table_title}")
    header = " | ".join(" ".join(p.split()) for p in parts if p and p.strip())
    return header[:HEADER_MAX_CHARS].rstrip() or None


HEADER_EXAMPLES = (  # fixed inputs for the snapshot's header_format_sha256 (req 28)
    (DocMeta("AAPL", "10-K", 2026, "FY"), "Item 1A. Risk Factors", None),
    (DocMeta("MSFT", "10-Q", 2027, "Q1"), "Item 2. Management's Discussion and Analysis", "Revenue by segment"),
    (DocMeta("NVDA", "10-Q", None, None), None, None),
    (DocMeta(None, None, 2026, None), "x" * 300, "t"),
)


def header_format_sha256() -> str:
    """SHA-256 of the headers of ``HEADER_EXAMPLES``; changes whenever the format does."""
    text = "\n".join(str(format_header(*args)) for args in HEADER_EXAMPLES)
    return hashlib.sha256(f"v{HEADER_FORMAT_VERSION}\n{text}".encode()).hexdigest()


# ── Tables (req 24) ────────────────────────────────────────────────────────────

def _row(cells: Sequence[str]) -> str:
    return " | ".join(cells)


def split_table(block: Block, budget: int, count: CountTokens, warnings: list[str]) -> list[str]:
    """The table's serialised text, whole when it fits *budget*, else row-boundary parts."""
    if count(block.text) <= budget or not block.rows:
        return [block.text]
    head = [_row(r) for r in block.rows[:block.header_rows]]
    if head and count("\n".join(head)) > budget // 2:
        head = []
    room = budget - (count("\n".join(head) + "\n") if head else 0)
    body: list[str] = []
    for r in block.rows[block.header_rows:]:
        line = _row(r)
        if count(line) <= room:
            body.append(line)
        else:  # one row above the cap: split at cell boundaries
            warnings.append("table_row_split")
            pieces, cur = [], []
            for cell in r:
                if cur and count(_row([*cur, cell])) > room:
                    pieces.append(_row(cur))
                    cur = []
                cur.append(cell)
            body.extend([*pieces, _row(cur)] if cur else pieces)
    parts, cur = [], []
    for line in body:
        if cur and count("\n".join([*head, *cur, line])) > budget:
            parts.append("\n".join([*head, *cur]))
            cur = []
        cur.append(line)
    if cur:
        parts.append("\n".join([*head, *cur]))
    warnings.append(f"table_split:{len(parts)}:{len(block.rows)}")  # parts and rows, for the INFO event
    return parts


# ── chunk_v2 ───────────────────────────────────────────────────────────────────

def _tokens(header: str | None, count: CountTokens) -> int:
    return count(header) + 1 if header else 0  # the header and its "\n"


def chunk_v2(parsed: ParsedDocument, doc_meta: DocMeta, *, count_tokens: CountTokens,
             config: ChunkerConfig | None = None, sections: Sequence[Section] | None = None) -> list[ChunkDraft]:
    """Chunk drafts in document order. *sections* defaults to ``detect_sections``; its
    warnings and the table warnings go to ``parsed.warnings``."""
    config = config or ChunkerConfig()
    blocks = parsed.blocks
    if sections is None:
        sections = detect_sections(blocks, form=doc_meta.form_type, count_tokens=count_tokens,
                                   warnings=parsed.warnings)
    drafts: list[ChunkDraft] = []
    for s in sections:
        meta = {"section": s.key, "section_title": s.title, "raw_section_title": s.raw_title}
        header = format_header(doc_meta, s.title)
        h = _tokens(header, count_tokens)
        run: list[Item] = []
        for b in [*blocks[s.start:s.end], None]:
            if b is not None and b.kind == "text":
                run.append((b.text, is_heading(b), b.page))
                continue
            for content, pages in pack_text(run, target=config.text_target - h, maximum=config.chunk_max - h,
                                             count=count_tokens):
                drafts.append(ChunkDraft(content=content, chunk_type="text", context_header=header,
                                         page_numbers=list(pages) or [0], page=pages[0] + 1 if pages else None,
                                         **meta))
            run = []
            if b is not None:
                t_header = format_header(doc_meta, s.title, b.title)
                parts = split_table(b, config.table_max - _tokens(t_header, count_tokens), count_tokens,
                                    parsed.warnings)
                drafts.extend(ChunkDraft(content=p, chunk_type="table", context_header=t_header, table_title=b.title,
                                         table_part=f"{i}/{len(parts)}" if len(parts) > 1 else None, **meta)
                              for i, p in enumerate(parts, start=1))
    return drafts
