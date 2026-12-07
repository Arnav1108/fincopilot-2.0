"""Answer evaluators for run_answers (spec reqs 63-68).

Only pure helpers live at module level here; ``app.*`` imports happen inside the
functions that need them, so importing this module never runs ahead of
``bootstrap()`` (spec req 3).
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# ── Figure match (spec req 65) ─────────────────────────────────────────────

SCALE_WORDS: dict[str, float] = {
    "thousand": 1e3,
    "k": 1e3,
    "million": 1e6,
    "mn": 1e6,
    "m": 1e6,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "trillion": 1e12,
}
# Units that also try implicit scales for numbers written without a scale word.
IMPLICIT_SCALE_UNITS = frozenset({"usd", "shares"})
IMPLICIT_SCALES = (1e3, 1e6, 1e9)
# Integers in this range look like years and never get an implicit scale.
YEAR_RANGE = (1900, 2100)
RELATIVE_TOLERANCE = 0.005

_SCALE_ALT = "|".join(sorted(SCALE_WORDS, key=len, reverse=True))
_NUMBER_RE = re.compile(
    r"(?P<open>\(\s*)?"
    r"(?:(?<!\w)(?P<minus>[-−])\s*)?"
    r"(?P<dollar>\$\s*)?"
    r"(?<![\w.])(?P<digits>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?![\d])"
    r"(?P<close1>\s*\))?"
    r"(?P<pct>\s*%)?"
    rf"(?:\s*(?P<scale>{_SCALE_ALT})\b)?"
    r"(?:\s*(?P<pctword>percent)\b)?"
    r"(?P<close2>\s*\))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedNumber:
    """One number found in an answer.

    ``value`` includes the sign and the scale word's multiplier. ``base`` is the
    unsigned number as written, ``decimals`` the count of digits shown after the
    point, and ``scale`` the scale word's multiplier (1 when there is none).
    """

    value: float
    base: float
    decimals: int
    scale: float
    has_scale_word: bool
    percent: bool
    raw: str


def extract_numbers(text: str) -> list[ExtractedNumber]:
    """Numbers in ``text`` with optional ``$``, thousands separators and decimals.

    A trailing ``%`` or the word "percent" marks a percentage. A number wrapped in
    parentheses (the closing one before or after the scale word), or with a leading
    minus sign, is negative. A following scale word
    (thousand/k, million/mn/m, billion/bn/b, trillion; any case) multiplies it.
    """
    numbers: list[ExtractedNumber] = []
    for m in _NUMBER_RE.finditer(text or ""):
        digits = m.group("digits")
        base = float(digits.replace(",", ""))
        decimals = len(digits.split(".", 1)[1]) if "." in digits else 0
        scale_word = m.group("scale")
        scale = SCALE_WORDS[scale_word.lower()] if scale_word else 1.0
        closed = m.group("close1") or m.group("close2")
        negative = bool(m.group("minus")) or bool(m.group("open") and closed)
        value = (-base if negative else base) * scale
        numbers.append(
            ExtractedNumber(
                value=value,
                base=base,
                decimals=decimals,
                scale=scale,
                has_scale_word=bool(scale_word),
                percent=bool(m.group("pct") or m.group("pctword")),
                raw=m.group(0).strip(),
            )
        )
    return numbers


def _is_year_like(num: ExtractedNumber) -> bool:
    return num.decimals == 0 and YEAR_RANGE[0] <= num.base <= YEAR_RANGE[1]


def number_matches(value: float, unit: str, num: ExtractedNumber) -> bool:
    """Whether extracted ``num`` matches a key figure ``value`` of ``unit`` (spec req 65).

    Match when ``|x - v| <= max(0.005*|v|, 0.5 * 10**-d * s)``, with ``d`` the
    decimals shown in ``x`` and ``s`` its scale multiplier. ``pct`` figures match
    only percentages. ``usd`` and ``shares`` figures also try ``x`` times 1e3, 1e6
    and 1e9 when ``x`` has no scale word, except for year-like integers.
    """
    if unit == "pct" and not num.percent:
        return False
    candidates = [(num.value, num.scale)]
    if (
        unit in IMPLICIT_SCALE_UNITS
        and not num.has_scale_word
        and not num.percent
        and not _is_year_like(num)
    ):
        candidates.extend((num.value * s, s) for s in IMPLICIT_SCALES)
    for x, scale in candidates:
        tolerance = max(RELATIVE_TOLERANCE * abs(value), 0.5 * 10 ** (-num.decimals) * scale)
        if abs(x - value) <= tolerance:
            return True
    return False


def match_figures(final_output: str, key_figures: Sequence[Mapping[str, Any]]) -> list[bool]:
    """One bool per key figure: does any number in ``final_output`` match it?"""
    numbers = extract_numbers(final_output)
    return [
        any(number_matches(float(fig["value"]), fig["unit"], num) for num in numbers)
        for fig in key_figures
    ]


def figure_recall(final_output: str, key_figures: Sequence[Mapping[str, Any]]) -> float | None:
    """Matched key figures over total, regardless of ``rag_used``; ``None`` without figures."""
    if not key_figures:
        return None
    matched = match_figures(final_output, key_figures)
    return sum(matched) / len(matched)


def figure_match(
    final_output: str, key_figures: Sequence[Mapping[str, Any]], rag_used: bool
) -> int | None:
    """1 only if every key figure matches and ``rag_used`` is true, else 0; ``None``
    without figures (spec req 65)."""
    if not key_figures:
        return None
    return int(bool(rag_used) and all(match_figures(final_output, key_figures)))


# ── Citations (spec reqs 63, 66) ───────────────────────────────────────────

# The synthesizer numbers only the first 10 reranked chunks (synthesizer.py:224).
SYNTH_CHUNK_LIMIT = 10
_CITATION_RE = re.compile(r"\[(\d+)\]")


def parse_citations(final_output: str) -> list[int]:
    """Sorted unique ``N`` from every ``[N]`` marker in the answer."""
    return sorted({int(n) for n in _CITATION_RE.findall(final_output or "")})


def citations_out_of_range(citations: Sequence[int], n_synth_chunks: int) -> int:
    """How many cited ``N`` exceed the number of chunks the synthesizer saw."""
    return sum(1 for n in citations if n > n_synth_chunks)


def build_judge_context(reranked_chunks: Sequence[Mapping[str, Any]]) -> str:
    """The numbered chunk list exactly as the synthesizer formats it (spec req 66).

    ``[i] [Source: {label}] {content}`` for ``reranked_chunks[:10]``, joined by a blank
    line, with ``label`` from ``app.agent.synthesizer._doc_label``. It holds no
    tool-results JSON, conversation context or system prompt.
    """
    from app.agent.synthesizer import _doc_label

    lines = [
        f"[{i}] [Source: {_doc_label(chunk.get('metadata'))}] {chunk['content']}"
        for i, chunk in enumerate(reranked_chunks[:SYNTH_CHUNK_LIMIT], start=1)
    ]
    return "\n\n".join(lines)


# ── Router keyword override (spec req 64) ──────────────────────────────────

def router_override_predicate(query: str) -> bool:
    """Verbatim copy of the keyword override in ``router.py:107-110``.

    True when ``router_node`` classifies ``query`` as ``complex`` without calling
    the LLM. ``tests/evals/test_run_answers.py`` fails if this copy diverges.
    """
    query_lower = query.lower()
    fetch_keywords = {"fetch", "get", "download", "retrieve", "pull"}
    doc_keywords = {"10-k", "10k", "annual report", "earnings transcript", "sec", "edgar", "filing"}
    return any(f in query_lower for f in fetch_keywords) and any(d in query_lower for d in doc_keywords)
