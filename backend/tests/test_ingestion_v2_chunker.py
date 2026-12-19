"""v2 chunker (ingestion-v2 spec reqs 23-29; plan S5-1, S5-2, S5-3). Pure, offline."""
from pathlib import Path

import re

from app.ingestion.v2.chunker import (
    DocMeta, chunk_v2, format_header, header_format_sha256, split_block, split_table,
)
from app.ingestion.v2.config import ChunkerConfig
from app.ingestion.v2.html_blocks import Block, ParsedDocument, parse_html
from app.ingestion.v2.pdf_blocks import pdf_blocks
from app.ingestion.v2.sections import Section
from evals.metrics import normalise

FIXTURES = Path(__file__).parent / "fixtures"
CFG = ChunkerConfig(text_target=60, chunk_max=100, table_max=300, embed_input_max=400)
META = DocMeta(ticker="EXMP", form_type="10-K", fiscal_year=2026, fiscal_period="FY")


def words(text: str) -> int:
    return len(text.split())


def T(text: str) -> Block:
    return Block(kind="text", text=text)


def para(n: int, tag: str) -> str:
    return " ".join(f"{tag}{i}." if i % 10 == 9 else f"{tag}{i}" for i in range(n))  # n words, 10 per sentence


def run(blocks, sections=None, **kw):
    return chunk_v2(ParsedDocument(blocks=list(blocks)), META, count_tokens=words, config=CFG,
                    sections=sections, **kw)


def test_fixture_chunks_never_cross_sections_and_lose_nothing():
    parsed = parse_html((FIXTURES / "sec_like_10k.html").read_bytes())
    drafts = chunk_v2(parsed, META, count_tokens=words, config=ChunkerConfig())
    keys = [d.section for d in drafts]
    assert keys == sorted(keys, key=lambda k: [d.section for d in drafts].index(k))  # each section one run
    assert normalise(" ".join(d.content for d in drafts)) == normalise(" ".join(b.text for b in parsed.blocks))
    assert all(d.page_numbers == [0] and d.page is None for d in drafts)
    item1a = [d for d in drafts if d.section == "part1_item1a"]
    assert item1a and all(d.section_title == "Item 1A. Risk Factors" for d in item1a)
    assert item1a[0].raw_section_title.startswith("Item 1A.")


def test_blocks_pack_to_the_target_and_are_never_cut():
    blocks = [T(para(25, f"p{i}x")) for i in range(6)]  # 25 words each
    drafts = run(blocks, [Section("part1_item1", "Item 1. Business", 0, 6)])
    assert [words(d.content) for d in drafts] == [50, 50, 50]
    for b in blocks:  # each paragraph intact in exactly one chunk
        assert sum(b.text in d.content for d in drafts) == 1


def test_a_chunk_never_crosses_a_section():
    blocks = [T(para(10, "a")), T(para(10, "b")), T(para(10, "c"))]
    drafts = run(blocks, [Section("part1_item1", "t1", 0, 1), Section("part1_item2", "t2", 1, 3)])
    assert [(d.section, words(d.content)) for d in drafts] == [("part1_item1", 10), ("part1_item2", 20)]


def test_oversize_block_splits_at_sentences_without_overlap():
    text = para(350, "s")  # sentences of 10 words, 350 words
    drafts = run([T(text)], [Section("k", "t", 0, 1)])
    assert len(drafts) == 4 and all(words(d.content) <= 100 for d in drafts)
    assert all(d.content.endswith(".") for d in drafts[:-1])
    assert " ".join(d.content for d in drafts) == text


def test_a_sentence_above_the_max_splits_at_words():
    text = " ".join(f"w{i}" for i in range(250))
    pieces = split_block(text, 100, words)
    assert [words(p) for p in pieces] == [100, 100, 50] and " ".join(pieces) == text


def test_heading_attaches_to_the_following_text():
    blocks = [T(para(55, "a")), T("Competition"), T(para(30, "b"))]
    drafts = run(blocks, [Section("k", "t", 0, 3)])
    assert [d.content.split("\n")[0] for d in drafts] == [blocks[0].text, "Competition"]


def test_tiny_chunks_merge_into_the_previous_chunk_of_the_section():
    blocks = [T(para(55, "a")), T(para(30, "b")), T("Short closing note.")]
    drafts = run(blocks, [Section("k", "t", 0, 3)])
    assert len(drafts) == 2 and drafts[1].content.endswith("Short closing note.")
    first_tiny = run([T("Tiny note."), T(para(55, "a"))], [Section("k", "t", 0, 2)])
    assert [words(d.content) for d in first_tiny] == [2, 55]  # a first tiny chunk has no previous to join


def test_size_counts_the_header():
    title = " ".join(["Title"] * 25)  # header: EXMP | 10-K | FY2026 | 25 words = 31 words, + "\n"
    blocks = [T(para(20, f"p{i}x")) for i in range(5)]
    drafts = run(blocks, [Section("k", title, 0, 5)])
    assert len(drafts) == 5 and all(words(d.context_header) + 1 + words(d.content) <= 60 for d in drafts)
    big = run([T(para(300, "s"))], [Section("k", title, 0, 1)])
    assert all(words(d.context_header) + 1 + words(d.content) <= 100 for d in big)


def test_a_table_is_its_own_chunk_and_never_merged_with_text():
    table = Block(kind="table", text="Revenue | 1 | 2\nCost | 3 | 4", title="Results")
    drafts = run([T(para(10, "a")), table, T(para(10, "b"))], [Section("k", "t", 0, 3)])
    assert [(d.chunk_type, d.table_title) for d in drafts] == [("text", None), ("table", "Results"), ("text", None)]
    assert drafts[1].content == table.text


# ── S5-2: tables and the header ────────────────────────────────────────────────

def table(n_rows: int, header: bool = True, width: int = 4) -> Block:
    rows = ([("Line item", "2026", "2025", "2024")] if header else []) + [
        tuple(f"r{i}c{j}" for j in range(width)) for i in range(n_rows)]
    return Block(kind="table", text="\n".join(" | ".join(r) for r in rows), rows=tuple(rows),
                 header_rows=1 if header else 0, title="Results")


def test_an_under_cap_table_is_one_chunk_with_a_table_header():
    drafts = run([table(5)], [Section("part2_item8", "Item 8. Financial Statements", 0, 1)])
    assert len(drafts) == 1 and drafts[0].table_part is None and drafts[0].content == table(5).text
    assert drafts[0].context_header == "EXMP | 10-K | FY2026 | Item 8. Financial Statements | Table: Results"


def test_an_oversize_table_splits_at_rows_repeating_the_header_rows():
    big = table(60)  # 7 words a row, 61 rows
    parsed = ParsedDocument(blocks=[big])
    drafts = chunk_v2(parsed, META, count_tokens=words, config=CFG, sections=[Section("k", "t", 0, 1)])
    assert len(drafts) > 1 and f"table_split:{len(drafts)}:61" in parsed.warnings
    assert [d.table_part for d in drafts] == [f"{i}/{len(drafts)}" for i in range(1, len(drafts) + 1)]
    assert all(words(d.context_header) + 1 + words(d.content) <= 300 for d in drafts)
    assert all(d.content.split("\n")[0] == "Line item | 2026 | 2025 | 2024" for d in drafts)
    body = [line for d in drafts for line in d.content.split("\n")[1:]]
    assert body == big.text.split("\n")[1:]  # every row once, in order, never cut


def test_a_row_above_the_cap_splits_at_cells():
    wide = table(1, header=False, width=400)
    warnings: list[str] = []
    parts = split_table(wide, 100, words, warnings)
    assert len(parts) > 1 and all(words(p) <= 100 for p in parts) and "table_row_split" in warnings
    assert " | ".join(parts) == wide.text


def test_format_header_cases():
    assert format_header(META, "Item 1A. Risk Factors") == "EXMP | 10-K | FY2026 | Item 1A. Risk Factors"
    q = DocMeta("MSFT", "10-Q", 2027, "Q1")
    assert format_header(q, "Item 2. MD&A", "Revenue") == "MSFT | 10-Q | Q1 FY2027 | Item 2. MD&A | Table: Revenue"
    assert format_header(DocMeta("NVDA", "10-Q", 2027, None), None) == "NVDA | 10-Q"  # fiscal unknown: omitted
    assert format_header(DocMeta(), None) is None
    assert len(format_header(META, "x" * 400)) == 200
    assert re.fullmatch(r"[0-9a-f]{64}", header_format_sha256())
    assert header_format_sha256() == "a2cbbc7ea818c3187c20ee393bafabbefb1f921abdf81189f61e077b0027ef17"  # pinned: a format change must bump the version

# ── S5-3: PDF pages ────────────────────────────────────────────────────────────

def test_pdf_blocks_are_paragraphs_tagged_with_their_page_and_blank_pages_are_skipped():
    parsed = pdf_blocks([(0, "First  para\nwraps.\n\nSecond para."), (1, "  \n "), (2, None), (3, "Third para.")])
    assert [(b.text, b.page, b.kind) for b in parsed.blocks] == [
        ("First para wraps.", 0, "text"), ("Second para.", 0, "text"), ("Third para.", 3, "text")]


def test_pdf_chunks_list_every_page_they_span_and_keep_page_numbers():
    pages = [(0, para(20, "a")), (1, para(20, "b")), (2, ""), (3, para(30, "c")), (4, para(300, "d"))]
    parsed = pdf_blocks(pages)
    drafts = chunk_v2(parsed, DocMeta(ticker="EXMP"), count_tokens=words, config=CFG,
                      sections=[Section(None, None, 0, len(parsed.blocks))])
    assert (drafts[0].page_numbers, drafts[0].page) == ([0, 1], 1)  # one chunk across pages 0 and 1
    assert (drafts[1].page_numbers, drafts[1].page) == ([3], 4)  # page 2 was blank; numbering holds
    assert all(d.page_numbers == [4] and d.page == 5 for d in drafts[2:]) and len(drafts) > 3  # split block
    assert {d.chunk_type for d in drafts} == {"text"}  # PDF has no table chunks (Q5)