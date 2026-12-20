"""Inline-XBRL fiscal facts (ingestion-v2 spec req 18, Q2; plan S3-3). Pure, offline."""
from datetime import date
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app.ingestion.v2.facts import FiscalFacts, extract_facts, fact_warnings, parse_period_end
from app.ingestion.v2.html_blocks import parse_html

FIXTURES = Path(__file__).parent / "fixtures"


def test_facts_from_synthetic_10k_cover_and_hidden_header():
    facts = parse_html((FIXTURES / "sec_like_10k.html").read_bytes()).facts
    assert facts == FiscalFacts("10-K", date(2026, 9, 26), 2026, "FY", "EXMP")


def test_facts_from_synthetic_10q():
    facts = parse_html((FIXTURES / "sec_like_10q.html").read_bytes()).facts
    assert (facts.fiscal_year, facts.fiscal_period, facts.period_end) == (2027, "Q1", date(2026, 9, 30))


def test_nested_period_end_like_real_filings():
    html = ('<ix:nonNumeric name="dei:DocumentPeriodEndDate"><ix:nonNumeric name="dei:CurrentFiscalYearEndDate">'
            'September&#160;26</ix:nonNumeric>, 2026</ix:nonNumeric>')
    assert extract_facts(BeautifulSoup(html, "html.parser")).period_end == date(2026, 9, 26)


def test_absent_facts_are_none_and_do_not_fail():
    facts = parse_html(b"<html><body><p>No XBRL here at all.</p></body></html>").facts
    assert facts == FiscalFacts() and facts.missing


@pytest.mark.parametrize("fy, fp, want", [
    ("2026", "FY", (2026, "FY")), ("2027", "q3", (2027, "Q3")), ("FY2026", "H1", (None, None)),
    ("26", "Q5", (None, None)),
])
def test_only_valid_year_and_fy_q1_q4(fy, fp, want):
    html = (f'<ix:nonNumeric name="dei:DocumentFiscalYearFocus">{fy}</ix:nonNumeric>'
            f'<ix:nonNumeric name="dei:DocumentFiscalPeriodFocus">{fp}</ix:nonNumeric>')
    facts = extract_facts(BeautifulSoup(html, "html.parser"))
    assert (facts.fiscal_year, facts.fiscal_period) == want


def test_other_names_are_ignored():
    html = '<ix:nonNumeric name="us-gaap:DocumentFiscalYearFocus">2020</ix:nonNumeric>'
    assert extract_facts(BeautifulSoup(html, "html.parser")).fiscal_year is None


@pytest.mark.parametrize("value, want", [
    ("September 26, 2026", date(2026, 9, 26)), ("Sept. 26 2026", None), ("2026-09-30", date(2026, 9, 30)),
    ("26 September 2026", date(2026, 9, 26)), ("09/30/2026", date(2026, 9, 30)), ("soon", None),
])
def test_parse_period_end(value, want):
    assert parse_period_end(value) == want


def test_ticker_mismatch_is_a_warning_and_never_overwrites():
    facts = FiscalFacts(trading_symbol="EXMP")
    assert fact_warnings(facts, " exmp ") == []
    assert fact_warnings(facts, "AAPL") == ["fiscal_facts_ticker_mismatch"]
    assert fact_warnings(facts, None) == [] and fact_warnings(FiscalFacts(), "AAPL") == []
