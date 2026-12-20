"""app/services/figures.py: the shared number code (agent-v2 spec R44, R45; T21, T25; plan P3-2)."""
from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

import pytest

from app.services import figures
from evals import evaluators

MOVED = ("SCALE_WORDS", "IMPLICIT_SCALES", "YEAR_RANGE", "IMPLICIT_SCALE_MIN_SIG_DIGITS", "RELATIVE_TOLERANCE",
         "_NUMBER_RE", "ExtractedNumber", "extract_numbers", "_is_year_like", "_implicit_scale_eligible",
         "number_matches")

# Every extraction text of tests/evals/test_evaluators.py.
EXTRACT_TEXTS = [
    "Net sales were $391.0 billion.", "Totals: 391,035 and $1,234.56 and .5",
    "Other income (expense) was (1,234) million", "net loss of ($2.5 billion)",
    "Gross margin was 45.6% versus 44.1 percent",
    "5 thousand", "5k", "5 K", "2.1 Million", "2.1mn", "2.1m", "3 BILLION", "3bn", "3b", "1.2 trillion",
    "over 5 months, 2 key items, in 2024 by Q4 and FY2023",
    "1,653", "4.7", "4,000", "0.05", "4", "$391,035",
    "Production averaged 4.7 (millions of oil-equivalent barrels daily)", "Total net sales: $391,035 (in millions)",
    "Margin was 4% (millions of users)", "4.7 (m)", "",
]

# Every (answer text, key figure value, unit) pair of the figure_match tests there.
MATCH_CASES = [
    ("Apple's net sales were $391.0 billion.", 391_035_000_000, "usd"),
    ("Apple's net sales were $391 billion.", 391_035_000_000, "usd"),
    ("Apple's net sales were $39.1 billion.", 391_035_000_000, "usd"),
    ("Total net sales: $391,035 (in millions)", 391_035_000_000, "usd"),
    ("Other expense was (1,234) million", -1_234_000_000, "usd"),
    ("Other expense was 1,234 million", -1_234_000_000, "usd"),
    ("Gross margin was 45.6%.", 45.62, "pct"), ("Gross margin was 45.6 percent.", 45.62, "pct"),
    ("Gross margin was 45.6.", 45.62, "pct"),
    ("In fiscal 2024 sales grew.", 2_024_000_000, "usd"), ("In fiscal 2024 sales grew.", 2_024_000, "shares"),
    ("Revenue was 2,200 (millions).", 2_200_000_000, "usd"),
    ("EPS was 6.11", 6.11, "usd_per_share"), ("EPS was 6.11", 6_110, "usd_per_share"),
    ("Leverage was 1.5", 1_500, "ratio"), ("15,550 (thousands of shares)", 15_550_000, "shares"),
    ("U.S. liquids production was 1,653 thousand barrels daily", 1_653_000, "count"),
    ("U.S. liquids production was 1,653 (thousands of barrels daily)", 1_653_000, "count"),
    ("15,550 employees", 15_550_000, "count"),
    ("Production averaged 4.7 (millions of oil-equivalent barrels daily)", 4_700_000, "count"),
    ("approximately 223,000 people", 223_000, "count"),
    ("U.S. liquids production was 1,494", 1_653_000, "count"),
    ("1,653 units", 1_653_000_000_000, "count"), ("1,653 units", 1_653_000_000_000, "usd"),
    ("In 2025 headcount grew.", 2_025_000, "count"),
    ("There were 4 of them.", 4_000_000, "count"), ("There were 4 of them.", 4_000_000, "usd"),
    ("There were 4 of them.", 4, "count"), ("There were 4 million of them.", 4_000_000, "count"),
    ("Revenue was $4.7 in the billions table.", 4_700_000_000, "usd"),
    ("Revenue was $4 in the billions table.", 4_000_000_000, "usd"),
    ("Growth was 4%.", 4.0, "pct"), ("Growth was 4%.", 4_000, "count"),
    ("about $1.2 billion", 1_249_000_000, "usd"), ("about $1.2 billion", 1_251_000_000, "usd"),
    ("Net sales were $391.0 billion with margin 40%.", 45.62, "pct"), ("", 391_035_000_000, "usd"),
]


def test_figures_imports_nothing_from_app_or_evals():
    tree = ast.parse(Path(figures.__file__).read_text(encoding="utf-8"))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert names and not [m for m in names if m.split(".")[0] in ("app", "evals")]


@pytest.mark.parametrize("name", MOVED)
def test_constants_and_regex_equal(name):
    a, b = getattr(figures, name), getattr(evaluators, name)
    if name == "_NUMBER_RE":
        assert (a.pattern, a.flags) == (b.pattern, b.flags)
    elif not callable(a):
        assert a == b


@pytest.mark.parametrize("name", MOVED)
def test_evaluators_reexport_the_shared_objects(name):
    # P3-2a2: one implementation; evaluators.X is figures.X.
    assert getattr(evaluators, name) is getattr(figures, name)


@pytest.mark.parametrize("text", EXTRACT_TEXTS)
def test_extraction_parity(text):
    got = [dataclasses.astuple(n) for n in figures.extract_numbers(text)]
    assert got == [dataclasses.astuple(n) for n in evaluators.extract_numbers(text)]
    flags = [(figures._is_year_like(n), figures._implicit_scale_eligible(n)) for n in figures.extract_numbers(text)]
    assert flags == [(evaluators._is_year_like(n), evaluators._implicit_scale_eligible(n))
                     for n in evaluators.extract_numbers(text)]


@pytest.mark.parametrize(("text", "value", "unit"), MATCH_CASES)
def test_matching_parity(text, value, unit):
    got = [figures.number_matches(float(value), unit, n) for n in figures.extract_numbers(text)]
    assert got == [evaluators.number_matches(float(value), unit, n) for n in evaluators.extract_numbers(text)]


# ── P3-2b: chunk-side matching (R38.1-4) and derived figures (R38.5) ──────────

def _n(text: str) -> figures.ExtractedNumber:
    (num,) = figures.extract_numbers(text)
    return num


@pytest.mark.parametrize(
    ("answer", "chunk", "expected"),
    [
        ("$82.4 billion", "82,378", True),  # the spec example: chunk scale in a header
        ("$82,378 million", "82,378", True),
        ("82,378", "$82.4 billion", True),  # implicit scale on the answer side
        ("$82.4 billion", "$82,378 million", True),
        ("$83.0 billion", "82,378", False),  # outside both tolerances
        ("45.6%", "45.6%", True),
        ("45.6%", "45.6", False),  # % only against %
        ("45.6", "45.6%", False),
        ("(1,234) million", "1,234 million", True),  # absolute values
        ("1,234 million", "(1,234)", True),
        ("4", "4,000", False),  # a low-precision bare number gets no implicit scale (A25)
        ("$4", "4,000", True),  # a "$" makes it eligible
        ("2024", "2,024", True),  # stated scales equal
        ("2024", "2,024,000", False),  # a year never gets an implicit scale
        ("1,653", "1,653,000", True),
        ("1,494", "1,653", False),
        ("about $1.2 billion", "1,249", True),  # tolerance from the answer's shown decimals
        ("about $1.2 billion", "1,251", False),
    ],
)
def test_chunk_number_matches(answer, chunk, expected):
    assert figures.chunk_number_matches(_n(answer), _n(chunk)) is expected


@pytest.mark.parametrize(
    ("x", "a", "b", "expected"),
    [
        ("$2.4 billion", "$82.4 billion", "$80.0 billion", True),  # difference
        ("$162.4 billion", "$82.4 billion", "$80.0 billion", True),  # sum
        ("1.03", "$82.4 billion", "$80.0 billion", True),  # ratio
        ("97.1%", "$80.0 billion", "$82.4 billion", True),  # ratio x 100, either order
        ("3.0%", "$82.4 billion", "$80.0 billion", True),  # percent change
        ("2.9%", "$80.0 billion", "$82.4 billion", True),  # percent change the other way, absolute
        ("5.0%", "$82.4 billion", "$80.0 billion", False),
        ("$3.4 billion", "$82.4 billion", "$80.0 billion", False),
        ("12", "7", "0", False),  # no division by zero; 7+0, 7-0 do not give 12
        ("7", "7", "0", True),
    ],
)
def test_derives(x, a, b, expected):
    assert figures.derives(_n(x), _n(a), _n(b)) is expected


# T21: with the key figure as the chunk number, chunk_number_matches agrees with
# number_matches for the usd, shares and pct fixtures. Negative key figures are left out:
# R38.2 compares absolute values, number_matches does not (documented limitation).
AGREE_CASES = [c for c in MATCH_CASES if c[2] in ("usd", "shares", "pct") and c[1] >= 0]


@pytest.mark.parametrize(("text", "value", "unit"), AGREE_CASES)
def test_chunk_matching_agrees_with_number_matches(text, value, unit):
    key = _n(f"{value}%" if unit == "pct" else f"{value}")
    for num in figures.extract_numbers(text):
        assert figures.chunk_number_matches(num, key) == figures.number_matches(float(value), unit, num), num.raw
