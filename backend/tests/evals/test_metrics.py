"""Tests for evals.metrics (spec tests 1-5, plan X1)."""
import pytest

from evals import metrics
from evals.metrics import first_ranks, is_relevant, normalise


# ── normalise (test 1) ─────────────────────────────────────────────────────

def test_normalise_collapses_nbsp_and_spaces():
    assert normalise("net\xa0\xa0sales   were\n\tup") == "net sales were up"


def test_normalise_strips_punctuation_and_symbols():
    text = "“Total” ‘net’ sales – up 5% — to $391,035"
    assert normalise(text) == "total net sales up 5 to 391035"


def test_normalise_nfkc_ligature_and_lowercase():
    assert normalise("Proﬁt AND Proﬂow") == "profit and proflow"


def test_normalise_currency_spacing_is_irrelevant():
    assert normalise("$ 391,035") == normalise("$391,035") == "391035"


def test_normalise_parenthesised_negative_and_replacement_char():
    assert normalise("(1,234)") == "1234"
    assert normalise("�revenue") == "revenue"


def test_normalise_empty():
    assert normalise("") == ""
    assert normalise(" $ % , ") == ""


# ── is_relevant (test 2) ───────────────────────────────────────────────────

# 200 normalised characters of distinct-enough lowercase text.
LONG_QUOTE = (
    "the company recorded total net sales growth across every geographic segment "
    "driven by strong demand for services while hardware revenue declined modestly "
    "in the americas and greater china during fiscal"
)[:200]


def test_long_quote_fixture_is_already_normalised():
    assert normalise(LONG_QUOTE) == LONG_QUOTE
    assert len(LONG_QUOTE) == 200


def test_long_quote_matches_its_last_60_chars():
    chunk = "unrelated preamble text " + LONG_QUOTE[-60:] + " unrelated trailing text"
    assert is_relevant(chunk, LONG_QUOTE)


def test_long_quote_does_not_match_59_chars():
    chunk = "unrelated preamble text " + LONG_QUOTE[-59:]
    assert not is_relevant(chunk, LONG_QUOTE)


def test_long_quote_matches_a_middle_window():
    chunk = "xx " + LONG_QUOTE[70:130] + " yy"
    assert is_relevant(chunk, LONG_QUOTE)


def test_short_quote_matches_only_when_whole():
    quote = "operating income rose sharply in q4"  # 35 chars
    assert len(normalise(quote)) == 35
    assert is_relevant("blah " + quote + " blah", quote)
    assert not is_relevant("blah " + quote[:-1] + " blah", quote)
    assert not is_relevant("blah " + quote[1:] + " blah", quote)


def test_punctuation_and_whitespace_differences_still_match():
    quote = "Total net sales $ 391,035 — 383,285"
    chunk = "Results:\n  TOTAL NET SALES\xa0$391,035 - 383,285 (in millions)"
    assert is_relevant(chunk, quote)


def test_empty_quote_is_never_relevant():
    assert not is_relevant("anything", "")
    assert not is_relevant("anything", " $ ")


def test_quote_windows_shapes():
    assert metrics.quote_windows("abc") == ("abc",)
    assert len(metrics.quote_windows("a" * 59)) == 1
    windows = metrics.quote_windows(LONG_QUOTE)
    assert all(len(w) == 60 for w in windows)
    assert windows[0] == LONG_QUOTE[:60] and windows[-1] == LONG_QUOTE[-60:]


# ── first_ranks ────────────────────────────────────────────────────────────

def test_first_ranks():
    returned = ["a", "b", "c", "d"]
    assert first_ranks(returned, [{"c", "d"}, {"x"}, {"a"}]) == [3, None, 1]


def test_first_ranks_empty_inputs():
    assert first_ranks([], [{"a"}]) == [None]
    assert first_ranks(["a"], []) == []


@pytest.mark.parametrize("returned", [["a", "a", "b"], ("a", "b")])
def test_first_ranks_uses_first_occurrence(returned):
    assert first_ranks(returned, [{"a"}, {"b"}])[0] == 1
