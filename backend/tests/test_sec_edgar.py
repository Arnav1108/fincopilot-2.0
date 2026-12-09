"""Tests for ``find_primary_document`` over both EDGAR filing-index shapes (plan A20).

The new-shape fixtures are trimmed copies of the real ``{accession}-index.json``
responses for Apple's 10-K (0000320193-26-000026) and 10-Q (0000320193-26-000020),
captured 2026-12-09. The old shape mirrors ``directory.item[]``, which EDGAR no longer
serves for these URLs. No live calls.
"""
import copy

import pytest

import app.tools  # noqa: F401 - must precede sec_edgar (circular import, plan A18)
from app.services.sec_edgar import find_primary_document
from app.tools.base import ToolUpstreamError

CIK = 320193
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/320193"


def _new_shape(accno, form, primary, period, exhibits):
    """Trimmed ``-index.json`` in the current shape: filingInfo + filingDocs."""
    nodash = accno.replace("-", "")
    href = f"https://www.sec.gov/Archives/edgar/data/0000320193/{nodash}"
    return {
        "title": f"EDGAR Filing Detail for {accno}",
        "updated": "2026-12-06T23:33:44.812Z",
        "href": f"https://www.sec.gov/archives/edgar/data/320193/{nodash}/{accno}-index.json",
        "filingInfo": {"type": form, "period": period, "withdrawn-flag": "N", "accno": accno},
        "filingDocs": {
            "data-files": {"files": [
                {"file": {"seq": 13, "type": "EX-101.SCH", "doc": f"aapl-{period.replace('-', '')}.xsd",
                          "doc-href": f"{href}/aapl-{period.replace('-', '')}.xsd", "size": 63153,
                          "desc": "XBRL TAXONOMY EXTENSION SCHEMA DOCUMENT"}},
            ]},
            "format-files": {"files": [
                {"seq": 1, "type": form, "doc": primary, "doc-href": f"https://www.sec.gov/ix?doc=/{href[20:]}/{primary}",
                 "size": 1650003, "desc": form},
                *({"seq": i + 2, "type": t, "doc": d, "doc-href": f"{href}/{d}", "size": 10000, "desc": t}
                  for i, (t, d) in enumerate(exhibits)),
                {"seq": 18, "type": "GRAPHIC", "doc": f"aapl-{period.replace('-', '')}_g1.jpg",
                 "doc-href": f"{href}/aapl-{period.replace('-', '')}_g1.jpg", "size": 10963},
                {"doc-href": f"{href}/{accno}.txt", "doc": f"{accno}.txt", "size": 10902198,
                 "desc": "Complete submission text file"},
            ]},
        },
    }


@pytest.fixture
def new_10k():
    return _new_shape("0000320193-26-000026", "10-K", "aapl-20260926.htm", "2026-09-26",
                      [("EX-4.1", "a10-kexhibit4109262026.htm"), ("EX-21.1", "a10-kexhibit21109262026.htm"),
                       ("EX-31.1", "a10-kexhibit31109262026.htm")])


@pytest.fixture
def new_10q():
    return _new_shape("0000320193-26-000020", "10-Q", "aapl-20260627.htm", "2026-06-27",
                      [("EX-31.1", "a10-qexhibit31106272026.htm"), ("EX-32.1", "a10-qexhibit32106272026.htm")])


def _old_shape(primary, form):
    return {"directory": {"item": [
        {"name": "R1.htm", "type": ""},
        {"name": "a10-exhibit31.htm", "type": "EX-31.1"},
        {"name": primary, "type": form},
    ]}}


@pytest.mark.parametrize("fixture, accession, primary", [
    ("new_10k", "000032019326000026", "aapl-20260926.htm"),
    ("new_10q", "000032019326000020", "aapl-20260627.htm"),
])
def test_new_shape_returns_document_whose_type_matches_the_form(request, fixture, accession, primary):
    index = request.getfixturevalue(fixture)
    assert find_primary_document(index, CIK, accession) == f"{ARCHIVE}/{accession}/{primary}"


def test_new_shape_matches_filing_info_form_not_first_htm(new_10k):
    # Exhibits listed first must not win: only type == filingInfo.type counts.
    files = new_10k["filingDocs"]["format-files"]["files"]
    files.append(files.pop(0))
    assert find_primary_document(new_10k, CIK, "000032019326000026").endswith("/aapl-20260926.htm")


def test_new_shape_accepts_wrapped_entries_and_missing_filing_info(new_10q):
    index = copy.deepcopy(new_10q)
    index["filingDocs"]["format-files"]["files"] = [
        {"file": f} for f in index["filingDocs"]["format-files"]["files"]
    ]
    del index["filingInfo"]  # falls back to 10-K/10-Q
    assert find_primary_document(index, CIK, "000032019326000020").endswith("/aapl-20260627.htm")


@pytest.mark.parametrize("form, primary", [("10-K", "aapl-20230930.htm"), ("10-Q", "aapl-20230701.htm")])
def test_old_shape_still_supported(form, primary):
    url = find_primary_document(_old_shape(primary, form), CIK, "000032019323000106")
    assert url == f"{ARCHIVE}/000032019323000106/{primary}"


def test_no_match_raises_naming_both_shapes(new_10k):
    # A new-shape index whose files carry no 10-K entry, and no directory.item either.
    new_10k["filingDocs"]["format-files"]["files"] = [
        f for f in new_10k["filingDocs"]["format-files"]["files"] if f.get("type") != "10-K"
    ]
    for index in (new_10k, {}, {"directory": {"item": [{"name": "R1.htm", "type": ""}]}}):
        with pytest.raises(ToolUpstreamError) as exc:
            find_primary_document(index, CIK, "000032019326000026")
        message = str(exc.value)
        assert message.startswith("Could not find primary document in filing index for accession 000032019326000026")
        assert "filingDocs.format-files" in message and "directory.item" in message
