"""Grounding checks for agent v2 answers (spec R34-R40 as amended by Q3 and Q9; plan A7).

Pure: no I/O, no model. It imports ``app.services.figures`` and nothing from ``evals``.

An answer is cut into *units*: lines (bullets, table rows, paragraphs) and, inside a
line, sentences (R35). A unit that states a claim number (R37) or a filing-claim cue
(Q9, A7) is a *claim sentence*; it must carry a ``[N]`` marker itself, or, for a
bullet or table row, anywhere in its line (R36.2). A marker that only closes a
paragraph of several sentences does not cite the earlier ones (R36.3).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.services import figures

CITATION_RE = re.compile(r"\[(\d+)\]")  # the same regex as evals.evaluators._CITATION_RE

_EMPHASIS_RE = re.compile(r"\*\*|__|\*|`")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z$(\[\d])")
_PROTECTED_RE = re.compile(r"(?<!\w)(?:U\.S\.|U\.K\.|Inc\.|Corp\.|Co\.|Ltd\.|vs\.|approx\.|No\.|Mr\.|Dr\.)")
_DOT = "\x00"  # stands in for the dots of protected tokens while splitting
_BULLET_RE = re.compile(r"^\s*(?:[-*•+]\s+|\d{1,2}[.)]\s+|\([a-z0-9]{1,3}\)\s+|[a-z]\)\s+)")
_LIST_INDEX_RE = re.compile(r"^\s*(?:[-•+]\s+)?(?:\d{1,2}[.)]\s+|\([a-z0-9]{1,3}\)\s+|[a-z]\)\s+)?")

# A7: a sentence with one of these is a filing claim and needs a citation (Q9).
FILING_CUE_RE = re.compile(
    r"\b(10-K|10-Q|annual report|quarterly report|filing|according to|reported|disclosed|states?"
    r"|risk factors?|Item \d+[A-C]?)\b",
    re.IGNORECASE,
)

# R40: a logged diagnostic, never a control of the output.
ABSTENTION_PHRASES = ("do not contain", "not provided", "cannot find", "no information", "does not state",
                      "not in the retrieved")


def looks_like_abstention(text: str) -> bool:
    low = (text or "").lower()
    return any(phrase in low for phrase in ABSTENTION_PHRASES)


@dataclass(frozen=True)
class Unit:
    """One sentence, bullet or table row of the cleaned answer (markers kept in ``text``)."""

    index: int
    line: int
    text: str
    markers: tuple[int, ...]
    line_markers: tuple[int, ...]  # markers anywhere in its bullet or table row; () for a paragraph
    numbers: tuple[figures.ExtractedNumber, ...]  # claim numbers (R37)
    cue: bool
    abstention: bool

    @property
    def claim(self) -> bool:
        return bool(self.numbers) or self.cue

    @property
    def cited(self) -> bool:
        return bool(self.markers or self.line_markers)


def _markers(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in CITATION_RE.findall(text))


# R37: removed before numbers are extracted (dates, form and section tokens).
_MONTHS = (r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
           r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?")
_DATE_RE = re.compile(rf"\b(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?\s+\d{{4}}\b)?", re.IGNORECASE)
_FORM_TOKEN_RE = re.compile(
    r"\b(?:10-?[KQ]|Item\s+\d+[A-C]?|Part\s+[IVX]+|Note\s+\d+|Q[1-4]|FY\s?'?\d{2,4}|FY|fiscal(?:\s+year)?\s+\d{4})\b",
    re.IGNORECASE,
)


def claim_numbers(text: str, question: str = "") -> tuple[figures.ExtractedNumber, ...]:
    """The numbers of a unit that the checks cover (R37), ``[N]`` markers blanked first (R35).

    Excluded: year-like integers (figures.YEAR_RANGE), dates, form and section tokens
    (10-K, Item 1A, Part II, Note 7, Q3, FY, fiscal 2026), and a number the question
    states (restated, given). A list index is cut from its line before this runs.
    """
    text = _FORM_TOKEN_RE.sub(" ", _DATE_RE.sub(" ", CITATION_RE.sub(" ", text)))
    given = {(n.base, n.percent) for n in figures.extract_numbers(question or "")}
    return tuple(n for n in figures.extract_numbers(text)
                 if not figures._is_year_like(n) and (n.base, n.percent) not in given)


def split_units(answer: str, question: str = "") -> list[Unit]:
    units: list[Unit] = []
    for line_no, raw_line in enumerate((answer or "").splitlines()):
        if not re.search(r"[A-Za-z0-9]", raw_line):
            continue  # blank lines and table separators
        row = "|" in raw_line
        bullet = bool(_BULLET_RE.match(raw_line))
        line = _EMPHASIS_RE.sub("", raw_line)
        line = _LIST_INDEX_RE.sub("", line, count=1).strip()
        if row:
            sentences = [line]
        else:
            masked = _PROTECTED_RE.sub(lambda m: m.group(0).replace(".", _DOT), line)
            sentences = [s.replace(_DOT, ".") for s in _SENTENCE_SPLIT_RE.split(masked)]
        line_markers = _markers(line) if row or bullet else ()
        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue
            units.append(Unit(
                index=len(units), line=line_no, text=sentence, markers=_markers(sentence),
                line_markers=line_markers, numbers=claim_numbers(sentence, question),
                cue=bool(FILING_CUE_RE.search(CITATION_RE.sub(" ", sentence))),
                abstention=looks_like_abstention(sentence),
            ))
    return units


@dataclass(frozen=True)
class Citations:
    citations: tuple[int, ...]  # sorted unique
    out_of_range: tuple[int, ...]  # sorted unique markers N < 1 or N > n_chunks
    claim_sentences: int
    uncited: tuple[int, ...]  # unit indices


def check_citations(units: list[Unit], n_chunks: int) -> Citations:
    """R36 over ``n_chunks`` = min(len(reranked_chunks), cap), the chunks the model saw.

    A unit that looks like an abstention is exempt from the citation rule only (A7).
    """
    cited = sorted({n for u in units for n in u.markers})
    return Citations(
        citations=tuple(cited),
        out_of_range=tuple(n for n in cited if n < 1 or n > n_chunks),
        claim_sentences=sum(u.claim for u in units),
        uncited=tuple(u.index for u in units if u.claim and not u.cited and not u.abstention),
    )
