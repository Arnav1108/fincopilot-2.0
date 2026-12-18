"""v2 Part/Item section detection (ingestion-v2 spec reqs 19-22; plan S4-1, S4-2). Pure, offline."""
import pytest

from app.ingestion.v2.html_blocks import Block
from app.ingestion.v2.sections import Section, classify, detect_sections, section_of


def T(text: str, **kw) -> Block:
    return Block(kind="text", text=text, **kw)


def keys(blocks):
    return [(s.key, s.start, s.end) for s in detect_sections(blocks)]


@pytest.mark.parametrize("text, want", [
    ("Item\u00a01A.\u00a0\u00a0Risk Factors", ("item", "1a")),
    ("ITEM 7. MANAGEMENT'S DISCUSSION", ("item", "7")),
    ("Item 10 \u2014 Directors", ("item", "10")),
    ("item 7a: market risk", ("item", "7a")),
    ("PART II", ("part", "2")),
    ("Part IV \u2014 Exhibits", ("part", "4")),
    ("PART\u00a0I. FINANCIAL INFORMATION", ("part", "1")),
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
    T("Item 1A. Risk Factors", in_table=True),  # inside a (layout) table cell
    Block(kind="table", text="Item 1. | Business | 3"),
])
def test_not_a_heading(block):
    assert classify(block) is None


def test_blocks_before_the_first_heading_have_no_section():
    blocks = [T("Cover page"), T("Example Corp"), T("Item 1. Business"), T("We make things.")]
    assert keys(blocks) == [(None, 0, 2), ("part1_item1", 2, 4)]
    assert section_of(detect_sections(blocks), 1).key is None


def test_10k_keys_parts_and_missing_items():
    blocks = [T("PART I"), T("Item 1. Business"), T("Body 1."), T("Item 1A. Risk Factors"), T("Body 1A."),
              T("Item 2. Properties"), T("Body 2."), T("PART II"), T("Item 5. Market"), T("Body 5."),
              T("Item 7. MD&A"), T("Body 7, see Item 8.")]
    assert keys(blocks) == [("part1_item1", 0, 3), ("part1_item1a", 3, 5), ("part1_item2", 5, 7),
                            ("part2_item5", 7, 10), ("part2_item7", 10, 12)]  # 1B and 1C absent: no section
    s = section_of(detect_sections(blocks), 1)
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
    sections = detect_sections(blocks)
    assert [i for s in sections for i in range(s.start, s.end)] == list(range(len(blocks)))
    assert sections[0] == Section(None, None, 0, 2)  # a Part with no Item of its own stays where it was


def test_no_blocks_and_no_headings():
    assert detect_sections([]) == []
    assert keys([T("a"), T("b")]) == [(None, 0, 2)]
