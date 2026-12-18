"""Offline chunker check, version 0 (ingestion-v2 spec req 52; plan S3-4).

``python -m evals.check_chunker --chunker v2 --cache evals/golden/cache --golden evals/golden/v1.jsonl``
reads the cached filings as local files (no database, embedding or network) and reports
per filing: the table invariant (req 14), ``normalise(v2 table) == normalise(v1's
table.get_text(" ", strip=True))``, on every visible top-level table, and that the
parser's table blocks are exactly those tables; the hidden content v2 drops (req 12);
the sections (reqs 19-22: count against the proposed sanity range, keys, duplicate and
fallback warnings; the range is unverified and reported, not enforced); the dei facts
(req 18) against ``corpus.json`` and, for fiscal year and period,
``fiscal_confirmed.json`` (``{"<document>": {"fiscal_year": 2027, "fiscal_period": "Q1"}}``,
else "unconfirmed"). ``--golden`` feeds the S5-4 quote check. Exit 1 on an invariant
failure; 2 on a missing input, a SHA-256 that differs from ``corpus.json`` or a malformed
confirmed file. Fact mismatches are reported, not an exit 1 (req 52).
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import tiktoken
from bs4 import BeautifulSoup

from app.ingestion.v2 import html_blocks
from app.ingestion.v2.facts import FACT_NAMES, extract_facts
from app.ingestion.v2.sections import detect_sections, find_headings
from evals.common import EXIT_FAILURE, EXIT_OK, fail
from evals.metrics import normalise

GOLDEN = Path("evals/golden")
SECTION_RANGE = {"10-K": (8, 25), "10-Q": (4, 12)}  # proposed, unverified: reported only (plan S4-3)


def section_report(blocks, form: str, count_tokens) -> dict[str, Any]:
    warnings: list[str] = []
    count = count_tokens or (lambda t: len(t.split()))
    sections = detect_sections(blocks, form=form, count_tokens=count, warnings=warnings)
    keys = [s.key for s in sections if s.key]
    tokens = [count(b.text) for b in blocks]
    unsectioned = sum(sum(tokens[s.start:s.end]) for s in sections if s.key is None) / max(sum(tokens), 1)
    low, high = SECTION_RANGE.get(form, (0, 10**6))
    failed = "section_detection_failed" in warnings
    return {"count": len(keys), "keys": keys, "warnings": warnings, "in_range": low <= len(keys) <= high,
            "range": f"{low}-{high}", "unsectioned": unsectioned,
            "candidates": [h.text for h in find_headings(blocks)[:5]] if failed else []}


def load_corpus(corpus: Path, cache: Path) -> list[tuple[dict[str, Any], Path]]:
    """Corpus entries with their verified cache files (``{accession}_{primary_document}``)."""
    if not corpus.is_file():
        fail(f"corpus file not found: {corpus}")
    if not cache.is_dir():
        fail(f"cache directory not found: {cache} (copy the gitignored cache first)")
    out = []
    for entry in json.loads(corpus.read_text(encoding="utf-8")):
        path = cache / f"{entry['accession']}_{entry['primary_document']}"
        if not path.is_file():
            fail(f"cached filing missing: {path} ({entry['document']})")
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            fail(f"SHA-256 of {path} differs from corpus.json ({entry['document']})")
        out.append((entry, path))
    return out


def load_confirmed(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError) as exc:
        fail(f"{path} unreadable: {exc}")
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        fail(f"{path} must map each document name to {{fiscal_year, fiscal_period}}")
    return data


def hidden_stats(soup: BeautifulSoup) -> dict[str, int]:
    """What ``drop_hidden`` is about to remove (call before it)."""
    display_none = soup.find_all(style=html_blocks._DISPLAY_NONE)
    dn_ids = {id(h) for h in display_none}
    hidden = list({id(h): h for h in soup.find_all(html_blocks.HIDDEN_TAGS) + display_none}.values())
    hidden_ids = {id(h) for h in hidden}
    outer = [h for h in hidden if not any(id(p) in hidden_ids for p in h.parents)]
    outer_dn = [h for h in outer if id(h) in dn_ids]
    chars = sum(len(html_blocks.collapse(" ".join(
        s for s in h.find_all(string=True) if s.find_parent("ix:header") is None))) for h in outer_dn)
    return {"ix_header": len(soup.find_all("ix:header")), "display_none": len(display_none),
            "display_none_chars": chars,
            "tables_hidden": sum(len(h.find_all("table")) + (h.name == "table") for h in outer),
            "hidden_in_tables": sum(1 for h in display_none if h.find_parent("table") is not None)}


def _first_diff(a: str, b: str) -> str:
    i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return f"at char {i}: v2 {a[max(0, i - 20):i + 40]!r} vs v1 {b[max(0, i - 20):i + 40]!r}"


def check_tables(soup: BeautifulSoup) -> tuple[list[str], list[dict[str, Any]]]:
    """The invariant on every visible top-level table; returns data-table texts and per-table results."""
    root = soup.body or soup
    data, results = [], []
    for t in root.find_all("table"):
        rows = html_blocks.table_rows(t)[0] if t.find_parent("table") is None else None
        if not rows:
            continue  # a nested table (folded into its cell) or an empty one (no block)
        v1, layout = t.get_text(" ", strip=True), html_blocks.is_layout_table(rows)
        if layout:  # req 17: emitted as a text block
            v2 = html_blocks.collapse(" ".join(html_blocks._strings(t)))
        else:
            v2 = html_blocks.serialise_rows(tuple(tuple(html_blocks.merge_fillers(r)) for r in rows))
            data.append(v2)
        a, b = normalise(v2), normalise(v1)
        results.append({"index": len(results), "rows": len(rows), "layout": layout, "ok": a == b,
                        "diff": None if a == b else _first_diff(a, b)})
    return data, results


def fact_report(soup: BeautifulSoup, facts, entry: dict[str, Any], confirmed: dict[str, Any] | None):
    present = {e.get("name") for e in soup.find_all("ix:nonnumeric")} & set(FACT_NAMES)
    absent = sorted(set(FACT_NAMES) - present)
    unparsable = sorted(n for n in present if getattr(facts, FACT_NAMES[n]) is None)
    expected = (("document_type", entry["form"]), ("trading_symbol", entry["ticker"]),
                ("period_end", date.fromisoformat(entry["period_of_report"])))
    mismatches = [f"{k} {getattr(facts, k)} != corpus.json {want}" for k, want in expected
                  if getattr(facts, k) is not None and getattr(facts, k) != want]
    if confirmed is None:
        fiscal = "unconfirmed"
    else:
        bad = [f"{k} {getattr(facts, k)} != confirmed {confirmed.get(k)}"
               for k in ("fiscal_year", "fiscal_period") if getattr(facts, k) != confirmed.get(k)]
        mismatches += bad
        fiscal = "MISMATCH" if bad else "confirmed"
    return absent, unparsable, mismatches, fiscal


def check_filing(entry: dict[str, Any], path: Path, confirmed: dict[str, Any] | None,
                 count_tokens=None) -> dict[str, Any]:
    raw = path.read_bytes()
    parsed = html_blocks.parse_html(raw).blocks
    blocks = Counter(b.text for b in parsed if b.kind == "table")
    sections = section_report(parsed, entry["form"], count_tokens)
    del parsed
    soup = BeautifulSoup(html_blocks.decode(raw), "html.parser")
    facts = extract_facts(soup)
    absent, unparsable, mismatches, fiscal = fact_report(soup, facts, entry, confirmed)
    hidden = hidden_stats(soup)
    html_blocks.drop_hidden(soup)
    data, tables = check_tables(soup)
    soup.decompose()
    del soup, raw
    gc.collect()  # one filing's tree at a time (memory)
    failures = [f"table {t['index']} ({t['rows']} rows): {t['diff']}" for t in tables if not t["ok"]]
    if Counter(data) != blocks:
        failures.append(f"parser table blocks ({sum(blocks.values())}) differ from the checked tables ({len(data)})")
    return {"document": entry["document"], "facts": facts, "hidden": hidden, "tables": tables, "sections": sections,
            "failures": failures, "absent": absent, "unparsable": unparsable,
            "mismatches": mismatches, "fiscal": fiscal, "section_warnings": sections["warnings"],
            "out_of_range": [] if sections["in_range"] else [f"{sections['count']} not in {sections['range']}"]}


def print_filing(r: dict[str, Any], *, per_table: bool) -> None:
    t, h, f = r["tables"], r["hidden"], r["facts"]
    n_layout = sum(x["layout"] for x in t)
    print(f"{r['document']}: tables {len(t)} (data {len(t) - n_layout}, layout {n_layout}), "
          f"invariant failures {len(r['failures'])}")
    print(f"  hidden: ix:header {h['ix_header']}, display:none {h['display_none']} "
          f"({h['display_none_chars']} chars outside ix:header), tables in hidden {h['tables_hidden']}, "
          f"hidden in tables {h['hidden_in_tables']}")
    print(f"  facts: type={f.document_type} period_end={f.period_end} fiscal_year={f.fiscal_year} "
          f"fiscal_period={f.fiscal_period} symbol={f.trading_symbol}; fiscal {r['fiscal']}")
    s = r["sections"]
    print(f"  sections: {s['count']} ({'in' if s['in_range'] else 'OUTSIDE'} proposed range {s['range']}; "
          f"unsectioned {s['unsectioned']:.1%} of tokens): "
          f"{', '.join(s['keys']) or '-'}")
    for w in s["warnings"]:
        print(f"    warning {w}")
    if s["candidates"]:
        print(f"    first heading candidates: {s['candidates']}")
    for x in t if per_table else ():
        print(f"    table {x['index']:>4} rows {x['rows']:>4} {'layout' if x['layout'] else 'data  '} "
              f"{'ok' if x['ok'] else 'FAIL'}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m evals.check_chunker", description=__doc__.split("\n", 1)[0])
    p.add_argument("--chunker", choices=("v2",), default="v2", help="chunker under test (version 0: v2 only)")
    p.add_argument("--cache", type=Path, default=GOLDEN / "cache")
    p.add_argument("--corpus", type=Path, default=GOLDEN / "corpus.json")
    p.add_argument("--confirmed", type=Path, default=GOLDEN / "fiscal_confirmed.json")
    p.add_argument("--golden", type=Path, default=GOLDEN / "v1.jsonl", help="read by the S5-4 quote check")
    p.add_argument("--tables", action="store_true", help="print one line per table")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    filings = load_corpus(args.corpus, args.cache)
    confirmed = load_confirmed(args.confirmed)
    results = []
    enc = tiktoken.get_encoding("cl100k_base")  # ingestion's counter; read from the local cache
    count = lambda text: len(enc.encode(text, disallowed_special=()))  # noqa: E731
    for entry, path in filings:
        results.append(check_filing(entry, path, confirmed.get(entry["document"]), count))
        print_filing(results[-1], per_table=args.tables)
    for title, key in (("invariant failures", "failures"), ("fact mismatches", "mismatches"),
                       ("absent dei names", "absent"), ("unparsable dei values", "unparsable"),
                       ("section warnings", "section_warnings"), ("sections outside range", "out_of_range")):
        items = [f"{r['document']}: {x}" for r in results for x in r[key]]
        print(f"{title}: {len(items)}")
        for item in items:
            print(f"  {item}")
    n_fail = sum(len(r["failures"]) for r in results)
    print(f"check_chunker v0: {len(results)} filings, {sum(len(r['tables']) for r in results)} tables, "
          f"{n_fail} invariant failure(s)")
    return EXIT_FAILURE if n_fail else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
