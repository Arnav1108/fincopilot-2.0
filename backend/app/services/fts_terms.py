"""OR-query terms for the FTS leg under ``FTS_MODE=or`` (spec reqs 51-54, D5).

The query is reduced to content terms in Python; the search statement receives them as
one bind parameter (``' | '.join(terms)``), never interpolated into SQL.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

MAX_TERMS = 32

# Spec req 53. Fixed in S4, before any golden run; never tuned on golden results.
STATIC_STOPLIST: frozenset[str] = frozenset(
    # form names
    "10-k 10-q 10k 10q 8-k form forms filing filings annual quarterly report".split()
    # period words
    + "fiscal fy year years quarter quarters period ended ending month months".split()
    # generic company words
    + "company companys inc incorporated corp corporation co ltd plc llc group holdings".split()
    # question words
    + "what how much many which when does did was were".split()
)

# PostgreSQL 15's tsearch_data/english.stop (127 words), so that fts_term_count counts
# only terms the 'english' configuration keeps (req 51).
POSTGRES_ENGLISH_STOP: frozenset[str] = frozenset("""
i me my myself we our ours ourselves you your yours yourself yourselves he him his himself she her hers
herself it its itself they them their theirs themselves what which who whom this that these those am is
are was were be been being have has had having do does did doing a an the and but if or because as until
while of at by for with about against between into through during before after above below to from up
down in out on off over under again further then once here there when where why how all any both each few
more most other some such no nor not only own same so than too very s t can will just don should now
""".split())

STOPLIST_SHA256 = hashlib.sha256("\n".join(sorted(STATIC_STOPLIST)).encode("utf-8")).hexdigest()

_TOKEN = re.compile(r"[a-z0-9]+(?:[-.][a-z0-9]+)*")
_PART_SPLIT = re.compile(r"[-.]")
_YEAR = re.compile(r"^(19|20)\d{2}$")
_FISCAL_YEAR = re.compile(r"^fy\d{2,4}$")
_QUARTER = re.compile(r"^q[1-4]$")


def _keep_part(part: str, stop: frozenset[str] | set[str]) -> bool:
    return not (
        len(part) <= 1
        or part in stop
        or part in POSTGRES_ENGLISH_STOP
        or _YEAR.match(part)
        or _FISCAL_YEAR.match(part)
        or _QUARTER.match(part)
    )


def fts_terms(query: str, extra_stop: set[str] | frozenset[str] = frozenset()) -> tuple[list[str], int]:
    """``(terms, dropped)``: the unique content terms in first-seen order, at most
    ``MAX_TERMS``, and how many more there were (reqs 51-52)."""
    stop = STATIC_STOPLIST | {s.lower() for s in extra_stop}
    text = unicodedata.normalize("NFKC", query).lower()
    terms: list[str] = []
    seen: set[str] = set()
    for token in _TOKEN.findall(text):
        if token in stop:
            continue
        for part in _PART_SPLIT.split(token):
            if part not in seen and _keep_part(part, stop):
                seen.add(part)
                terms.append(part)
    return terms[:MAX_TERMS], max(0, len(terms) - MAX_TERMS)


def build_fts_terms(query: str, extra_stop: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Spec req 51's signature: the terms alone."""
    return fts_terms(query, extra_stop)[0]
