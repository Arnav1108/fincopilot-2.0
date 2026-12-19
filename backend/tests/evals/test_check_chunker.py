"""check_chunker (ingestion-v2 spec req 52; plan S3-4, S4-3, S5-4). Offline: local files only, no DB."""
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


ROWS_QUOTE = "Americas | $ 178,353 | 4 % | $ 167,045 Greater China | 82,378"  # spans two table rows


def golden(tmp_path, *questions: list[tuple[str, str]]) -> None:
    """Write golden.jsonl: one question per list of (document, answer_quote) items."""
    lines = [json.dumps({"id": f"q{n:03d}", "question": "What does the filing say here?",
                         "category": "figure_table" if len(items) == 1 else "cross_period", "answerable": True,
                         "evidence": [{"document": d, "answer_quote": a, "answer_pages": None} for d, a in items],
                         "reference_answer": "x", "key_figures": []})
             for n, items in enumerate(questions, start=1)]
    (tmp_path / "golden.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run(tmp_path, *extra):
    if not (tmp_path / "golden.jsonl").exists():
        golden(tmp_path, [(K, ROWS_QUOTE)])
    return check_chunker.main(["--chunker", "v2", "--cache", str(tmp_path / "cache"),
                               "--golden", str(tmp_path / "golden.jsonl"),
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
    assert any(" data " in ln for ln in tables) and out.rstrip().endswith("0 invariant failure(s), 0 zero-match item(s)")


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

# ── S5-4: quote validity ──────────────────────────────────────────────────────

def test_a_quote_spanning_two_table_rows_matches_under_v2_and_counts_are_printed(corpus, capsys):
    assert _run(corpus[0]) == 0
    out = capsys.readouterr().out
    row = re.search(rf"^  q001\s+0\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)  {re.escape(K)}$", out, re.M)
    assert row and int(row[3]) >= 1 and int(row[4]) >= int(row[3])  # v2 own >= 1, corpus >= own
    assert "zero-match items (v2): 0\n" in out and "zero-match items (v1): 0\n" in out
    assert re.search(r"v2 chunks: \d+ \(tables \d+\); max header\+text \d+ tokens", out)


def test_a_zero_match_item_exits_1_and_is_listed(corpus, capsys):
    golden(corpus[0], [(K, ROWS_QUOTE)], [(Q, "this sentence appears nowhere in either synthetic filing")])
    assert _run(corpus[0]) == 1
    out = capsys.readouterr().out
    assert f"zero-match items (v2): 1\n  q002 evidence[0] {Q}\n" in out
    assert out.rstrip().endswith("2 zero-match item(s)")  # v1 and v2 both miss it


def test_a_quote_matching_only_another_document_is_a_zero_match(corpus, capsys):
    golden(corpus[0], [(Q, "Facility number 000 revenue | Region 0 | 1,000 | (200) | 800")])  # a 10-K-only table
    assert _run(corpus[0]) == 1
    row = re.search(rf"^  q001\s+0\s+0\s+(\d+)\s+0\s+(\d+)  {re.escape(Q)}$", capsys.readouterr().out, re.M)
    assert row and int(row[2]) >= 1  # found in the corpus, not in its own document


def test_a_labelling_hit_is_a_warning_and_exits_0(corpus, capsys):
    golden(corpus[0], [(K, "Statement 0 notes that revenue expenditure currency backlog"),
                       (K, "Statement 1 notes that supply guidance cloud litigation")])
    assert _run(corpus[0]) == 0
    out = capsys.readouterr().out
    assert re.search(rf"labelling-rule hits \(v2, warnings\): 1\n  q001: one chunk \({re.escape(K)} #\d+\) "
                     r"is relevant to every item\n", out)


def test_anchors_are_an_exact_prefilter():
    quote = check_chunker.normalise("Total net sales increased 6% to $416,161 million in fiscal 2026 " * 3)
    windows = check_chunker.quote_windows(quote)
    pieces = check_chunker.anchors(quote)
    assert all(any(p in w for p in pieces) for w in windows)  # every window holds an anchor
    assert check_chunker.anchors("short quote") == ("short quote",) and check_chunker.anchors("") == ()