"""Pin, download and seed the EDGAR eval corpus (spec reqs 9-22, 79a).

Subcommands (run from ``backend/``):

- ``python -m evals.seed_corpus resolve [--write]`` picks each ticker's latest 10-K
  and 10-Q from EDGAR and prints (or writes) ``evals/golden/corpus.json``.
- ``python -m evals.seed_corpus seed [--reset] [--smoke]`` downloads, verifies and
  ingests the pinned corpus into the eval user's conversation.

Only ``app.config`` may be imported at module level; everything else under ``app``
is imported after ``bootstrap()`` (spec req 3).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from evals.common import EXIT_FAILURE, EXIT_OK, bootstrap, fail

# ── Corpus definition (spec req 9) ─────────────────────────────────────────

# Fixed ticker list with SEC CIKs; ``resolve`` cross-checks each against the
# ``tickers`` field of the EDGAR submissions JSON.
TICKER_CIKS: dict[str, int] = {
    "AAPL": 320193,
    "MSFT": 789019,
    "NVDA": 1045810,
    "JPM": 19617,
    "XOM": 34088,
}
FORMS = ("10-K", "10-Q")

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession_nodash}"

CORPUS_ENTRY_KEYS = (
    "ticker",
    "cik",
    "form",
    "accession",
    "period_of_report",
    "filing_date",
    "primary_document",
    "sha256",
    "document",
)


def accession_nodash(accession: str) -> str:
    return accession.replace("-", "")


def index_url(entry: dict[str, Any]) -> str:
    """The filing index JSON URL (spec req 11; same pattern as ``sec_filing.py``)."""
    base = ARCHIVES_URL.format(cik=entry["cik"], accession_nodash=accession_nodash(entry["accession"]))
    return f"{base}/{entry['accession']}-index.json"


def primary_document_url(entry: dict[str, Any]) -> str:
    base = ARCHIVES_URL.format(cik=entry["cik"], accession_nodash=accession_nodash(entry["accession"]))
    return f"{base}/{entry['primary_document']}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── EDGAR client (spec req 12; edge case "EDGAR returns 403 or 429") ───────

class EdgarClient:
    """Sequential EDGAR fetches, at least 0.2 s apart, with 403/429 back-off.

    A 403 or 429 is retried after 2, 4 and 8 s. If the fourth attempt still gets
    one, or any request fails otherwise, the process exits 1 naming the URL and
    the status. ``sleep`` and ``clock`` are injectable for tests.
    """

    MIN_INTERVAL_S = 0.2
    RETRY_DELAYS_S = (2, 4, 8)
    RETRY_STATUSES = frozenset({403, 429})
    TIMEOUT_S = 30.0

    def __init__(
        self,
        *,
        user_agent: str | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if user_agent is None:
            # Import app.tools first: importing app.services.sec_edgar on its own hits
            # the existing cycle sec_edgar -> app.tools -> document_finder -> sec_edgar.
            import app.tools  # noqa: F401
            from app.services.sec_edgar import edgar_user_agent

            user_agent = edgar_user_agent()
        self._http = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=self.TIMEOUT_S,
            transport=transport,
            follow_redirects=True,
        )
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.requests: list[str] = []

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> EdgarClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _space(self) -> None:
        if self._last_request is not None:
            wait = self.MIN_INTERVAL_S - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def get(self, url: str) -> httpx.Response:
        for attempt in range(len(self.RETRY_DELAYS_S) + 1):
            self._space()
            self.requests.append(url)
            try:
                resp = self._http.get(url)
            except httpx.HTTPError as exc:
                fail(f"EDGAR request failed: {url}: {type(exc).__name__}: {exc}", EXIT_FAILURE)
            if resp.status_code in self.RETRY_STATUSES and attempt < len(self.RETRY_DELAYS_S):
                self._sleep(self.RETRY_DELAYS_S[attempt])
                continue
            if resp.status_code != 200:
                fail(f"EDGAR request failed: {url} returned HTTP {resp.status_code}", EXIT_FAILURE)
            return resp
        raise AssertionError("unreachable")  # pragma: no cover

    def get_json(self, url: str) -> Any:
        resp = self.get(url)
        try:
            return resp.json()
        except ValueError as exc:
            fail(f"EDGAR returned invalid JSON: {url}: {exc}", EXIT_FAILURE)

    def get_bytes(self, url: str) -> bytes:
        return self.get(url).content


# ── resolve (spec reqs 9, 10) ──────────────────────────────────────────────

def _pick_filing(recent: dict[str, list], form: str) -> int | None:
    """Index of the first ``form`` filing in ``filings.recent`` array order."""
    return next((i for i, f in enumerate(recent.get("form", [])) if f == form), None)


def resolve_corpus(client: EdgarClient, tickers: dict[str, int] = TICKER_CIKS) -> list[dict[str, Any]]:
    """Build the corpus entries: per ticker, the first 10-K and first 10-Q in
    ``filings.recent`` (most recent first), each pinned by accession and SHA-256.

    Downloads each primary document to hash it. Exits 1 when a ticker has no such
    filing or the submissions JSON does not belong to the expected ticker.
    """
    entries: list[dict[str, Any]] = []
    for ticker, cik in tickers.items():
        submissions = client.get_json(SUBMISSIONS_URL.format(cik=cik))
        # EDGAR can leave ``tickers`` empty (XOM's is), so only a non-empty list that
        # lacks the ticker counts as a mismatch.
        listed = submissions.get("tickers")
        if listed and ticker not in listed:
            fail(f"EDGAR CIK {cik} lists tickers {listed}, expected {ticker}", EXIT_FAILURE)
        recent = submissions.get("filings", {}).get("recent", {})
        for form in FORMS:
            i = _pick_filing(recent, form)
            if i is None:
                fail(f"no {form} in EDGAR filings.recent for {ticker} (CIK {cik})", EXIT_FAILURE)
            try:
                accession = recent["accessionNumber"][i]
                period = recent["reportDate"][i]
                filing_date = recent["filingDate"][i]
                primary = recent["primaryDocument"][i]
            except (KeyError, IndexError) as exc:
                fail(f"EDGAR submissions for {ticker} lack field {exc} at index {i}", EXIT_FAILURE)
            if not (accession and period and filing_date and primary):
                fail(f"EDGAR {form} for {ticker} ({accession}) has an empty field", EXIT_FAILURE)
            entry: dict[str, Any] = {
                "ticker": ticker,
                "cik": cik,
                "form": form,
                "accession": accession,
                "period_of_report": period,
                "filing_date": filing_date,
                "primary_document": primary,
            }
            entry["sha256"] = sha256_bytes(client.get_bytes(primary_document_url(entry)))
            entry["document"] = f"{ticker}_{form}_{period}.htm"
            entries.append({key: entry[key] for key in CORPUS_ENTRY_KEYS})
    return entries


# ── CLI ────────────────────────────────────────────────────────────────────

CORPUS_PATH = Path("evals/golden/corpus.json")


def _require_contact_email() -> None:
    """Exit 2 before any EDGAR request when the SEC contact email is unset (spec req 12)."""
    from app.config import settings

    if not settings.SEC_EDGAR_CONTACT_EMAIL:
        fail("SEC_EDGAR_CONTACT_EMAIL is not set in backend/.env; EDGAR requires a contact address")


def _print_summary(entries: list[dict[str, Any]]) -> None:
    print(f"{'ticker':<6} {'form':<5} {'period':<10} {'filed':<10} accession", file=sys.stderr)
    for e in entries:
        print(
            f"{e['ticker']:<6} {e['form']:<5} {e['period_of_report']:<10} {e['filing_date']:<10} {e['accession']}",
            file=sys.stderr,
        )


def cmd_resolve(args: argparse.Namespace) -> int:
    _require_contact_email()
    with EdgarClient() as client:
        entries = resolve_corpus(client)
    text = json.dumps(entries, indent=2) + "\n"
    if args.write:
        CORPUS_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {len(entries)} entries to {CORPUS_PATH}", file=sys.stderr)
    else:
        print(text, end="")
    _print_summary(entries)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.seed_corpus", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    resolve = sub.add_parser("resolve", help="pick each ticker's latest 10-K and 10-Q from EDGAR")
    resolve.add_argument("--write", action="store_true", help=f"overwrite {CORPUS_PATH} (default: print only)")
    resolve.set_defaults(func=cmd_resolve)
    return parser


def main(argv: list[str] | None = None) -> int:
    bootstrap()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
