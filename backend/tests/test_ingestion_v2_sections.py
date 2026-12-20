"""v2 Part/Item section detection (ingestion-v2 spec reqs 19-22; plan S4-1, S4-2). Pure, offline."""
from pathlib import Path

import pytest

from app.ingestion.v2.html_blocks import Block
from app.ingestion.v2.html_blocks import parse_html
from app.ingestion.v2.sections import (
    Section, build_sections, classify, detect_sections, find_headings, section_of,
)


def T(text: str, **kw) -> Block:
    return Block(kind="text", text=text, **kw)


def sections(blocks):
    """The S4-1 heading and key layer alone (no table-of-contents, duplicate or fallback rule)."""
    return build_sections(len(blocks), find_headings(blocks))


def keys(blocks):
    return [(s.key, s.start, s.end) for s in sections(blocks)]


@pytest.mark.parametrize("text, want", [
    ("Item\u00a01A.\u00a0\u00a0Risk Factors", ("item", "1a")),
    ("ITEM 7. MANAGEMENT'S DISCUSSION", ("item", "7")),
    ("Item 10 \u2014 Directors", ("item", "10")),
    ("item 7a: market risk", ("item", "7a")),
    ("PART II", ("part", "2")),
    ("Part IV \u2014 Exhibits", ("part", "4")),
    ("PART\u00a0I. FINANCIAL INFORMATION", ("part", "1")),
    ("Item 1B, 1C", ("item", "1b")), ("Item 2, 3, 4", ("item", "2")), ("Item 1", ("item", "1")),
    ("ITEM 1 BUSINESS", ("item", "1")),
])
def test_heading_rule_matches(text, want):
    h = classify(T(text))
    assert h is not None and (h.kind, h.value) == want and "\u00a0" not in h.text


@pytest.mark.parametrize("block", [
    T("For segment results, see Item 7 of this report."),  # inline cross-reference
    T("Items 1 and 2 are discussed below."),
    T("Partial results are shown in Part II."),
    T("Particulars of Item 5"),
    T("Item 7. " + "x" * 200),  # longer than 200 characters
    T("Item 7A of the registrant's Annual Report on Form 10-K for 2025 ."),  # A18: a sentence fragment
    T("Item 7 of this report"),
    Block(kind="table", text="Item 1. | Business | 3"),  # data-table rows are never headings
])
def test_not_a_heading(block):
    assert classify(block) is None


def test_blocks_before_the_first_heading_have_no_section():
    blocks = [T("Cover page"), T("Example Corp"), T("Item 1. Business"), T("We make things.")]
    assert keys(blocks) == [(None, 0, 2), ("part1_item1", 2, 4)]
    assert section_of(sections(blocks), 1).key is None


def test_10k_keys_parts_and_missing_items():
    blocks = [T("PART I"), T("Item 1. Business"), T("Body 1."), T("Item 1A. Risk Factors"), T("Body 1A."),
              T("Item 2. Properties"), T("Body 2."), T("PART II"), T("Item 5. Market"), T("Body 5."),
              T("Item 7. MD&A"), T("Body 7, see Item 8.")]
    assert keys(blocks) == [("part1_item1", 0, 3), ("part1_item1a", 3, 5), ("part1_item2", 5, 7),
                            ("part2_item5", 7, 10), ("part2_item7", 10, 12)]  # 1B and 1C absent: no section
    s = section_of(sections(blocks), 1)
    assert s.title == "Item 1. Business" and s.key == "part1_item1"


def test_10q_reuses_item_numbers_qualified_by_part():
    blocks = [T("PART I \u2014 FINANCIAL INFORMATION"), T("Item 1. Financial Statements"), T("a"),
              T("Item 2. MD&A"), T("b"), T("PART II \u2014 OTHER INFORMATION"), T("Item 1. Legal Proceedings"),
              T("c"), T("Item 1A. Risk Factors"), T("d"), T("Item 2. Unregistered Sales"), T("e")]
    got = [k for k, _, _ in keys(blocks)]
    assert got == ["part1_item1", "part1_item2", "part2_item1", "part2_item1a", "part2_item2"]


def test_part_heading_joins_the_following_item_and_an_item_before_any_part_is_part_1():
    blocks = [T("Item 1. Business"), T("a"), T("PART II"), T("Other information"), T("Item 5. Market"), T("b")]
    assert keys(blocks) == [("part1_item1", 0, 2), ("part2_item5", 2, 6)]


def test_sections_cover_every_block_once_in_order():
    blocks = [T("x"), T("PART I"), T("PART II"), T("Item 5. A"), T("y"), T("Item 6. B")]
    got = sections(blocks)
    assert [i for s in got for i in range(s.start, s.end)] == list(range(len(blocks)))
    assert got[0] == Section(None, None, 0, 2)  # a Part with no Item of its own stays where it was


def test_no_blocks_and_no_headings():
    assert detect_sections([]) == []
    assert keys([T("a"), T("b")]) == [(None, 0, 2)]


# ── S4-2: table of contents, duplicates, fallback (req 21, 22) ───────────────────

FIXTURES = Path(__file__).parent / "fixtures"
BODY = " ".join(["word"] * 120)  # more than 100 following tokens


def detect(blocks):
    warnings: list[str] = []
    return [(s.key, s.start, s.end) for s in detect_sections(blocks, warnings=warnings)], warnings


def test_10k_fixture_toc_as_a_table_is_skipped():
    blocks = parse_html((FIXTURES / "sec_like_10k.html").read_bytes()).blocks
    warnings: list[str] = []
    got = detect_sections(blocks, warnings=warnings)
    assert [s.key for s in got] == [None, "part1_item1", "part1_item1a", "part1_item2", "part1_item3", "part2_item5",
                                    "part2_item7", "part2_item7a", "part2_item8", "part3_item10", "part4_item15"]
    toc = next(i for i, b in enumerate(blocks) if b.kind == "table" and "Risk Factors" in b.text)
    assert got[0].end > toc and blocks[got[1].start].text == "PART I" and warnings == []
    assert got[2].title.startswith("Item 1A.") and "\u00a0" not in got[2].title


def test_10q_fixture_toc_as_paragraphs_is_skipped():
    blocks = parse_html((FIXTURES / "sec_like_10q.html").read_bytes()).blocks
    got = detect_sections(blocks)
    assert [s.key for s in got] == [None, "part1_item1", "part1_item2", "part1_item3", "part1_item4",
                                    "part2_item1", "part2_item1a", "part2_item2", "part2_item6"]
    assert blocks[got[1].start].text.startswith("PART I \u2014 FINANCIAL")  # the body Part, not the index line
    assert sum(1 for i in range(got[0].start, got[0].end) if classify(blocks[i])) == 10  # the index lines


def test_toc_lines_inside_a_layout_table_count_and_a_body_without_part_headings():
    toc = [T(f"Item {n}. Title {n}", in_table=True) for n in (1, 2, 3, 5, 7)]
    body = [T("Item 1. Business"), T(BODY), T("Item 2. Properties"), T(BODY), T("Item 3. Legal"), T(BODY)]
    got, warnings = detect([T("Cover"), *toc, *body])
    assert got == [(None, 0, 6), ("part1_item1", 6, 8), ("part1_item2", 8, 10), ("part1_item3", 10, 12)]
    assert warnings == []


def test_short_items_after_a_substantive_section_are_not_a_toc():
    blocks = [T("Item 1. Business"), T(BODY), T("Item 1B. None."), T("Item 2. Leased."), T("Item 3. None."),
              T("Item 4. Not applicable."), T("PART II"), T("Item 5. Market"), T(BODY)]
    got, _ = detect(blocks)
    assert [k for k, _, _ in got] == ["part1_item1", "part1_item1b", "part1_item2", "part1_item3",
                                      "part1_item4", "part2_item5"]


def test_duplicate_cross_reference_without_100_tokens_loses_to_the_later_heading():
    blocks = [T("Item 1. Business"), T(BODY), T("Item 7. MD&A"), T("short cross-reference"), T("Item 2. Props"),
              T(BODY), T("Item 7. MD&A"), T(BODY)]
    got, warnings = detect(blocks)
    assert got == [("part1_item1", 0, 4), ("part1_item2", 4, 6), ("part1_item7", 6, 8)]
    assert warnings == ["section_heading_duplicate:part1_item7"]


def test_duplicate_page_header_after_the_heading_is_dropped():
    blocks = [T("Item 1. Business"), T(BODY), T("Item 2. Props"), T(BODY), T("Item 7. MD&A"), T(BODY),
              T("Item 7. MD&A"), T("page header only")]
    got, warnings = detect(blocks)
    assert got == [("part1_item1", 0, 2), ("part1_item2", 2, 4), ("part1_item7", 4, 8)]
    assert warnings == ["section_heading_duplicate:part1_item7"]


@pytest.mark.parametrize("blocks", [
    [T("No headings here."), T(BODY)],
    [T("Item 1. Business"), T(BODY), T("Item 2. Properties"), T(BODY)],  # 2 sections only
])
def test_fewer_than_3_sections_is_one_unsectioned_run(blocks):
    got, warnings = detect(blocks)
    assert got == [(None, 0, len(blocks))] and warnings == ["section_detection_failed"]


def test_count_tokens_is_used_for_following_tokens():
    blocks = [T("Item 1. Business"), T("x"), T("Item 2. Props"), T("y"), T("Item 7. A"), T("z"),
              T("Item 7. A"), T("w")]
    assert [(s.key, s.start) for s in detect_sections(blocks)] == [  # words: neither 7 has 100: the first wins
        ("part1_item1", 0), ("part1_item2", 2), ("part1_item7", 4)]
    got = detect_sections(blocks, count_tokens=lambda s: 500)  # every block "long": still the first 7 (A16)
    assert [(s.key, s.start) for s in got] == [("part1_item1", 0), ("part1_item2", 2), ("part1_item7", 4)]
    got = detect_sections(blocks[:4] + [T("Item 7. A"), T("z"), T("Item 7. A"), T(BODY)])
    assert [(s.key, s.start) for s in got][-1] == ("part1_item7", 6)  # only the later one has 100 tokens


# ── S4-2b (plan A15-A18, 2026-12-19) ────────────────────────────────────────────

def test_a15_headings_in_layout_tables_count():
    blocks = [T("Cover"), T("PART I"), T("ITEM 1. BUSINESS", in_table=True), T(BODY),
              T("ITEM 1A. RISK FACTORS", in_table=True), T(BODY), T("ITEM 2. PROPERTIES", in_table=True), T(BODY)]
    got, warnings = detect(blocks)
    assert [k for k, _, _ in got] == [None, "part1_item1", "part1_item1a", "part1_item2"] and warnings == []


def test_a16_running_page_headers_keep_the_first_heading():
    page = lambda item: [T("PART I"), T(item), T(BODY)]  # noqa: E731
    blocks = [T("Cover"), *page("Item 1"), *page("Item 1"), *page("Item 1"),
              *page("Item 1A"), *page("Item 1A"), *page("Item 2")]
    got, warnings = detect(blocks)
    assert got == [(None, 0, 1), ("part1_item1", 1, 10), ("part1_item1a", 10, 16), ("part1_item2", 16, 19)]
    assert warnings == ["section_heading_duplicate:part1_item1", "section_heading_duplicate:part1_item1a"]


def test_a16_toc_of_layout_tables_whose_last_line_precedes_cover_text_gives_no_heading():
    toc = [T(f"Item {n}. Title {n}", in_table=True) for n in ("1", "1A", "2", "7", "15", "16")]
    body = [T("PART I"), T("Item 1. Business"), T(BODY), T("Item 1A. Risk"), T(BODY), T("Item 16. Summary"), T(BODY)]
    got, _ = detect([T("Cover"), *toc, T(BODY), *body])  # forward-looking statements after the contents
    assert got == [(None, 0, 8), ("part1_item1", 8, 11), ("part1_item1a", 11, 13), ("part1_item16", 13, 15)]


def test_a17_a_part_page_header_with_body_after_it_does_not_attach():
    blocks = [T("Item 1. Business"), T(BODY), T("Part I"), T(BODY), T("Item 1A. Risk"), T(BODY),
              T("PART II"), T("Item 5. Market"), T(BODY)]
    got, _ = detect(blocks)
    assert got == [("part1_item1", 0, 4), ("part1_item1a", 4, 6), ("part2_item5", 6, 9)]


def test_a18_a_sentence_fragment_is_no_heading():
    blocks = [T("Item 3. Market Risk"), T(BODY), T("Item 7A of the registrant's Annual Report."), T(BODY),
              T("Item 4. Controls"), T(BODY), T("Item 5. Other"), T(BODY)]
    got, _ = detect(blocks)
    assert [k for k, _, _ in got] == ["part1_item3", "part1_item4", "part1_item5"]

# ── S4-2c (plan A19, A20) ──────────────────────────────────────────────────────

def test_a19_10k_part_comes_from_the_item_number_and_10q_keeps_detected_parts():
    blocks = [T("Part I"), T("Item 1. Business"), T(BODY), T("Part I"), T("Item 5. Market"), T(BODY),
              T("Part I"), T("Item 10. Directors"), T(BODY), T("Part IV"), T("Item 15. Exhibits"), T(BODY),
              T("Item 17. Extra"), T(BODY)]
    k = [s.key for s in detect_sections(blocks, form="10-K") if s.key]
    assert k == ["part1_item1", "part2_item5", "part3_item10", "part4_item15", "part4_item17"]  # 17: detected part
    q = [s.key for s in detect_sections(blocks, form="10-Q") if s.key]
    assert q == ["part1_item1", "part1_item5", "part1_item10", "part4_item15", "part4_item17"]
    assert [s.key for s in detect_sections(blocks, form="10-K/A") if s.key] == k


def test_a20_official_titles_and_raw_titles():
    blocks = [T("ITEM 1. B USINESS"), T(BODY), T("Item 1A"), T(BODY), T("Item 17. Something Else"), T(BODY)]
    got = [s for s in detect_sections(blocks, form="10-K") if s.key]
    assert [(s.title, s.raw_title) for s in got] == [
        ("Item 1. Business", "ITEM 1. B USINESS"), ("Item 1A. Risk Factors", "Item 1A"),
        ("Item 17. Something Else", "Item 17. Something Else")]  # unknown item: the raw title
    q = [T("PART I"), T("Item 2. MD&A"), T(BODY), T("PART II"), T("Item 1A."), T(BODY), T("Item 6"), T(BODY)]
    assert [s.title for s in detect_sections(q, form="10-Q") if s.key] == [
        "Item 2. Management's Discussion and Analysis of Financial Condition and Results of Operations",
        "Item 1A. Risk Factors", "Item 6. Exhibits"]
    assert [s.title for s in detect_sections(q) if s.key] == ["Item 2. MD&A", "Item 1A.", "Item 6"]  # no form