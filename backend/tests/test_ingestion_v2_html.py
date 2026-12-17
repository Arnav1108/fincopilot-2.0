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
