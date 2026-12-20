"""Generate the synthetic SEC-like fixtures for the v2 parser tests (ingestion-v2 plan S3-1).

Run from ``backend/``:  python -m tests.fixtures._make_sec_like

Writes ``sec_like_10k.html`` and ``sec_like_10q.html`` next to this file. Both are
fictional ("Example Corp", ticker EXMP) and model the markup the v2 parser must
handle (spec reqs 10-22): nested divs, an ``ix:header`` inside a ``display:none``
block, a cover page with ``ix:nonNumeric`` dei facts, a table of contents (as a table
in the 10-K, as paragraphs in the 10-Q), Part/Item headings (one with a non-breaking
space, Items 1B and 1C absent), an inline "see Item 7" cross-reference, split
``$``/``%``/``(``/``)`` cells, a ``<thead>`` table, two layout tables, an oversize
table, a repeated page header, a script and a style block. Every paragraph's text is
unique, so tests can check that nothing is emitted twice.
"""
from __future__ import annotations

from pathlib import Path

HERE = Path(__file__).parent

_WORDS = (
    "revenue margin segment liquidity capital expenditure headcount supply demand pricing "
    "currency exposure guidance outlook inventory backlog services cloud hardware software "
    "licensing regulatory litigation taxation depreciation amortization goodwill impairment "
    "dividend repurchase commodity hedging pension lease receivables payables warranty"
).split()


def para(seed: int, sentences: int = 4) -> str:
    """A unique, deterministic paragraph: each sentence carries its own serial number."""
    out = []
    for s in range(sentences):
        n = seed * 10 + s
        words = [_WORDS[(n * 7 + k * 5) % len(_WORDS)] for k in range(12)]
        out.append(f"Statement {n} notes that {' '.join(words)}.")
    return " ".join(out)


def _p(text: str) -> str:
    return f'<div><p style="margin:0">{text}</p></div>'


def _heading(text: str) -> str:
    return f'<div style="margin-top:12pt"><span style="font-weight:bold">{text}</span></div>'


def _page_break(page: int, form: str) -> str:
    return (f'<div style="text-align:center"><span>Example Corp | 2026 Form {form} | {page}</span></div>'
            '<hr style="page-break-after:always"/>')


def _ix_header(fy: str, fp: str) -> str:
    return (
        '<div style="display:none"><ix:header><ix:hidden>'
        f'<ix:nonNumeric name="dei:DocumentFiscalYearFocus" contextRef="c-1">{fy}</ix:nonNumeric>'
        f'<ix:nonNumeric name="dei:DocumentFiscalPeriodFocus" contextRef="c-1">{fp}</ix:nonNumeric>'
        '<ix:nonNumeric name="dei:AmendmentFlag" contextRef="c-1">false</ix:nonNumeric>'
        '</ix:hidden><ix:references><link:schemaRef xlink:href="exmp-20260926.xsd"/></ix:references>'
        '<ix:resources><xbrli:context id="c-1">hidden context text</xbrli:context></ix:resources>'
        '</ix:header></div>'
    )


def _cover(form: str, period_text: str) -> str:
    return (
        "<div><div><p>UNITED STATES SECURITIES AND EXCHANGE COMMISSION</p></div>"
        f'<div><p>FORM <ix:nonNumeric name="dei:DocumentType" contextRef="c-1">{form}</ix:nonNumeric></p></div>'
        '<div><p>For the period ended <ix:nonNumeric name="dei:DocumentPeriodEndDate" contextRef="c-1" '
        f'format="ixt:date-monthname-day-year-en">{period_text}</ix:nonNumeric></p></div>'
        '<div><p>Example Corp (Exact name of registrant). Trading symbol: '
        '<ix:nonNumeric name="dei:TradingSymbol" contextRef="c-1">EXMP</ix:nonNumeric></p></div></div>'
    )


def _segment_table() -> str:
    # Split $, %, ( and ) cells as inline XBRL filers emit them; an empty spacer column.
    return (
        "<div><p>Net sales by reportable segment (in millions)</p></div>"
        '<table style="width:100%"><tr><td></td><td colspan="3">2026</td><td></td><td colspan="3">2025</td></tr>'
        "<tr><td>Americas</td><td>$</td><td>178,353</td><td></td><td>4</td><td>%</td><td>$</td><td>167,045</td></tr>"
        "<tr><td>Greater China</td><td></td><td>82,378</td><td></td><td>(4</td><td>)%</td><td></td><td>85,773</td></tr>"
        "<tr><td>Rest of Asia Pacific</td><td></td><td>(1,204</td><td>)</td><td>12</td><td>%</td><td></td><td>30,658</td></tr>"
        "<tr><td>Total net sales</td><td>$</td><td>416,161</td><td></td><td>6</td><td>%</td><td>$</td><td>391,035</td></tr>"
        "</table>"
    )


def _income_table() -> str:
    return (
        "<div><p>Consolidated Statements of Operations (in millions, except per-share amounts)</p></div>"
        "<table><thead><tr><th>Line item</th><th>Q4 2026</th><th>Q4 2025</th></tr></thead><tbody>"
        "<tr><td>Net income</td><td>$ 120,067</td><td>$ 72,880</td></tr>"
        "<tr><td>Diluted earnings per share</td><td>6.11</td><td>4.02</td></tr>"
        "<tr><td>Operating margin</td><td>31.2 %</td><td>29.8 %</td></tr>"
        "</tbody></table>"
    )


def _layout_tables() -> str:
    # Layout: one row; and a single non-empty column.
    return (
        '<table><tr><td>Signature block</td><td>/s/ Jane Example, Chief Executive Officer</td></tr></table>'
        '<table><tr><td>Exhibit index note one</td><td></td></tr><tr><td>Exhibit index note two</td><td></td></tr>'
        '<tr><td>Exhibit index note three</td><td></td></tr></table>'
    )


def _oversize_table(rows: int = 170) -> str:
    out = ["<div><p>Schedule of property, plant and equipment by facility (in thousands)</p></div>",
           "<table><tr><th>Facility</th><th>Region</th><th>Gross cost</th><th>Accumulated depreciation</th>"
           "<th>Net book value</th></tr>"]
    for i in range(rows):
        out.append(f"<tr><td>Facility number {i:03d} {_WORDS[i % len(_WORDS)]}</td><td>Region {i % 7}</td>"
                   f"<td>{1000 + i * 37:,}</td><td>({200 + i * 11:,})</td><td>{800 + i * 26:,}</td></tr>")
    out.append("</table>")
    return "".join(out)


def _toc_table(items: list[tuple[str, str]]) -> str:
    rows = "".join(f'<tr><td><a href="#i{n}">{k}</a></td><td>{t}</td><td>{p}</td></tr>'
                   for p, (k, t) in enumerate(items, start=3) for n in [p])
    return f'<div><p>TABLE OF CONTENTS</p></div><table>{rows}</table>'


def _doc(body: list[str]) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><head><title>exmp document</title>'
        "<style>p{font-family:Times}</style><script>window.ignored = true;</script></head>\n<body>"
        + "\n".join(body) + "\n</body></html>\n"
    )


def make_10k() -> str:
    seed = iter(range(1000))
    b: list[str] = [_ix_header("2026", "FY"), _cover("10-K", "September 26, 2026")]
    b.append(_toc_table([
        ("Part I", ""), ("Item 1.", "Business"), ("Item 1A.", "Risk Factors"), ("Item 2.", "Properties"),
        ("Item 3.", "Legal Proceedings"), ("Part II", ""), ("Item 5.", "Market for Registrant's Common Equity"),
        ("Item 7.", "Management's Discussion and Analysis"), ("Item 7A.", "Quantitative and Qualitative Disclosures"),
        ("Item 8.", "Financial Statements"), ("Part III", ""), ("Item 10.", "Directors"), ("Part IV", ""),
        ("Item 15.", "Exhibits"),
    ]))
    b.append(_page_break(2, "10-K"))
    b.append(_heading("PART I"))
    b.append(_heading("Item 1.    Business"))
    b.append(f"<div><div><div><p>{para(next(seed))}</p></div></div></div>")
    b.append(_p(para(next(seed)) + " For segment results, see Item 7 of this report."))
    b.append(_p("The Company\u2019s fiscal year\u00a0ends on the last Saturday of September."))
    b.append('<div style="display: none"><p>Hidden duplicate text that must never be emitted.</p></div>')
    b.append(_heading("Item\u00a01A.\u00a0\u00a0\u00a0\u00a0Risk Factors"))
    for _ in range(3):
        b.append(_p(para(next(seed), 6)))
    b.append(_page_break(5, "10-K"))
    b.append(_heading("Item 2.    Properties"))
    b.append(_p(para(next(seed))))
    b.append(_heading("Item 3.    Legal Proceedings"))
    b.append(_p(para(next(seed))))
    b.append(_heading("PART II"))
    b.append(_heading("Item 5.    Market for Registrant\u2019s Common Equity"))
    b.append(_p(para(next(seed))))
    b.append(_heading("Item 7.    Management\u2019s Discussion and Analysis of Financial Condition"))
    for _ in range(2):
        b.append(_p(para(next(seed), 5)))
    b.append(_segment_table())
    b.append(_p(para(next(seed))))
    b.append(_heading("Item 7A.    Quantitative and Qualitative Disclosures About Market Risk"))
    b.append(_p(para(next(seed))))
    b.append(_page_break(23, "10-K"))
    b.append(_heading("Item 8.    Financial Statements and Supplementary Data"))
    b.append(_income_table())
    b.append(_p(para(next(seed))))
    b.append(_oversize_table())
    b.append(_heading("PART III"))
    b.append(_heading("Item 10.    Directors, Executive Officers and Corporate Governance"))
    b.append(_p(para(next(seed))))
    b.append(_heading("PART IV"))
    b.append(_heading("Item 15.    Exhibit and Financial Statement Schedules"))
    b.append(_p(para(next(seed))))
    b.append(_layout_tables())
    return _doc(b)


def make_10q() -> str:
    seed = iter(range(500, 1000))
    b: list[str] = [_ix_header("2027", "Q1"), _cover("10-Q", "September 30, 2026")]
    b.append(_p("INDEX"))
    for line in ("Part I \u2014 Financial Information", "Item 1. Financial Statements",
                 "Item 2. Management\u2019s Discussion and Analysis", "Item 3. Market Risk",
                 "Item 4. Controls and Procedures", "Part II \u2014 Other Information", "Item 1. Legal Proceedings",
                 "Item 1A. Risk Factors", "Item 2. Unregistered Sales of Equity Securities", "Item 6. Exhibits"):
        b.append(_p(line))
    b.append(_page_break(2, "10-Q"))
    b.append(_heading("PART I \u2014 FINANCIAL INFORMATION"))
    b.append(_heading("Item 1. Financial Statements"))
    b.append(_income_table())
    b.append(_p(para(next(seed))))
    b.append(_heading("Item 2. Management\u2019s Discussion and Analysis of Financial Condition"))
    for _ in range(2):
        b.append(_p(para(next(seed), 5)))
    b.append(_segment_table())
    b.append(_heading("Item 3. Quantitative and Qualitative Disclosures About Market Risk"))
    b.append(_p(para(next(seed))))
    b.append(_heading("Item 4. Controls and Procedures"))
    b.append(_p(para(next(seed))))
    b.append(_heading("PART II \u2014 OTHER INFORMATION"))
    b.append(_heading("Item 1. Legal Proceedings"))
    b.append(_p(para(next(seed)) + " See Item 1A of this report for related risks."))
    b.append(_heading("Item 1A. Risk Factors"))
    b.append(_p(para(next(seed), 6)))
    b.append(_heading("Item 2. Unregistered Sales of Equity Securities and Use of Proceeds"))
    b.append(_p(para(next(seed))))
    b.append(_heading("Item 6. Exhibits"))
    b.append(_p(para(next(seed))))
    b.append(_layout_tables())
    return _doc(b)


if __name__ == "__main__":
    for name, text in (("sec_like_10k.html", make_10k()), ("sec_like_10q.html", make_10q())):
        (HERE / name).write_bytes(text.encode("utf-8"))
        print(name, len(text.encode("utf-8")), "bytes")
