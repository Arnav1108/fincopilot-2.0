"""Tests for evals.metrics (spec tests 1-5, plan X1)."""
import math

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


# ── ndcg_at_k (test 3) ─────────────────────────────────────────────────────

def test_ndcg_single_item_rank_1():
    assert metrics.ndcg_at_k(["a", "x", "y"], [{"a"}], 5) == 1.0


def test_ndcg_single_item_rank_3():
    assert metrics.ndcg_at_k(["x", "y", "a"], [{"a"}], 5) == pytest.approx(0.5)


def test_ndcg_duplicates_collapse_to_one():
    # Two chunks relevant to the same single quote at ranks 1 and 2.
    assert metrics.ndcg_at_k(["a1", "a2", "x"], [{"a1", "a2"}], 5) == 1.0


def test_ndcg_two_items_at_ranks_2_and_4():
    expected = (1 / math.log2(3) + 1 / math.log2(5)) / (1 + 1 / math.log2(3))
    got = metrics.ndcg_at_k(["x", "a", "y", "b", "z"], [{"a"}, {"b"}], 5)
    assert got == pytest.approx(expected)


def test_ndcg_nothing_found():
    assert metrics.ndcg_at_k(["x", "y"], [{"a"}, {"b"}], 5) == 0.0


def test_ndcg_credits_lowest_index_item_once_per_rank():
    # Rank 1 is relevant to both items but credits only item 0; rank 2 credits item 1.
    got = metrics.ndcg_at_k(["ab", "b"], [{"ab"}, {"ab", "b"}], 5)
    assert got == pytest.approx(1.0)


def test_ndcg_ignores_ranks_beyond_k():
    assert metrics.ndcg_at_k(["x", "y", "a"], [{"a"}], 2) == 0.0


def test_ndcg_idcg_capped_at_k():
    # Three items, k=2: IDCG sums only two ranks, so a perfect top-2 scores 1.0.
    assert metrics.ndcg_at_k(["a", "b"], [{"a"}, {"b"}, {"c"}], 2) == pytest.approx(1.0)


# ── hit / any_hit / mrr / coverage (test 4) ────────────────────────────────

def test_rank_metrics_boundary_k():
    ranks = [5]
    assert metrics.hit_at_k(ranks, 5) == 1
    assert metrics.hit_at_k(ranks, 4) == 0
    assert metrics.mrr_at_k(ranks, 5) == pytest.approx(0.2)
    assert metrics.mrr_at_k(ranks, 4) == 0.0
    assert metrics.evidence_coverage_at_k(ranks, 5) == 1.0
    assert metrics.evidence_coverage_at_k(ranks, 4) == 0.0


def test_rank_metrics_no_relevant_chunk():
    ranks = [None]
    assert metrics.hit_at_k(ranks, 5) == 0
    assert metrics.any_hit_at_k(ranks, 5) == 0
    assert metrics.mrr_at_k(ranks, 5) == 0.0
    assert metrics.evidence_coverage_at_k(ranks, 5) == 0.0


def test_two_items_only_one_in_top_5():
    ranks = [2, 9]
    assert metrics.hit_at_k(ranks, 5) == 0
    assert metrics.any_hit_at_k(ranks, 5) == 1
    assert metrics.evidence_coverage_at_k(ranks, 5) == 0.5
    assert metrics.mrr_at_k(ranks, 5) == pytest.approx(0.5)


def test_two_items_both_in_top_5():
    ranks = [4, 2]
    assert metrics.hit_at_k(ranks, 5) == 1
    assert metrics.any_hit_at_k(ranks, 5) == 1
    assert metrics.evidence_coverage_at_k(ranks, 5) == 1.0
    assert metrics.mrr_at_k(ranks, 5) == pytest.approx(0.5)


@pytest.mark.parametrize("ranks", [[1], [3], [5], [6], [None]])
def test_single_item_hit_equals_any_hit(ranks):
    assert metrics.hit_at_k(ranks, 5) == metrics.any_hit_at_k(ranks, 5)


def test_rank_metrics_reject_empty_evidence_and_bad_k():
    with pytest.raises(ValueError):
        metrics.hit_at_k([], 5)
    with pytest.raises(ValueError):
        metrics.ndcg_at_k(["a"], [], 5)
    with pytest.raises(ValueError):
        metrics.mrr_at_k([1], 0)


def test_score_at_k_bundles_metrics_and_cuts_at_k():
    scores = metrics.score_at_k(["x", "a", "y", "z", "q", "b"], [{"a"}, {"b"}], 5)
    assert scores["first_ranks"] == [2, None]
    assert scores["hit"] == 0
    assert scores["any_hit"] == 1
    assert scores["mrr"] == pytest.approx(0.5)
    assert scores["evidence_coverage"] == 0.5
    assert scores["ndcg"] == pytest.approx((1 / math.log2(3)) / (1 + 1 / math.log2(3)))


# ── doc_matched_hit_at_k (X1) ──────────────────────────────────────────────

def test_doc_matched_hit_requires_own_document():
    returned = [("c1", "docB"), ("c2", "docA")]
    relevant = [{"c1", "c2"}]
    # c1 is relevant but from the wrong document; c2 is from the right one.
    assert metrics.doc_matched_hit_at_k(returned, relevant, ["docA"], 5) == 1
    assert metrics.doc_matched_hit_at_k(returned, relevant, ["docA"], 1) == 0
    # Plain hit@1 credits the wrong-document chunk.
    assert metrics.hit_at_k(first_ranks([c for c, _ in returned], relevant), 1) == 1


def test_doc_matched_hit_all_items():
    returned = [("c1", "docA"), ("c2", "docC")]
    relevant = [{"c1"}, {"c2"}]
    assert metrics.doc_matched_hit_at_k(returned, relevant, ["docA", "docB"], 5) == 0
    assert metrics.doc_matched_hit_at_k(returned, relevant, ["docA", "docC"], 5) == 1


def test_doc_matched_hit_length_mismatch():
    with pytest.raises(ValueError):
        metrics.doc_matched_hit_at_k([("c", "d")], [{"c"}], ["d", "e"], 5)


# ── aggregate (test 5) ─────────────────────────────────────────────────────

def test_aggregate_means_per_category_and_errors_excluded():
    records = [
        {"id": "q001", "category": "narrative", "error": None, "hit": 1, "mrr": 1.0},
        {"id": "q002", "category": "narrative", "error": None, "hit": 0, "mrr": 0.0},
        {"id": "q003", "category": "figure_text", "error": None, "hit": 1, "mrr": 0.5},
        {"id": "q004", "category": "figure_text", "error": "boom", "hit": 0, "mrr": 0.0},
    ]
    agg = metrics.aggregate(records, ["hit", "mrr"])
    assert agg["overall"] == {"n": 3, "n_errors": 1, "hit": pytest.approx(2 / 3), "mrr": pytest.approx(0.5)}
    assert list(agg["by_category"]) == ["figure_text", "narrative"]
    assert agg["by_category"]["narrative"] == {"n": 2, "n_errors": 0, "hit": 0.5, "mrr": 0.5}
    assert agg["by_category"]["figure_text"] == {"n": 1, "n_errors": 1, "hit": 1.0, "mrr": 0.5}


def test_aggregate_none_values_excluded_from_that_key_only():
    records = [
        {"category": "narrative", "faithfulness": None, "hit": 1},
        {"category": "narrative", "faithfulness": 0.5, "hit": 0},
    ]
    agg = metrics.aggregate(records, ["faithfulness", "hit"])
    assert agg["overall"]["n"] == 2
    assert agg["overall"]["faithfulness"] == 0.5
    assert agg["overall"]["hit"] == 0.5


def test_aggregate_all_errored_or_empty():
    agg = metrics.aggregate([{"category": "narrative", "error": "x", "hit": 1}], ["hit"])
    assert agg["overall"] == {"n": 0, "n_errors": 1, "hit": None}
    assert metrics.aggregate([], ["hit"]) == {
        "overall": {"n": 0, "n_errors": 0, "hit": None},
        "by_category": {},
    }
