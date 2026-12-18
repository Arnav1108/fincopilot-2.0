"""v2 chunker: section-bound chunks from parsed blocks (ingestion-v2 spec reqs 23-27).

``chunk_v2(parsed, doc_meta, *, count_tokens, config)`` is pure: blocks in, ``ChunkDraft``
list out. Text (req 25): within one section consecutive text blocks are packed up to
``config.text_target``; a heading attaches to the text after it; a block too large for
``config.chunk_max`` on its own is split at sentence boundaries (at words only when one
sentence is larger still), with no overlap; nothing else is cut. A chunk never crosses a
section and never holds a table. A chunk under 20 tokens merges into the previous chunk
of its section when the result still fits. Size accounting (req 26) counts the header:
``header + "\\n" + content`` stays within ``chunk_max``.

Interpretation: a "heading" for attachment is a Part/Item heading or a short text block
(at most 120 characters) that does not end in sentence punctuation, i.e. a sub-heading.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Literal, Sequence

from app.ingestion.v2.config import ChunkerConfig
from app.ingestion.v2.constants import MIN_CHUNK_TOKENS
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


def pack_text(items: Sequence[tuple[str, bool]], *, target: int, maximum: int, count: CountTokens) -> list[str]:
    """Pack ``(text, is_heading)`` items of one section run into chunk contents (req 25)."""
    chunks: list[str] = []
    cur: list[tuple[str, bool]] = []

    def joined(items_) -> str:
        return JOINER.join(t for t, _ in items_)

    def flush(carry_headings: bool) -> None:
        nonlocal cur
        carry: list[tuple[str, bool]] = []
        while carry_headings and cur and cur[-1][1]:
            carry.insert(0, cur.pop())
        if cur:
            chunks.append(joined(cur))
        cur = carry

    for text, heading in items:
        if count(joined([*cur, (text, heading)])) <= target:
            cur.append((text, heading))
            continue
        if any(not h for _, h in cur):
            flush(carry_headings=True)
        if count(joined([*cur, (text, heading)])) <= maximum:
            cur.append((text, heading))
            continue
        prefix = joined(cur)
        room = maximum - (count(prefix + JOINER) if prefix else 0)
        if prefix and room < MIN_CHUNK_TOKENS:
            flush(carry_headings=False)
            prefix, room = "", maximum
        pieces = split_block(text, room, count)
        chunks.append(f"{prefix}{JOINER}{pieces[0]}" if prefix else pieces[0])
        rest = split_block(" ".join(pieces[1:]), maximum, count) if len(pieces) > 1 else []
        chunks.extend(rest)
        cur = []
    flush(carry_headings=False)
    return merge_tiny(chunks, maximum, count)


def merge_tiny(chunks: list[str], maximum: int, count: CountTokens) -> list[str]:
    out: list[str] = []
    for c in chunks:
        if out and count(c) < MIN_CHUNK_TOKENS and count(out[-1] + JOINER + c) <= maximum:
            out[-1] = out[-1] + JOINER + c
        else:
            out.append(c)
    return out


def _budget(limit: int, header_tokens: int) -> int:
    return limit - (header_tokens + 1 if header_tokens else 0)


def chunk_v2(parsed: ParsedDocument, doc_meta: DocMeta, *, count_tokens: CountTokens,
             config: ChunkerConfig | None = None, sections: Sequence[Section] | None = None,
             header_tokens: int = 0) -> list[ChunkDraft]:
    """Chunk drafts in document order. *sections* defaults to ``detect_sections`` (its
    warnings go to ``parsed.warnings``); *header_tokens* is the header length counted
    against every text chunk (S5-2 computes it from the header)."""
    config = config or ChunkerConfig()
    blocks = parsed.blocks
    if sections is None:
        sections = detect_sections(blocks, form=doc_meta.form_type, count_tokens=count_tokens,
                                   warnings=parsed.warnings)
    target, maximum = _budget(config.text_target, header_tokens), _budget(config.chunk_max, header_tokens)
    drafts: list[ChunkDraft] = []
    for s in sections:
        meta = {"section": s.key, "section_title": s.title, "raw_section_title": s.raw_title}
        run: list[tuple[str, bool]] = []
        for b in [*blocks[s.start:s.end], None]:
            if b is not None and b.kind == "text":
                run.append((b.text, is_heading(b)))
                continue
            drafts.extend(ChunkDraft(content=c, chunk_type="text", **meta)
                          for c in pack_text(run, target=target, maximum=maximum, count=count_tokens))
            run = []
            if b is not None:  # a table block: one chunk (oversize split and header: S5-2)
                drafts.append(ChunkDraft(content=b.text, chunk_type="table", table_title=b.title, **meta))
    return drafts
