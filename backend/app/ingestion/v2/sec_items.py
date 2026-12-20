"""Standard Form 10-K and 10-Q items: the part of a 10-K item and the official item titles.

Plan amendments A19 (for 10-K the part comes from the item number, overriding detected
Part lines, which are often running page headers) and A20 (the context header uses the
official SEC item title; the raw heading is kept as ``raw_section_title``). The titles
follow the Form 10-K and Form 10-Q item lists; they were written without a live check
(D12) and are unverified. Pure: no settings, no I/O.
"""
from __future__ import annotations

import re

TEN_K_TITLES = {
    "1": "Business", "1a": "Risk Factors", "1b": "Unresolved Staff Comments", "1c": "Cybersecurity",
    "2": "Properties", "3": "Legal Proceedings", "4": "Mine Safety Disclosures",
    "5": "Market for Registrant's Common Equity, Related Stockholder Matters and Issuer Purchases of Equity "
         "Securities",
    "6": "[Reserved]",
    "7": "Management's Discussion and Analysis of Financial Condition and Results of Operations",
    "7a": "Quantitative and Qualitative Disclosures About Market Risk",
    "8": "Financial Statements and Supplementary Data",
    "9": "Changes in and Disagreements With Accountants on Accounting and Financial Disclosure",
    "9a": "Controls and Procedures", "9b": "Other Information",
    "9c": "Disclosure Regarding Foreign Jurisdictions that Prevent Inspections",
    "10": "Directors, Executive Officers and Corporate Governance", "11": "Executive Compensation",
    "12": "Security Ownership of Certain Beneficial Owners and Management and Related Stockholder Matters",
    "13": "Certain Relationships and Related Transactions, and Director Independence",
    "14": "Principal Accountant Fees and Services",
    "15": "Exhibit and Financial Statement Schedules", "16": "Form 10-K Summary",
}
TEN_Q_TITLES = {  # keyed by section key: 10-Q Parts I and II reuse item numbers
    "part1_item1": "Financial Statements",
    "part1_item2": "Management's Discussion and Analysis of Financial Condition and Results of Operations",
    "part1_item3": "Quantitative and Qualitative Disclosures About Market Risk",
    "part1_item4": "Controls and Procedures",
    "part2_item1": "Legal Proceedings", "part2_item1a": "Risk Factors",
    "part2_item2": "Unregistered Sales of Equity Securities and Use of Proceeds",
    "part2_item3": "Defaults Upon Senior Securities", "part2_item4": "Mine Safety Disclosures",
    "part2_item5": "Other Information", "part2_item6": "Exhibits",
}
_TEN_K_PARTS = ((range(1, 5), "1"), (range(5, 10), "2"), (range(10, 15), "3"), (range(15, 17), "4"))


def form_family(form: str | None) -> str | None:
    """``"10-K"`` or ``"10-Q"`` (amendments included), else None."""
    f = (form or "").upper().replace(" ", "")
    return "10-K" if f.startswith("10-K") else "10-Q" if f.startswith("10-Q") else None


def ten_k_part(item_id: str) -> str | None:
    """A19: the part of a 10-K item ("1"-"4") by its number; None for a non-standard item."""
    number = int(re.match(r"\d+", item_id).group())
    return next((part for numbers, part in _TEN_K_PARTS if number in numbers), None)


def canonical_title(family: str | None, key: str, item_id: str) -> str | None:
    """A20: ``"Item 1A. Risk Factors"`` for a standard item of a 10-K or 10-Q, else None."""
    name = TEN_K_TITLES.get(item_id) if family == "10-K" else TEN_Q_TITLES.get(key) if family == "10-Q" else None
    return f"Item {item_id.upper()}. {name}" if name else None
