"""v2 chunker (ingestion-v2 spec reqs 23-29; plan S5-1, S5-2, S5-3). Pure, offline."""
from pathlib import Path

from app.ingestion.v2.chunker import DocMeta, chunk_v2, split_block
from app.ingestion.v2.config import ChunkerConfig
from app.ingestion.v2.html_blocks import Block, ParsedDocument, parse_html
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
    assert [words(d.content) for d in first_tiny] == [57]  # packed together: under the target


def test_size_counts_the_header():
    blocks = [T(para(20, f"p{i}x")) for i in range(5)]
    drafts = run(blocks, [Section("k", "t", 0, 5)], header_tokens=30)
    assert len(drafts) == 5 and all(words(d.content) + 30 + 1 <= 60 for d in drafts)  # target 60 - header - "\n"
    big = run([T(para(300, "s"))], [Section("k", "t", 0, 1)], header_tokens=30)
    assert all(words(d.content) + 31 <= 100 for d in big)


def test_a_table_is_its_own_chunk_and_never_merged_with_text():
    table = Block(kind="table", text="Revenue | 1 | 2\nCost | 3 | 4", title="Results")
    drafts = run([T(para(10, "a")), table, T(para(10, "b"))], [Section("k", "t", 0, 3)])
    assert [(d.chunk_type, d.table_title) for d in drafts] == [("text", None), ("table", "Results"), ("text", None)]
    assert drafts[1].content == table.text
