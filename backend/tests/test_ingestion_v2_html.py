"""v2 HTML parser (ingestion-v2 spec reqs 10-17; plan S3-1, S3-2). Pure, offline."""
import re
import subprocess
import sys
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app.ingestion.v2 import html_blocks
from app.ingestion.v2.html_blocks import parse_html
from evals.metrics import normalise

FIXTURES = Path(__file__).parent / "fixtures"
SEC_FIXTURES = ("sec_like_10k.html", "sec_like_10q.html")
BACKEND_DIR = Path(__file__).resolve().parents[1]


def _raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _visible_text(raw: bytes) -> str:
    """Every visible string of the page once, in order (the reference for 'nothing lost, nothing repeated')."""
    soup = BeautifulSoup(html_blocks.decode(raw), "html.parser")
    html_blocks.drop_hidden(soup)
    return " ".join(html_blocks._strings(soup.body or soup))


def test_module_is_pure():
    # Req 10 / D-P2-7: importing the parser pulls in no settings, database or network client.
    code = (
        "import sys; import app.ingestion.v2.html_blocks, app.ingestion.v2.constants, app.ingestion.v2.config; "
        "bad = [m for m in ('app.config', 'app.database', 'app.models', 'sqlalchemy', 'openai', 'httpx', "
        "'requests', 'redis', 'celery') if m in sys.modules]; print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


@pytest.mark.parametrize("name", SEC_FIXTURES)
def test_no_text_emitted_twice(name):
    raw = _raw(name)
    blocks = parse_html(raw).blocks
    # Nothing lost, nothing repeated, order kept: the blocks are exactly the visible text.
    assert normalise(" ".join(b.text for b in blocks)) == normalise(_visible_text(raw))
    # Every unique sentence of the fixture appears exactly once.
    joined = " ".join(b.text for b in blocks)
    for n in set(re.findall(r"Statement (\d+) notes", joined)):
        assert joined.count(f"Statement {n} notes") == 1
    # No text block's normalised text occurs inside another block's (req 11). Paragraph-
    # length blocks only: a table-of-contents line legitimately prefixes its body heading.
    texts = [normalise(b.text) for b in blocks]
    for i, t in enumerate(texts):
        if blocks[i].kind == "text" and len(t) >= 100:
            assert not any(t in other for j, other in enumerate(texts) if j != i), blocks[i].text


@pytest.mark.parametrize("name", SEC_FIXTURES)
def test_hidden_content_dropped(name):
    joined = " ".join(b.text for b in parse_html(_raw(name)).blocks)
    for hidden in ("Hidden duplicate text", "hidden context text", "window.ignored", "font-family",
                   "exmp document"):
        assert hidden not in joined
    assert "UNITED STATES SECURITIES AND EXCHANGE COMMISSION" in joined  # the visible cover stays


def test_display_none_variants_and_ix_header():
    raw = (b'<html><body><div style="DISPLAY : None;color:red"><p>gone one</p></div>'
           b'<ix:header><p>gone two</p></ix:header><p>kept</p><script>gone three</script></body></html>')
    assert [b.text for b in parse_html(raw).blocks] == ["kept"]


def test_mixed_content_keeps_loose_text_once():
    raw = b"<html><body><div>loose <b>bold</b><p>inner</p>tail <span>end</span></div></body></html>"
    assert [b.text for b in parse_html(raw).blocks] == ["loose bold", "inner", "tail end"]


def test_nested_divs_emit_once():
    raw = b"<html><body><div><div><div><p>only once</p></div></div></div></body></html>"
    assert [b.text for b in parse_html(raw).blocks] == ["only once"]


def test_a_table_is_one_block():
    raw = (b"<html><body><table><tr><td><div><p>Net income</p></div></td><td>$</td><td>120,067</td></tr>"
           b"<tr><td>EPS</td><td>6.11</td><td>4.02</td></tr></table><p>after</p></body></html>")
    blocks = parse_html(raw).blocks
    assert [b.kind for b in blocks] == ["table", "text"]
    assert "Net income" in blocks[0].text and "6.11" in blocks[0].text


def test_decode_matches_v1(tmp_path):
    # Req 13: one decode, UTF-8 with replacement; normalise output equals v1's for the same bytes.
    from app.tasks.ingestion import _parse_html

    raw = ("<html><body><p>The Company\u2019s fiscal\u00a0year ends</p><p>bad ".encode("utf-8")
           + b"\xff byte\r\nnext line</p></body></html>")
    path = tmp_path / "decode.html"
    path.write_bytes(raw)
    (_, v1_text), = _parse_html(str(path))
    v2_text = " ".join(b.text for b in parse_html(raw).blocks)
    assert normalise(v2_text) == normalise(v1_text)
    assert "\ufffd" in v2_text  # replacement, as v1


# ── Tables (reqs 14-17; plan S3-2) ─────────────────────────────────────────────

def _top_level_tables(raw: bytes):
    soup = BeautifulSoup(html_blocks.decode(raw), "html.parser")
    html_blocks.drop_hidden(soup)
    return [t for t in soup.find_all("table") if t.find_parent("table") is None]


@pytest.mark.parametrize("name", SEC_FIXTURES)
def test_table_invariant_on_every_fixture_table(name):
    # normalise(v2 table) == normalise(v1 flatten) for every table; layout tables keep it as text.
    raw = _raw(name)
    blocks = parse_html(raw).blocks
    tables = [t for t in _top_level_tables(raw) if not html_blocks.is_layout_table(html_blocks.table_rows(t)[0])]
    table_blocks = [b for b in blocks if b.kind == "table"]
    assert len(table_blocks) == len(tables) >= 2
    for block, table in zip(table_blocks, tables):
        assert normalise(block.text) == normalise(table.get_text(separator=" ", strip=True))


def _table_block(name: str, marker: str):
    return next(b for b in parse_html(_raw(name)).blocks if b.kind == "table" and marker in b.text)


def test_row_major_order_and_fragments_merged():
    seg = _table_block("sec_like_10k.html", "Greater China")
    assert seg.text.splitlines() == [
        "2026 | 2025",
        "Americas | $ 178,353 | 4 % | $ 167,045",
        "Greater China | 82,378 | (4 )% | 85,773",
        "Rest of Asia Pacific | (1,204 ) | 12 % | 30,658",
        "Total net sales | $ 416,161 | 6 % | $ 391,035",
    ]
    assert seg.rows[1] == ("Americas", "$ 178,353", "4 %", "$ 167,045")


def test_title_recorded_and_not_in_content():
    inc = _table_block("sec_like_10k.html", "Diluted earnings per share")
    assert inc.title == "Consolidated Statements of Operations (in millions, except per-share amounts)"
    assert inc.title not in inc.text
    assert inc.text.splitlines()[0] == "Line item | Q4 2026 | Q4 2025"
    toc = _table_block("sec_like_10k.html", "Risk Factors")
    assert toc.title == "TABLE OF CONTENTS"


def test_title_is_never_a_heading_or_long_block():
    raw = (b"<html><body><p>Item 7. Management Discussion</p><table><tr><th>a</th><th>b</th></tr>"
           b"<tr><td>1</td><td>2</td></tr></table><p>" + b"long " * 60 + b"</p><table><tr><td>x</td>"
           b"<td>y</td></tr><tr><td>3</td><td>4</td></tr></table></body></html>")
    assert [b.title for b in parse_html(raw).blocks if b.kind == "table"] == [None, None]


def test_header_rows():
    assert _table_block("sec_like_10k.html", "Diluted earnings").header_rows == 1  # <thead>
    assert _table_block("sec_like_10k.html", "Facility number 000").header_rows == 1  # all <th>
    assert _table_block("sec_like_10k.html", "Greater China").header_rows == 0  # "2026" is numeric
    raw = (b"<html><body><table><tr><td>Segment</td><td>Region</td></tr><tr><td>East</td><td>12</td></tr>"
           b"<tr><td>West</td><td>9</td></tr></table></body></html>")
    assert parse_html(raw).blocks[0].header_rows == 1  # non-numeric row 0, numeric row 1


@pytest.mark.parametrize("html, text", [
    (b"<table><tr><td>Signature</td><td>/s/ Jane</td></tr></table>", "Signature /s/ Jane"),  # one row
    (b"<table><tr><td>a1</td><td></td></tr><tr><td>a2</td></tr><tr><td>a3</td></tr></table>", "a1 a2 a3"),
    (b"<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td></td></tr></table>", "a b c"),  # 3 cells
])
def test_layout_tables_become_text(html, text):
    blocks = parse_html(b"<html><body>" + html + b"</body></html>").blocks
    assert [(b.kind, b.text, b.in_table) for b in blocks] == [("text", text, True)]


def test_caption_nested_table_and_empty_cells_keep_the_invariant():
    raw = (b"<html><body><table><caption>Cap text</caption><tr><td>h1</td><td></td><td>h2</td></tr>"
           b"<tr><td><table><tr><td>in1</td><td>in2</td></tr></table></td><td>5</td><td>6</td></tr>"
           b"<tr><td>r3</td><td>7</td><td>8</td></tr></table></body></html>")
    block, = parse_html(raw).blocks
    assert block.text.splitlines() == ["Cap text", "h1 | h2", "in1 in2 | 5 | 6", "r3 | 7 | 8"]
    table, = _top_level_tables(raw)
    assert normalise(block.text) == normalise(table.get_text(separator=" ", strip=True))


@pytest.mark.parametrize("cells, merged", [
    (["$", "1", "%"], ["$ 1 %"]), (["(", "2", ")"], ["( 2 )"]), (["x", ")%"], ["x )%"]),
    (["$"], ["$"]), (["%", "3"], ["%", "3"]), (["a", "$"], ["a $"]), (["\u2014", "4"], ["\u2014", "4"]),
])
def test_merge_fillers(cells, merged):
    assert html_blocks.merge_fillers(cells) == merged