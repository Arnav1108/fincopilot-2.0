"""Tests for evals.golden.validate (spec test 12: schema and count rules)."""
import copy
import json
from pathlib import Path

import pytest

from evals.golden import validate

AAPL_K = "AAPL_10-K_2024-09-28.htm"
AAPL_Q = "AAPL_10-Q_2024-12-28.htm"
MSFT_K = "MSFT_10-K_2024-06-30.htm"
MANIFEST_DOCS = {AAPL_K: "00000000-0000-0000-0000-00000000000a",
                 AAPL_Q: "00000000-0000-0000-0000-00000000000b",
                 MSFT_K: "00000000-0000-0000-0000-00000000000c"}
QUOTE = "Total net sales were 391,035 million for the fiscal year ended September 28"
QUOTE_2 = "Microsoft Cloud revenue increased 23 percent to 137.4 billion this fiscal year"


def _ev(document=AAPL_K, quote=QUOTE, pages=None):
    return {"document": document, "answer_quote": quote, "answer_pages": pages}


def _q(qid, category, **overrides):
    base = {
        "id": qid,
        "question": f"Golden question {qid} about the corpus?",
        "category": category,
        "answerable": category != "unanswerable",
        "evidence": [] if category == "unanswerable" else [_ev()],
        "reference_answer": "Reference answer.",
        "key_figures": [{"label": "net sales", "value": 391035000000, "unit": "usd"}]
        if category in ("figure_text", "figure_table") else [],
    }
    if category == "cross_company":
        base["evidence"] = [_ev(AAPL_K), _ev(MSFT_K, QUOTE_2)]
    base.update(overrides)
    return base


def _valid_set():
    """60 valid questions with the counts of spec req 24."""
    lines, n = [], 0
    for category, count in validate.FULL_COUNTS.items():
        for _ in range(count):
            n += 1
            lines.append(_q(f"q{n:03d}", category))
    return lines


def _write(tmp_path, lines, name="v1.jsonl"):
    path = tmp_path / name
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def _manifest_file(tmp_path, documents=None):
    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:rag-golden-v1",
        "user_id": "00000000-0000-0000-0000-000000000001",
        "conversation_id": "00000000-0000-0000-0000-000000000002",
        "seeded_at": "2026-12-09T00:00:00Z",
        "documents": documents or MANIFEST_DOCS,
        "chunk_counts": {name: 3 for name in (documents or MANIFEST_DOCS)},
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _problems(tmp_path, lines):
    _, problems = validate.validate_file(_write(tmp_path, lines), {"documents": MANIFEST_DOCS})
    return problems


def _with(index, **overrides):
    lines = _valid_set()
    lines[index] = {**lines[index], **overrides}
    return lines


# indices into _valid_set(): figure_text 0-11, figure_table 12-23, narrative 24-35,
# cross_period 36-43, cross_company 44-51, unanswerable 52-59
FT, FTAB, NARR, XP, XC, UNANS = 0, 12, 24, 36, 44, 52


def test_valid_set_passes(tmp_path):
    assert _problems(tmp_path, _valid_set()) == []


def test_cli_exit_codes(tmp_path, capsys):
    golden = _write(tmp_path, _valid_set())
    manifest = _manifest_file(tmp_path)
    assert validate.run(validate.build_parser().parse_args(["--golden", str(golden), "--manifest", str(manifest)])) == 0
    bad = _write(tmp_path, _with(FT, id="q1"), name="bad.jsonl")
    assert validate.run(validate.build_parser().parse_args(["--golden", str(bad), "--manifest", str(manifest)])) == 1
    assert "FAIL q1" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        validate.run(validate.build_parser().parse_args(["--golden", str(tmp_path / "x.jsonl"), "--manifest", str(manifest)]))
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        validate.run(validate.build_parser().parse_args(["--golden", str(golden), "--manifest", str(tmp_path / "m.json")]))
    assert exc.value.code == 2


# ── req 23: schema ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("overrides, fragment", [
    ({"id": "q1"}, "schema: id"),
    ({"id": "Q001"}, "schema: id"),
    ({"question": "short?"}, "schema: question"),
    ({"question": "x" * 501}, "schema: question"),
    ({"category": "figures"}, "schema: category"),
    ({"answerable": "yes"}, "schema: answerable"),
    ({"reference_answer": ""}, "schema: reference_answer"),
    ({"key_figures": [{"label": "x", "value": 1.0, "unit": "eur"}]}, "schema: key_figures.0.unit"),
    ({"key_figures": [{"label": "x", "unit": "usd"}]}, "schema: key_figures.0.value"),
    ({"evidence": [{"document": AAPL_K, "answer_quote": QUOTE}]}, "schema: evidence.0.answer_pages"),
    ({"evidence": [{**_ev(), "answer_pages": ["3"]}]}, "schema: evidence.0.answer_pages"),
    ({"extra_field": 1}, "schema: extra_field"),
])
def test_schema_rule_failures(tmp_path, overrides, fragment):
    problems = _problems(tmp_path, _with(FT, **overrides))
    assert any(fragment in p.reason for p in problems), problems


def test_schema_passing_variants(tmp_path):
    lines = _valid_set()
    lines[FT]["evidence"] = [_ev(pages=[3, 4])]
    lines[FT]["question"] = "x" * 500
    lines[FT]["key_figures"] = [{"label": "eps", "value": 6, "unit": "usd_per_share"}]
    assert _problems(tmp_path, lines) == []


def test_invalid_json_and_duplicate_ids(tmp_path):
    lines = _valid_set()
    lines[1]["id"] = lines[0]["id"]
    path = _write(tmp_path, lines)
    path.write_text(path.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")
    _, problems = validate.validate_file(path, {"documents": MANIFEST_DOCS})
    reasons = [str(p) for p in problems]
    assert any(r.startswith("line 61: invalid JSON") for r in reasons)
    assert any(r == "q001: duplicate id (2 lines)" for r in reasons)


# ── req 24: counts ─────────────────────────────────────────────────────────

def test_wrong_total_rejected(tmp_path):
    problems = _problems(tmp_path, _valid_set()[:-1])
    assert any("has 59 questions, expected 60" in p.reason for p in problems)
    assert any("has 7 unanswerable questions, expected 8" in p.reason for p in problems)


def test_wrong_category_mix_rejected(tmp_path):
    lines = _valid_set()
    lines[NARR] = _q(lines[NARR]["id"], "figure_text")
    problems = _problems(tmp_path, lines)
    assert any("has 13 figure_text questions, expected 12" in p.reason for p in problems)
    assert any("has 11 narrative questions, expected 12" in p.reason for p in problems)


# ── req 25: answerable iff not unanswerable ────────────────────────────────

def test_answerable_category_mismatch(tmp_path):
    assert any("answerable=False" in p.reason for p in _problems(tmp_path, _with(NARR, answerable=False)))
    assert any("answerable=True" in p.reason for p in _problems(tmp_path, _with(UNANS, answerable=True)))


def test_unanswerable_needs_empty_evidence_and_figures(tmp_path):
    problems = _problems(tmp_path, _with(UNANS, evidence=[_ev()]))
    assert any("evidence == []" in p.reason for p in problems)
    problems = _problems(tmp_path, _with(UNANS, key_figures=[{"label": "x", "value": 1, "unit": "usd"}]))
    assert any("key_figures == []" in p.reason for p in problems)


# ── req 26: evidence present and in the manifest ───────────────────────────

def test_answerable_needs_evidence(tmp_path):
    problems = _problems(tmp_path, _with(NARR, evidence=[]))
    assert any("at least 1 evidence item" in p.reason for p in problems)


def test_evidence_document_must_be_in_manifest(tmp_path):
    problems = _problems(tmp_path, _with(NARR, evidence=[_ev("JPM_10-K_2024-12-31.htm")]))
    assert [(p.evidence_index, "not in the manifest" in p.reason) for p in problems] == [(0, True)]


# ── req 27: evidence count rules ───────────────────────────────────────────

@pytest.mark.parametrize("index", [FT, FTAB, NARR])
def test_single_item_categories_need_exactly_one(tmp_path, index):
    problems = _problems(tmp_path, _with(index, evidence=[_ev(), _ev(AAPL_Q)]))
    assert any("needs exactly 1 evidence item, has 2" in p.reason for p in problems)


def test_cross_period_single_item_passes(tmp_path):
    assert _problems(tmp_path, _with(XP, evidence=[_ev(AAPL_K)])) == []


def test_cross_period_two_documents_same_ticker_passes(tmp_path):
    assert _problems(tmp_path, _with(XP, evidence=[_ev(AAPL_K), _ev(AAPL_Q)])) == []


def test_cross_period_two_tickers_fails(tmp_path):
    problems = _problems(tmp_path, _with(XP, evidence=[_ev(AAPL_K), _ev(MSFT_K, QUOTE_2)]))
    assert any("spans several tickers" in p.reason for p in problems)


def test_cross_company_needs_two_items_from_two_tickers(tmp_path):
    problems = _problems(tmp_path, _with(XC, evidence=[_ev(AAPL_K)]))
    assert any("at least 2 evidence items" in p.reason for p in problems)
    problems = _problems(tmp_path, _with(XC, evidence=[_ev(AAPL_K), _ev(AAPL_Q)]))
    assert any("at least 2 distinct tickers" in p.reason for p in problems)


# ── req 28: key figures ────────────────────────────────────────────────────

@pytest.mark.parametrize("index", [FT, FTAB])
def test_figure_categories_need_key_figures(tmp_path, index):
    assert any("key_figures entry" in p.reason for p in _problems(tmp_path, _with(index, key_figures=[])))


def test_narrative_may_have_no_key_figures(tmp_path):
    assert _problems(tmp_path, _with(NARR, key_figures=[])) == []


# ── req 29: quote length after normalise ───────────────────────────────────

def test_short_quote_rejected_after_normalise(tmp_path):
    # 35 raw characters, but only 21 once punctuation, symbols and extra spaces go.
    quote = "$ 1,234.5 % -- total, net sales!!!!"
    assert len(quote) >= 30
    problems = _problems(tmp_path, _with(NARR, evidence=[_ev(quote=quote)]))
    assert any(p.evidence_index == 0 and "shorter than 30" in p.reason for p in problems)


def test_ticker_of():
    assert validate.ticker_of("AAPL_10-K_2024-09-28.htm") == "AAPL"
