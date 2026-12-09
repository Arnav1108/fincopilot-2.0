from __future__ import annotations

import httpx
import structlog

from app.config import settings
from app.tools.base import ToolNotFoundError, ToolUpstreamError

logger = structlog.get_logger(__name__)

_CIK_CACHE: dict[str, str] = {}

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"


def edgar_user_agent() -> str:
    email = settings.SEC_EDGAR_CONTACT_EMAIL or "fincopilot@example.com"
    return f"FinCopilot Research Tool {email}"


async def get_cik(ticker: str, client: httpx.AsyncClient) -> str:
    if ticker in _CIK_CACHE:
        return _CIK_CACHE[ticker]

    resp = await client.get(TICKERS_URL)
    resp.raise_for_status()
    data = resp.json()

    lookup = {
        v["ticker"].upper(): str(v["cik_str"]).zfill(10)
        for v in data.values()
    }
    _CIK_CACHE.update(lookup)

    if ticker not in _CIK_CACHE:
        raise ToolNotFoundError(f"Ticker {ticker!r} not found in SEC EDGAR")

    return _CIK_CACHE[ticker]


_PRIMARY_FORMS = ("10-K", "10-Q")


def _format_files(index_data: dict) -> list[dict]:
    """``filingDocs.format-files.files[]`` of the current EDGAR index shape.

    An entry may be wrapped as ``{"file": {...}}``, as the sibling ``data-files``
    entries are; both forms are accepted.
    """
    files = ((index_data.get("filingDocs") or {}).get("format-files") or {}).get("files") or []
    out = []
    for entry in files:
        if isinstance(entry, dict):
            inner = entry.get("file")
            out.append(inner if isinstance(inner, dict) else entry)
    return out


def find_primary_document(index_data: dict, cik: int, accession: str) -> str:
    """URL of a filing's primary document, from its ``{accession}-index.json``.

    EDGAR now serves ``filingInfo`` plus ``filingDocs.format-files.files[]`` (seen
    December 2026). The primary document is the file whose ``type`` equals the filing's
    form (``filingInfo.type``, or 10-K/10-Q when that is absent). The earlier
    ``directory.item[]`` shape is kept as a fallback.
    """
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}"

    form = (index_data.get("filingInfo") or {}).get("type")
    forms = (form,) if form else _PRIMARY_FORMS
    for doc in _format_files(index_data):
        name = doc.get("doc") or ""
        if doc.get("type") in forms and name:
            return f"{base}/{name}"

    documents = (index_data.get("directory") or {}).get("item") or []
    for doc in documents:
        name = doc.get("name", "")
        doc_type = doc.get("type", "")
        if doc_type in _PRIMARY_FORMS and name.endswith(".htm"):
            return f"{base}/{name}"

    for doc in documents:
        name = doc.get("name", "")
        if name.endswith(".htm") and not name.startswith("R"):
            return f"{base}/{name}"

    raise ToolUpstreamError(
        f"Could not find primary document in filing index for accession {accession} "
        f"(tried filingDocs.format-files type {'/'.join(forms)} and directory.item)"
    )
