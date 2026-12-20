"""Fiscal facts from inline-XBRL ``dei`` cover facts (spec req 18; decision Q2).

Facts are read only from ``ix:nonNumeric`` elements named ``dei:DocumentType``,
``dei:DocumentPeriodEndDate``, ``dei:DocumentFiscalYearFocus``,
``dei:DocumentFiscalPeriodFocus`` and ``dei:TradingSymbol`` (the first of each);
anything else, or a value that does not parse, is None. The year and period focus
usually sit in the hidden ``ix:header``, so facts are read before hidden content is
dropped. Facts never overwrite a caller's ticker or doc_type: ingestion copies only
``fiscal_year``, ``fiscal_period`` and ``period_end``. Pure: no settings, no I/O.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from bs4 import BeautifulSoup

FACT_NAMES = {
    "dei:DocumentType": "document_type",
    "dei:DocumentPeriodEndDate": "period_end",
    "dei:DocumentFiscalYearFocus": "fiscal_year",
    "dei:DocumentFiscalPeriodFocus": "fiscal_period",
    "dei:TradingSymbol": "trading_symbol",
}
FISCAL_PERIODS = frozenset({"FY", "Q1", "Q2", "Q3", "Q4"})
_DATE_FORMATS = ("%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y")


@dataclass(frozen=True)
class FiscalFacts:
    document_type: str | None = None
    period_end: date | None = None
    fiscal_year: int | None = None
    fiscal_period: str | None = None  # FY, Q1-Q4
    trading_symbol: str | None = None

    @property
    def missing(self) -> bool:
        """True when nothing usable for the fiscal columns was found (INFO fiscal_facts_missing)."""
        return self.fiscal_year is None and self.fiscal_period is None and self.period_end is None


def _text(element) -> str:
    return " ".join(element.get_text("").split())


def parse_period_end(value: str) -> date | None:
    cleaned = re.sub(r"[,.]", " ", value.replace("\u00a0", " "))
    cleaned = " ".join(cleaned.split())
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def parse_fiscal_year(value: str) -> int | None:
    return int(value) if re.fullmatch(r"(19|20|21)\d\d", value.strip()) else None


def parse_fiscal_period(value: str) -> str | None:
    v = value.strip().upper()
    return v if v in FISCAL_PERIODS else None


def extract_facts(soup: BeautifulSoup) -> FiscalFacts:
    raw: dict[str, str] = {}
    for element in soup.find_all("ix:nonnumeric"):
        field = FACT_NAMES.get(element.get("name", ""))
        if field and field not in raw:
            raw[field] = _text(element)
    symbol = (raw.get("trading_symbol") or "").strip().upper() or None
    return FiscalFacts(
        document_type=(raw.get("document_type") or "").strip() or None,
        period_end=parse_period_end(raw["period_end"]) if "period_end" in raw else None,
        fiscal_year=parse_fiscal_year(raw["fiscal_year"]) if "fiscal_year" in raw else None,
        fiscal_period=parse_fiscal_period(raw["fiscal_period"]) if "fiscal_period" in raw else None,
        trading_symbol=symbol,
    )


def fact_warnings(facts: FiscalFacts, caller_ticker: str | None) -> list[str]:
    """Warning event names for the caller to log (S6-3); the facts are still used."""
    ticker = (caller_ticker or "").strip().upper()
    if ticker and facts.trading_symbol and facts.trading_symbol != ticker:
        return ["fiscal_facts_ticker_mismatch"]
    return []
