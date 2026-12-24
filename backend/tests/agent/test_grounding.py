"""Grounding checks, pure (agent v2 spec R34-R40 as amended by Q3 and Q9; plan A7; T20, T24)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.agent import grounding as g


def _units(answer: str, question: str = "") -> list[g.Unit]:
    return g.split_units(answer, question)


def _check(answer: str, n_chunks: int = 10, question: str = "") -> g.Citations:
    return g.check_citations(_units(answer, question), n_chunks)


def test_module_is_pure():
    tree = ast.parse(Path(g.__file__).read_text(encoding="utf-8"))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    assert [n for n in names if n.startswith(("evals", "app."))] == ["app.services"]
    assert not {"openai", "httpx", "requests", "sqlalchemy"} & {n.split(".")[0] for n in names}


# ── Units (R35) ───────────────────────────────────────────────────────────────

def test_sentences_bullets_and_rows_are_units():
    units = _units("Revenue rose. Costs fell 5% [1].\n- Margin was 30% [2]\n| Segment | 4,100 [3] |\n|---|---|")
    assert [(u.line, u.text) for u in units] == [
        (0, "Revenue rose."), (0, "Costs fell 5% [1]."), (1, "Margin was 30% [2]"), (2, "| Segment | 4,100 [3] |")]


def test_protected_abbreviations_and_decimals_do_not_split():
    units = _units("U.S. sales were $4.7 billion [1]. Apple Inc. vs. Corp. peers grew. Next point.")
    assert [u.text for u in units] == ["U.S. sales were $4.7 billion [1].", "Apple Inc. vs. Corp. peers grew.",
                                       "Next point."]


def test_emphasis_is_removed_and_markers_are_not_numbers():
    (unit,) = _units("**Net sales** were `$391.0 billion` [1].")
    assert unit.text == "Net sales were $391.0 billion [1]."
    assert [n.raw for n in unit.numbers] == ["$391.0 billion"] and unit.markers == (1,)


# ── Citations (R36, Q9) ───────────────────────────────────────────────────────

def test_citations_sorted_unique_and_out_of_range():
    result = _check("Sales were 5,000 [11]. Costs were 4,000 [2][2]. Margin was 3% [0].", n_chunks=10)
    assert result.citations == (0, 2, 11) and result.out_of_range == (0, 11) and result.uncited == ()


def test_marker_in_the_same_bullet_cites_every_sentence_of_it():
    result = _check("- Revenue was 5,200. Operating income was 1,300 [1].")
    assert result.claim_sentences == 2 and result.uncited == ()


def test_paragraph_final_marker_over_three_sentences_leaves_two_uncited():
    result = _check("Revenue was 5,200. Operating income was 1,300. Net income was 900 [1].")
    assert result.claim_sentences == 3 and result.uncited == (0, 1)


def test_generic_sentence_is_exempt():
    result = _check("Here is a summary of the segment results. Overall, the trend is mixed.")
    assert result.claim_sentences == 0 and result.uncited == ()


@pytest.mark.parametrize("sentence", [
    "The company disclosed a material weakness.", "According to the filing, leases were renegotiated.",
    "The annual report lists three segments.", "Item 1A describes supply risks.",
])
def test_filing_claim_without_number_or_marker_is_uncited(sentence):
    (unit,) = _units(sentence)
    assert unit.cue and not unit.numbers
    assert _check(sentence).uncited == (0,)


def test_abstention_is_exempt_from_the_citation_rule_only():
    text = "The retrieved excerpts do not contain the 2026 segment figures."
    result = _check(text)
    assert result.uncited == () and _units(text)[0].abstention


# ── T24: looks_like_abstention (diagnostic only) ──────────────────────────────

@pytest.mark.parametrize(("text", "expected"), [
    ("The retrieved excerpts do not contain the figure.", True),
    ("That figure is not provided.", True),
    ("I cannot find the segment data.", True),
    ("There is no information on dividends.", True),
    ("The filing does not state a target.", True),
    ("The number is not in the retrieved excerpts.", True),
    ("Revenue was $5.2 billion [1].", False),
    ("", False),
])
def test_t24_looks_like_abstention(text, expected):
    assert g.looks_like_abstention(text) is expected


def test_t24_abstention_heuristic_never_changes_the_units():
    text = "The excerpts do not contain margins. Revenue was 5,200 [1]."
    assert [u.text for u in _units(text)] == ["The excerpts do not contain margins.", "Revenue was 5,200 [1]."]


# ── Claim numbers and the R37 exclusions (T20 rows) ───────────────────────────

@pytest.mark.parametrize(("sentence", "kept"), [
    ("In 2025 revenue was 5,200 [1].", ["5,200"]),  # a year
    ("As of September 30, 2026, cash was 4,100 [1].", ["4,100"]),  # a date
    ("On January 31 the board met [1].", []),
    ("The 10-Q and the 10-K both show 3% growth [1].", ["3%"]),  # form tokens
    ("Item 1A and Part II and Note 7 discuss leases [1].", []),
    ("In Q3 and FY2025 and FY 25 and fiscal 2026 margins held [1].", []),
    ("Revenue [1] was 7 [2].", ["7"]),  # markers are blanked, not numbers
])
def test_r37_exclusions(sentence, kept):
    (unit,) = _units(sentence)
    assert [n.raw for n in unit.numbers] == kept


@pytest.mark.parametrize("line", ["1. Revenue was 5,200 [1].", "2) Revenue was 5,200 [1].",
                                  "(a) Revenue was 5,200 [1].", "- 3. Revenue was 5,200 [1]."])
def test_list_index_is_not_a_claim_number(line):
    (unit,) = _units(line)
    assert [n.raw for n in unit.numbers] == ["5,200"] and unit.text == "Revenue was 5,200 [1]."


def test_number_from_the_question_is_excluded():
    question = "Did revenue pass $5 billion, and did margin pass 20%?"
    (unit,) = _units("Revenue passed $5 billion, at 6.1 billion, and margin was 20%.", question)
    assert [n.raw for n in unit.numbers] == ["6.1 billion"]
    # A restated figure alone is not a claim number, so the sentence needs no citation.
    assert _check("Yes, it passed $5 billion.", question=question).uncited == ()


def test_year_or_date_only_sentence_is_not_a_claim():
    assert _check("The fiscal year ended on June 30, 2025.").claim_sentences == 0
