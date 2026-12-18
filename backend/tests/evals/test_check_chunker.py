"""check_chunker version 0 (ingestion-v2 spec req 52; plan S3-4). Offline: local files only, no DB."""
import hashlib
import json
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app.ingestion.v2 import html_blocks
from evals import check_chunker

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
FILINGS = (("sec_like_10k.html", "10-K", "2026-09-26"), ("sec_like_10q.html", "10-Q", "2026-09-30"))
K, Q = "EXMP_10-K_2026-09-26.htm", "EXMP_10-Q_2026-09-30.htm"


@pytest.fixture
def corpus(tmp_path):
    """A tmp cache and corpus.json made from the synthetic filings, named as seed_corpus caches them."""
    (tmp_path / "cache").mkdir()
    entries = []
    for i, (name, form, period) in enumerate(FILINGS):
        raw = (FIXTURES / name).read_bytes()
        entries.append({"ticker": "EXMP", "form": form, "accession": f"0000000000-26-00000{i}",
                        "period_of_report": period, "primary_document": name,
                        "sha256": hashlib.sha256(raw).hexdigest(), "document": f"EXMP_{form}_{period}.htm"})
        (tmp_path / "cache" / f"0000000000-26-00000{i}_{name}").write_bytes(raw)
    (tmp_path / "corpus.json").write_text(json.dumps(entries), encoding="utf-8")
    return tmp_path, entries


def _run(tmp_path, *extra):
    return check_chunker.main(["--chunker", "v2", "--cache", str(tmp_path / "cache"),
                               "--corpus", str(tmp_path / "corpus.json"),
                               "--confirmed", str(tmp_path / "fiscal_confirmed.json"), *extra])


def test_fixtures_hold_the_invariant_and_report_tables_facts_and_hidden(corpus, capsys):
    assert _run(corpus[0], "--tables") == 0
    out = capsys.readouterr().out
    assert f"{K}: tables " in out and "invariant failures 0" in out
    assert "facts: type=10-K period_end=2026-09-26 fiscal_year=2026 fiscal_period=FY symbol=EXMP; " \
           "fiscal unconfirmed" in out
    assert "fiscal_year=2027 fiscal_period=Q1" in out and "hidden: ix:header 1, display:none " in out
    assert "invariant failures: 0\nfact mismatches: 0\nabsent dei names: 0\n" in out
    tables = [ln for ln in out.splitlines() if ln.startswith("    table ")]
    assert tables and all(ln.endswith(" ok") for ln in tables) and any(" layout " in ln for ln in tables)
    assert any(" data " in ln for ln in tables) and out.rstrip().endswith("0 invariant failure(s)")


@pytest.mark.parametrize("name, fake, expect", [
    ("merge_fillers", lambda cells: list(cells)[:-1] or list(cells), "rows): at char "),
    ("parse_html", lambda raw: html_blocks.ParsedDocument(blocks=[]), "parser table blocks (0) differ"),
])
def test_invariant_failure_exits_1(corpus, capsys, monkeypatch, name, fake, expect):
    monkeypatch.setattr(html_blocks, name, fake)
    assert _run(corpus[0]) == 1
    out = capsys.readouterr().out
    assert expect in out and "invariant failures: 0\n" not in out


@pytest.mark.parametrize("damage", ["no_cache", "no_file", "sha", "no_corpus", "bad_confirmed"])
def test_missing_or_wrong_inputs_exit_2(corpus, damage, capsys):
    tmp_path, entries = corpus
    first = tmp_path / "cache" / f"{entries[0]['accession']}_{entries[0]['primary_document']}"
    if damage in ("no_cache", "no_file"):
        first.unlink()
        if damage == "no_cache":
            for f in (tmp_path / "cache").iterdir():
                f.unlink()
            (tmp_path / "cache").rmdir()
    elif damage == "sha":
        first.write_bytes(first.read_bytes() + b" ")
    elif damage == "no_corpus":
        (tmp_path / "corpus.json").unlink()
    else:
        (tmp_path / "fiscal_confirmed.json").write_text('["not", "a", "map"]', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        _run(tmp_path)
    assert exc.value.code == 2 and capsys.readouterr().err.startswith("error: ")


def test_confirmed_and_corpus_mismatches_are_reported_not_exit_1(corpus, capsys):
    tmp_path, entries = corpus
    entries[0]["ticker"] = "OTHR"
    (tmp_path / "corpus.json").write_text(json.dumps(entries), encoding="utf-8")
    (tmp_path / "fiscal_confirmed.json").write_text(json.dumps({
        K: {"fiscal_year": 2026, "fiscal_period": "FY"}, Q: {"fiscal_year": 2026, "fiscal_period": "Q1"},
    }), encoding="utf-8")
    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "symbol=EXMP; fiscal confirmed" in out and "symbol=EXMP; fiscal MISMATCH" in out
    assert (f"fact mismatches: 2\n  {K}: trading_symbol EXMP != corpus.json OTHR\n"
            f"  {Q}: fiscal_year 2027 != confirmed 2026\n") in out


def test_absent_and_unparsable_dei_names():
    soup = BeautifulSoup('<ix:nonNumeric name="dei:DocumentFiscalYearFocus">FY26</ix:nonNumeric>', "html.parser")
    entry = {"form": "10-K", "ticker": "EXMP", "period_of_report": "2026-09-26"}
    absent, unparsable, mismatches, fiscal = check_chunker.fact_report(
        soup, check_chunker.extract_facts(soup), entry, None)
    assert "dei:TradingSymbol" in absent and "dei:DocumentFiscalYearFocus" not in absent
    assert unparsable == ["dei:DocumentFiscalYearFocus"] and mismatches == [] and fiscal == "unconfirmed"


def test_hidden_stats_counts_what_drop_hidden_removes():
    soup = BeautifulSoup(
        '<body><div style="display: none"><ix:header>hdr</ix:header>gone text<table><tr><td>x</td></tr></table></div>'
        '<table><tr><td>a<span style="DISPLAY:none">b</span></td><td>c</td></tr></table></body>', "html.parser")
    assert check_chunker.hidden_stats(soup) == {"ix_header": 1, "display_none": 2, "tables_hidden": 1,
                                                "display_none_chars": len("gone text x") + 1, "hidden_in_tables": 1}


def test_section_report_on_the_fixtures(corpus, capsys):
    assert _run(corpus[0]) == 0
    out = capsys.readouterr().out
    assert re.search(r"sections: 10 \(in proposed range 8-25; unsectioned \d+\.\d% of tokens\): part1_item1, "
                     r"part1_item1a, part1_item2, part1_item3, part2_item5, part2_item7, part2_item7a, part2_item8, "
                     r"part3_item10, part4_item15\n", out)
    assert re.search(r"sections: 8 \(in proposed range 4-12; unsectioned \d+\.\d% of tokens\): part1_item1, ", out)
    assert "section warnings: 0\nsections outside range: 0\n" in out


def test_section_detection_failure_lists_the_first_5_candidates_and_is_not_an_exit_1():
    blocks = [html_blocks.Block(kind="text", text=t) for t in
              ("PART I", "body " * 50, "PART II", "PART III", "Item 1. A", "body", "PART IV", "Item 2. B", "x")]
    r = check_chunker.section_report(blocks, "10-K", None)
    assert r["count"] == 0 and not r["in_range"] and r["warnings"] == ["section_detection_failed"]
    assert r["candidates"] == ["PART I", "PART II", "PART III", "Item 1. A", "PART IV"]
    assert r["unsectioned"] == 1.0
    assert check_chunker.section_report(blocks, "8-K", None)["in_range"]  # no proposed range: not flagged