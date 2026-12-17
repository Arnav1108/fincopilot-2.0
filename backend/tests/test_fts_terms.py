"""FTS OR-term builder (plan S4-1; spec reqs 51-53)."""
import hashlib
import re

import pytest

from app.services import fts_terms as ft


def test_rnd_example():
    # Spec testing plan: r/d are one character; how/much/did/on/in are stopwords;
    # fiscal and 2026 are stoplisted; apple stays (no company-name source, R1).
    query = "How much did Apple spend on R&D in fiscal 2026?"
    assert ft.build_fts_terms(query, {"aapl"}) == ["apple", "spend"]


@pytest.mark.parametrize("token", ["10-K", "FY2025", "Q3", "2026", "10q", "fy25", "8-K", "1999"])
def test_forms_years_and_quarters_dropped(token):
    assert ft.build_fts_terms(f"{token} revenue") == ["revenue"]


def test_conversation_tickers_are_extra_stopwords():
    assert ft.build_fts_terms("AAPL vs MSFT margins", {"aapl", "MSFT"}) == ["vs", "margins"]
    assert ft.build_fts_terms("AAPL vs MSFT margins") == ["aapl", "vs", "msft", "margins"]


def test_all_stopword_query_gives_nothing():
    assert ft.fts_terms("What was the company's fiscal year?") == ([], 0)
    assert ft.fts_terms("") == ([], 0)


def test_tokens_split_on_dash_and_dot_unique_first_seen():
    terms = ft.build_fts_terms("Cash-flow and free cash.flow, cash; non-GAAP e.g. EBITDA")
    # "and" is a stopword; "e" and "g" (from e.g.) are one character; repeats are dropped.
    assert terms == ["cash", "flow", "free", "non", "gaap", "ebitda"]


def test_nfkc_normalised():
    # Full-width letters and the "ﬁ" ligature become plain ASCII before tokenising.
    assert ft.build_fts_terms("ＲＥＶＥＮＵＥ ﬁnancing") == ["revenue", "financing"]


def test_cap_of_32_with_dropped_count():
    words = [f"word{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(40)]
    terms, dropped = ft.fts_terms(" ".join(words))
    assert terms == words[:32] and dropped == 8


def test_every_term_matches_the_charset():
    query = "Revenue (€1.2bn) — up 12% y/y; Ärger über naïve café-sales @ 3.5x, R&D, Q4'25 #guidance"
    terms = ft.build_fts_terms(query)
    assert terms and all(re.fullmatch(r"[a-z0-9]+", t) for t in terms)


def test_postgres_stop_list_and_stoplist_sha():
    assert len(ft.POSTGRES_ENGLISH_STOP) == 127
    assert {"much", "fiscal", "holdings", "10-k"} <= ft.STATIC_STOPLIST
    expected = hashlib.sha256("\n".join(sorted(ft.STATIC_STOPLIST)).encode()).hexdigest()
    assert ft.STOPLIST_SHA256 == expected
    assert ft.STOPLIST_SHA256 == "8a3b52a578ef251d74336ca8a891eddbc462832109f2c80c18bb43ce919df38b"  # pinned: the list is fixed in S4 (req 53)
