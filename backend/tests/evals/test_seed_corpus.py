"""Tests for evals.seed_corpus (plan X2; spec tests 14-19a). EDGAR is mocked with
httpx.MockTransport; no network."""
import json

import httpx
import pytest

from evals import seed_corpus
from evals.seed_corpus import EdgarClient

UA = "FinCopilot Research Tool test@example.invalid"


class FakeClock:
    """A monotonic clock that only moves when the code under test sleeps."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def __call__(self):
        return self.now


def _client(handler, clock=None):
    clock = clock or FakeClock()
    return EdgarClient(
        user_agent=UA,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock,
    ), clock


def _submissions(ticker, rows):
    """Submissions JSON with ``filings.recent`` built from (form, accession, report, filed, primary) rows."""
    return {
        "tickers": [ticker],
        "filings": {
            "recent": {
                "form": [r[0] for r in rows],
                "accessionNumber": [r[1] for r in rows],
                "reportDate": [r[2] for r in rows],
                "filingDate": [r[3] for r in rows],
                "primaryDocument": [r[4] for r in rows],
            }
        },
    }


# ── EdgarClient: spacing, user agent, retries ──────────────────────────────

def test_requests_carry_user_agent_and_are_spaced():
    seen = []

    def handler(request):
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, json={"ok": True})

    client, clock = _client(handler)
    for _ in range(3):
        assert client.get_json("https://data.sec.gov/x.json") == {"ok": True}
    assert seen == [UA] * 3
    # The first request goes immediately; each later one waits out the 0.2 s gap.
    assert clock.sleeps == [pytest.approx(0.2), pytest.approx(0.2)]


def test_no_extra_wait_when_requests_are_already_far_apart():
    clock = FakeClock()

    def handler(request):
        clock.now += 1.0  # each request itself takes 1 s
        return httpx.Response(200, content=b"x")

    client, _ = _client(handler, clock)
    client.get_bytes("https://www.sec.gov/a")
    client.get_bytes("https://www.sec.gov/b")
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [403, 429])
def test_retry_schedule_then_success(status):
    responses = iter([status, status, status, 200])

    def handler(request):
        return httpx.Response(next(responses), content=b"body")

    client, clock = _client(handler)
    assert client.get_bytes("https://www.sec.gov/doc.htm") == b"body"
    backoffs = [s for s in clock.sleeps if s >= 1]
    assert backoffs == [2, 4, 8]
    assert len(client.requests) == 4


@pytest.mark.parametrize("status", [403, 429])
def test_exhausted_retries_exit_1_naming_url_and_status(status, capsys):
    def handler(request):
        return httpx.Response(status)

    client, clock = _client(handler)
    url = "https://www.sec.gov/Archives/edgar/data/1/2/doc.htm"
    with pytest.raises(SystemExit) as exc:
        client.get(url)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert url in err and str(status) in err
    assert [s for s in clock.sleeps if s >= 1] == [2, 4, 8]
    assert len(client.requests) == 4


def test_other_http_error_exits_1_without_retry(capsys):
    client, clock = _client(lambda request: httpx.Response(404))
    with pytest.raises(SystemExit) as exc:
        client.get("https://www.sec.gov/missing")
    assert exc.value.code == 1
    assert "404" in capsys.readouterr().err
    assert len(client.requests) == 1


def test_transport_error_exits_1(capsys):
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    client, _ = _client(handler)
    with pytest.raises(SystemExit) as exc:
        client.get("https://www.sec.gov/down")
    assert exc.value.code == 1
    assert "https://www.sec.gov/down" in capsys.readouterr().err


# ── resolve_corpus ─────────────────────────────────────────────────────────

ROWS = {
    "AAPL": [
        ("8-K", "0000320193-25-000001", "2025-01-30", "2025-01-30", "aapl-8k.htm"),
        ("10-Q", "0000320193-25-000008", "2024-12-28", "2025-01-31", "aapl-20241228.htm"),
        ("10-K/A", "0000320193-24-000200", "2024-09-28", "2024-12-01", "aapl-10ka.htm"),
        ("10-K", "0000320193-24-000123", "2024-09-28", "2024-11-01", "aapl-20240928.htm"),
        ("10-Q", "0000320193-24-000081", "2024-06-29", "2024-08-02", "aapl-20240629.htm"),
        ("10-K", "0000320193-23-000106", "2023-09-30", "2023-11-03", "aapl-20230930.htm"),
    ],
    "MSFT": [
        ("10-K", "0000950170-24-087843", "2024-06-30", "2024-07-30", "msft-10k_20240630.htm"),
        ("10-Q", "0000950170-24-118967", "2024-09-30", "2024-10-30", "msft-10q_20240930.htm"),
    ],
}
CIKS = {"AAPL": 320193, "MSFT": 789019}


def _edgar_handler(rows_by_ticker, ciks, tickers_field=None):
    by_cik = {cik: t for t, cik in ciks.items()}

    def handler(request):
        url = str(request.url)
        if url.startswith("https://data.sec.gov/submissions/CIK"):
            cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
            ticker = by_cik[cik]
            data = _submissions(ticker, rows_by_ticker[ticker])
            if tickers_field is not None:
                data["tickers"] = tickers_field
            return httpx.Response(200, json=data)
        if url.endswith(".htm"):
            return httpx.Response(200, content=f"<html>{url.rsplit('/', 1)[1]}</html>".encode())
        return httpx.Response(404)

    return handler


def test_resolve_picks_first_10k_and_10q_in_array_order():
    client, _ = _client(_edgar_handler(ROWS, CIKS))
    entries = seed_corpus.resolve_corpus(client, CIKS)
    assert [(e["ticker"], e["form"]) for e in entries] == [
        ("AAPL", "10-K"), ("AAPL", "10-Q"), ("MSFT", "10-K"), ("MSFT", "10-Q"),
    ]
    aapl_k, aapl_q = entries[0], entries[1]
    # 10-K/A is skipped; the first exact 10-K wins over the older one.
    assert aapl_k["accession"] == "0000320193-24-000123"
    assert aapl_k["primary_document"] == "aapl-20240928.htm"
    assert aapl_q["accession"] == "0000320193-25-000008"
    assert aapl_k == {
        "ticker": "AAPL",
        "cik": 320193,
        "form": "10-K",
        "accession": "0000320193-24-000123",
        "period_of_report": "2024-09-28",
        "filing_date": "2024-11-01",
        "primary_document": "aapl-20240928.htm",
        "sha256": seed_corpus.sha256_bytes(b"<html>aapl-20240928.htm</html>"),
        "document": "AAPL_10-K_2024-09-28.htm",
    }
    assert list(aapl_k) == list(seed_corpus.CORPUS_ENTRY_KEYS)
    json.dumps(entries)


def test_resolve_downloads_primary_document_by_accession_path():
    client, _ = _client(_edgar_handler(ROWS, CIKS))
    seed_corpus.resolve_corpus(client, {"AAPL": 320193})
    assert client.requests == [
        "https://data.sec.gov/submissions/CIK0000320193.json",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm",
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000008/aapl-20241228.htm",
    ]


def test_resolve_exits_1_when_form_missing(capsys):
    rows = {"MSFT": [r for r in ROWS["MSFT"] if r[0] != "10-Q"]}
    client, _ = _client(_edgar_handler(rows, {"MSFT": 789019}))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.resolve_corpus(client, {"MSFT": 789019})
    assert exc.value.code == 1
    assert "10-Q" in capsys.readouterr().err


def test_resolve_exits_1_on_ticker_mismatch():
    client, _ = _client(_edgar_handler(ROWS, CIKS, tickers_field=["OTHER"]))
    with pytest.raises(SystemExit) as exc:
        seed_corpus.resolve_corpus(client, {"AAPL": 320193})
    assert exc.value.code == 1


def test_url_helpers():
    entry = {"cik": 320193, "accession": "0000320193-24-000123", "primary_document": "aapl-20240928.htm"}
    assert seed_corpus.index_url(entry) == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/0000320193-24-000123-index.json"
    )
    assert seed_corpus.primary_document_url(entry) == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
    )
