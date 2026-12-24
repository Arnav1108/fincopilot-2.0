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


# ── T20 figure rows: check_answer and the report (R38, R39) ───────────────────

def _c(*texts: str) -> list[dict]:
    return [{"content": t, "metadata": {"chunk_id": f"c{i}"}} for i, t in enumerate(texts)]


def _report(answer: str, *texts: str, question: str = "", cap: int = 10) -> g.GroundingReport:
    return g.check_answer(answer, _c(*texts), question=question, cap=cap)


def _bad(report: g.GroundingReport) -> list[str]:
    return [u.raw for u in report.ungrounded]


@pytest.mark.parametrize(("answer", "chunk", "ungrounded"), [
    ("Net sales were $391,035 million [1].", "Total net sales 391,035", []),  # exact
    ("Operating income was $82.4 billion [1].", "Operating income 82,378", []),  # rounded, scale in the answer only
    ("Operating income was 82,378 [1].", "Operating income was $82.4 billion.", []),  # scale in the chunk only
    ("Gross margin was 46% [1].", "Gross margin 46.2%", []),
    ("Gross margin was 46% [1].", "Gross margin 46", ["46%"]),  # a percent matches only a percent
    ("Headcount was 1,653 [1].", "Employees: 1653", []),  # separators
    ("The segment lost (1,234) [1].", "Segment loss -1,234", []),  # parentheses, absolute values
    ("Capex was $9.1 billion [1].", "Capital expenditures 7,250", ["$9.1 billion"]),
])
def test_t20_figure_rows(answer, chunk, ungrounded):
    report = _report(answer, chunk)
    assert _bad(report) == ungrounded and report.ok is (not ungrounded)


@pytest.mark.parametrize("derived", ["a difference of $2.5 billion", "a ratio of 1.33", "a 25% rise over 8.0 billion"])
def test_t20_derived_from_two_grounded_operands(derived):
    chunk = "Revenue 10.0 billion; costs 7.5 billion; prior revenue 8.0 billion."
    report = _report(f"Revenue was $10.0 billion [1] and costs were $7.5 billion [1], {derived} [1].", chunk)
    assert _bad(report) == [] and report.derived_count == 1 and report.ok


def test_t20_derived_value_with_an_ungrounded_operand_fails():
    report = _report("Revenue was $10.0 billion [1], costs $7.5 billion [1], a difference of $2.5 billion [1].",
                     "Revenue 10.0 billion.")
    assert _bad(report) == ["$7.5 billion", "$2.5 billion"] and report.derived_count == 0


def test_t20_figure_only_in_an_uncited_chunk_fails():
    report = _report("Revenue was $10.0 billion [1].", "No figures here.", "Revenue 10.0 billion.")
    assert _bad(report) == ["$10.0 billion"]
    assert _bad(_report("Revenue was $10.0 billion [2].", "No figures here.", "Revenue 10.0 billion.")) == []


def test_t20_unit_without_marker_is_checked_against_every_chunk_seen():
    report = _report("Revenue was $10.0 billion.", "Nothing.", "Revenue 10.0 billion.")
    assert _bad(report) == [] and report.uncited == (0,) and not report.ok
    capped = _report("Revenue was $10.0 billion.", "Nothing.", "Revenue 10.0 billion.", cap=1)
    assert _bad(capped) == ["$10.0 billion"] and capped.n_chunks == 1


def test_t20_report_rows_for_markers_and_exclusions():
    chunks = [f"Chunk {i}" for i in range(10)]
    assert _report("Revenue rose [11].", *chunks).out_of_range == (11,)
    report = _report("In fiscal 2025 the 10-Q (Item 1A) for Q3 was filed on March 3, 2026 [1].", *chunks)
    assert report.numbers_checked == 0 and report.ok


def test_t20_abstention_without_a_number_is_ok():
    report = _report("The retrieved excerpts do not contain the dividend for 2026.", "Chunk text.")
    assert report.ok and report.claim_sentences == 0


def test_report_holds_no_chunk_text():
    import dataclasses

    report = _report("Revenue was $10.0 billion [1] and margin 99% [1].", "SECRET segment text 10.0 billion.")
    assert "SECRET" not in str(dataclasses.asdict(report))
    assert list(dataclasses.asdict(report)["ungrounded"]) == [{"raw": "99%", "sentence_index": 0}]


# ── annotate_inline (Q3) and the repair text (R42) ────────────────────────────

def test_annotate_marks_each_ungrounded_figure_once_in_its_own_unit():
    answer = "Revenue was $10.0 billion [1]. Capex was $9.1 billion [1]. Capex again: $9.1 billion [2]."
    report = _report(answer, "Revenue 10.0 billion.", "Capex 9.1 billion.")
    assert _bad(report) == ["$9.1 billion"]
    assert g.annotate_inline(answer, report) == (
        "Revenue was $10.0 billion [1]. Capex was $9.1 billion (unverified) [1]. Capex again: $9.1 billion [2].")


def test_annotate_keeps_markdown_and_list_indices():
    answer = "1. **Capex** was **$9.1** billion [1].\n2. Margin was 99% [1]."
    report = _report(answer, "Revenue 10.0 billion.")
    assert g.annotate_inline(answer, report) == (
        "1. **Capex** was **$9.1** billion (unverified) [1].\n2. Margin was 99% (unverified) [1].")


def test_annotate_leaves_uncited_claims_and_a_passing_answer_alone():
    answer = "Revenue was $10.0 billion. The filing disclosed leases."
    report = _report(answer, "Revenue 10.0 billion.")
    assert report.uncited == (0, 1) and g.annotate_inline(answer, report) == answer


def test_repair_problem_lines():
    answer = "Capex was $9.1 billion [1]. The filing disclosed leases. Margin rose [12]."
    report = _report(answer, "Revenue 10.0 billion.", "Other.")
    assert g.repair_problems(answer, report) == [
        '- the figure "$9.1 billion" in "Capex was $9.1 billion [1]." is not in the cited excerpt(s) [1]',
        '- "The filing disclosed leases." states a figure and has no citation',
        "- the marker [12] does not exist (excerpts are numbered 1 to 2)",
    ]


def test_repair_problem_cuts_the_sentence_at_160_characters():
    answer = "Capex was $9.1 billion, " + "and more words " * 20 + "[1]."
    (line,) = g.repair_problems(answer, _report(answer, "Revenue 10.0 billion."))
    assert line.count('"') == 4 and len(line.split('"')[3]) == 160


def test_repair_message():
    assert g.repair_message("Q?", "[1] [Source: a]\ntext", "Draft.", ["- p1", "- p2"]) == (
        "Question:\nQ?\n\nExcerpts:\n[1] [Source: a]\ntext\n\nDraft:\nDraft.\n\nProblems:\n- p1\n- p2")
