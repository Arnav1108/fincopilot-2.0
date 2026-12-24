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
from itertools import combinations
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


# ── Figures and the report (R38, R39) ─────────────────────────────────────────

@dataclass(frozen=True)
class Ungrounded:
    raw: str  # the number token as the answer wrote it
    sentence_index: int


@dataclass(frozen=True)
class GroundingReport:
    """R39. Counts, marker numbers and number tokens only: no chunk text."""

    n_chunks: int
    citations: tuple[int, ...]
    out_of_range: tuple[int, ...]
    claim_sentences: int
    uncited: tuple[int, ...]
    numbers_checked: int
    ungrounded: tuple[Ungrounded, ...]
    derived_count: int

    @property
    def ok(self) -> bool:
        return not (self.out_of_range or self.uncited or self.ungrounded)


def check_answer(answer: str, chunks: list[dict], *, question: str, cap: int) -> GroundingReport:
    """R38/R39 over the first ``min(len(chunks), cap)`` chunks, numbered from 1.

    A claim number is grounded when a number in one of the chunks its unit cites (all
    chunks seen, if the unit cites none in range) matches under
    ``figures.chunk_number_matches``; otherwise it may be derived (one level) from two
    grounded numbers of the same answer (``figures.derives``).
    """
    seen = chunks[: max(min(len(chunks), cap), 0)]
    units = split_units(answer, question)
    citations = check_citations(units, len(seen))
    chunk_numbers = [figures.extract_numbers(c.get("content") or "") for c in seen]

    grounded: list[figures.ExtractedNumber] = []
    pending: list[tuple[Unit, figures.ExtractedNumber]] = []
    for unit in units:
        cited = [n for n in (unit.markers or unit.line_markers) if 1 <= n <= len(seen)]
        pool = [y for n in (cited or range(1, len(seen) + 1)) for y in chunk_numbers[n - 1]]
        for x in unit.numbers:
            if any(figures.chunk_number_matches(x, y) for y in pool):
                grounded.append(x)
            else:
                pending.append((unit, x))

    ungrounded: list[Ungrounded] = []
    derived = 0
    for unit, x in pending:
        if any(figures.derives(x, a, b) for a, b in combinations(grounded, 2)):
            derived += 1
        else:
            ungrounded.append(Ungrounded(raw=x.raw, sentence_index=unit.index))
    return GroundingReport(
        n_chunks=len(seen), citations=citations.citations, out_of_range=citations.out_of_range,
        claim_sentences=citations.claim_sentences, uncited=citations.uncited,
        numbers_checked=sum(len(u.numbers) for u in units), ungrounded=tuple(ungrounded), derived_count=derived,
    )


# ── Inline annotation (Q3) ────────────────────────────────────────────────────

ANNOTATION = " (unverified)"


def _tokens(text: str) -> list[tuple[int, str]]:
    """(end, normalised raw) of every number token, by the figures tokenizer."""
    return [(m.end(), " ".join(m.group(0).split())) for m in figures._NUMBER_RE.finditer(text)]


def _masked(answer: str) -> str:
    """``answer`` with emphasis, list indices and markers blanked to spaces (positions kept)."""
    out = []
    for line in answer.splitlines(keepends=True):
        line = _EMPHASIS_RE.sub(lambda m: " " * len(m.group(0)), line)
        index = _LIST_INDEX_RE.match(line)
        if index:
            line = " " * index.end() + line[index.end():]
        out.append(CITATION_RE.sub(lambda m: " " * len(m.group(0)), line))
    return "".join(out)


def annotate_inline(answer: str, report: GroundingReport, *, question: str = "") -> str:
    """Q3: put ``ANNOTATION`` right after each ungrounded figure, once, in its own unit.

    Uncited claims and out-of-range markers are left as they are. A figure that markdown
    emphasis splits in two ("**$5.2** billion" reads as "$5.2 billion" when checked) is
    still found, because emphasis is blanked, not removed, before the search.
    """
    if not report.ungrounded:
        return answer
    wanted = {(u.sentence_index, " ".join(u.raw.split())) for u in report.ungrounded}
    seen: dict[str, int] = {}
    targets: set[tuple[str, int]] = set()
    for unit in split_units(answer, question):
        for _, raw in _tokens(CITATION_RE.sub(" ", unit.text)):
            seen[raw] = seen.get(raw, 0) + 1
            if (unit.index, raw) in wanted:
                targets.add((raw, seen[raw]))
    counts: dict[str, int] = {}
    ends = []
    for end, raw in _tokens(_masked(answer)):
        counts[raw] = counts.get(raw, 0) + 1
        if (raw, counts[raw]) in targets:
            ends.append(end)
    for end in sorted(ends, reverse=True):
        answer = answer[:end] + ANNOTATION + answer[end:]
    return answer


# ── Repair call text (R42) ────────────────────────────────────────────────────

_GROUNDING_REPAIR_PROMPT = """\
You are revising a draft answer from a financial research assistant so that every statement is supported by the numbered excerpts.

You are given the question, the numbered excerpts, the draft, and a list of problems found by an automatic check. Return only the corrected answer text.

Rules:
1. Keep every statement that the excerpts support, with its figures exactly as written.
2. Fix each problem in one of two ways. Add the [N] citation of the excerpt that states the figure. Or, if no excerpt states the figure and it does not follow by simple arithmetic from cited figures, delete the figure and its sentence, or rewrite the sentence to say that the retrieved excerpts do not give it.
3. Do not add new facts, figures or sources. Do not use outside knowledge. Do not mention the check or this revision.
4. A citation marker [N] must name an excerpt that exists in the list.
5. If nothing is left that the excerpts support, say that the retrieved excerpts do not contain the answer and name what is missing.\
"""


def repair_problems(answer: str, report: GroundingReport, *, question: str = "") -> list[str]:
    """The R42 problem lines, one per problem, built from the report by code."""
    units = {u.index: u for u in split_units(answer, question)}
    lines = []
    for item in report.ungrounded:
        unit = units[item.sentence_index]
        ns = ", ".join(str(n) for n in (unit.markers or unit.line_markers)) or "none"
        lines.append(f'- the figure "{item.raw}" in "{unit.text[:160]}" is not in the cited excerpt(s) [{ns}]')
    lines += [f'- "{units[i].text[:160]}" states a figure and has no citation' for i in report.uncited]
    lines += [f"- the marker [{n}] does not exist (excerpts are numbered 1 to {report.n_chunks})"
              for n in report.out_of_range]
    return lines


def repair_message(question: str, excerpts: str, draft: str, problems: list[str]) -> str:
    """R42 user message; ``excerpts`` is the synthesizer's "Document chunks" block as sent."""
    return f"Question:\n{question}\n\nExcerpts:\n{excerpts}\n\nDraft:\n{draft}\n\nProblems:\n" + "\n".join(problems)
