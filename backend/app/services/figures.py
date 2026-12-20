"""Number extraction and scale-aware matching shared by the agent and the evals.

Moved verbatim from ``evals/evaluators.py`` (agent-v2 spec R44, plan P3-2a1). This module
imports nothing from ``app.*`` or ``evals``, so ``evaluators.py`` can import it at module
level without running ahead of ``bootstrap()``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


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
# Implicit scales each unit also tries for numbers written without a scale word
# ("count" extends spec req 65, so "1,653" in a thousands-of-barrels table matches 1,653,000).
IMPLICIT_SCALES: dict[str, tuple[float, ...]] = {
    "usd": (1e3, 1e6, 1e9),
    "shares": (1e3, 1e6, 1e9),
    "count": (1e3, 1e6),
}
# Integers in this range look like years and never get an implicit scale.
YEAR_RANGE = (1900, 2100)
# Plan amendment A25: implicit scales need this many significant digits, or a "$".
IMPLICIT_SCALE_MIN_SIG_DIGITS = 3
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
    r"(?P<close2>\s*\))?"
    # A25/A20: a parenthetical unit right after the number, "(millions of ...)" or
    # "(in thousands)", is a scale word too. Full words only, never (k)/(m)/(b).
    r"(?:\s*\(\s*(?:in\s+)?(?P<pscale>thousand|million|billion|trillion)s?\b)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedNumber:
    """One number found in an answer.

    ``value`` includes the sign and the scale word's multiplier. ``base`` is the
    unsigned number as written, ``decimals`` the count of digits shown after the
    point, and ``scale`` the scale word's multiplier (1 when there is none).
    ``sig_digits`` counts the digits from the first non-zero one on, separators and
    the point ignored ("1,653" has 4, "4.7" has 2, "4,000" has 4); ``dollar`` is a
    leading ``$``.
    """

    value: float
    base: float
    decimals: int
    scale: float
    has_scale_word: bool
    percent: bool
    raw: str
    sig_digits: int = 0
    dollar: bool = False


def extract_numbers(text: str) -> list[ExtractedNumber]:
    """Numbers in ``text`` with optional ``$``, thousands separators and decimals.

    A trailing ``%`` or the word "percent" marks a percentage. A number wrapped in
    parentheses (the closing one before or after the scale word), or with a leading
    minus sign, is negative. A following scale word
    (thousand/k, million/mn/m, billion/bn/b, trillion; any case) multiplies it, and
    so does a parenthetical unit that opens with a full scale word, singular or
    plural ("4.7 (millions of barrels daily)", "391,035 (in millions)"; plan A25/A20).
    """
    numbers: list[ExtractedNumber] = []
    for m in _NUMBER_RE.finditer(text or ""):
        digits = m.group("digits")
        base = float(digits.replace(",", ""))
        decimals = len(digits.split(".", 1)[1]) if "." in digits else 0
        percent = bool(m.group("pct") or m.group("pctword"))
        # A percentage is never scaled by a parenthetical unit ("4% (millions of users)").
        scale_word = m.group("scale") or (None if percent else m.group("pscale"))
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
                percent=percent,
                raw=m.group(0).strip(),
                sig_digits=len(digits.replace(",", "").replace(".", "").lstrip("0")),
                dollar=bool(m.group("dollar")),
            )
        )
    return numbers


def _is_year_like(num: ExtractedNumber) -> bool:
    return num.decimals == 0 and YEAR_RANGE[0] <= num.base <= YEAR_RANGE[1]


def _implicit_scale_eligible(num: ExtractedNumber) -> bool:
    """Plan amendment A25: implicit scales apply only to a number without a scale
    word or ``%``, not year-like, and with >= 3 significant digits or a ``$``.

    A low-precision bare number ("4") would otherwise match any figure of 4 thousand
    or 4 million within tolerance."""
    return (
        not num.has_scale_word
        and not num.percent
        and not _is_year_like(num)
        and (num.sig_digits >= IMPLICIT_SCALE_MIN_SIG_DIGITS or num.dollar)
    )


def number_matches(value: float, unit: str, num: ExtractedNumber) -> bool:
    """Whether extracted ``num`` matches a key figure ``value`` of ``unit`` (spec req 65).

    Match when ``|x - v| <= max(0.005*|v|, 0.5 * 10**-d * s)``, with ``d`` the
    decimals shown in ``x`` and ``s`` its scale multiplier. ``pct`` figures match
    only percentages. When ``x`` is eligible (``_implicit_scale_eligible``, plan
    amendment A25), ``usd`` and ``shares`` figures also try ``x`` times 1e3, 1e6 and
    1e9, and ``count`` figures ``x`` times 1e3 and 1e6 (``IMPLICIT_SCALES``). Any
    other number matches only at its stated scale.
    """
    if unit == "pct" and not num.percent:
        return False
    candidates = [(num.value, num.scale)]
    if _implicit_scale_eligible(num):
        candidates.extend((num.value * s, s) for s in IMPLICIT_SCALES.get(unit, ()))
    for x, scale in candidates:
        tolerance = max(RELATIVE_TOLERANCE * abs(value), 0.5 * 10 ** (-num.decimals) * scale)
        if abs(x - value) <= tolerance:
            return True
    return False


# ── Answer figure vs chunk figure (agent-v2 spec R38, plan P3-2b) ─────────────

# The implicit scales both sides of a chunk comparison try (R38.3): the usd ladder.
CHUNK_IMPLICIT_SCALES: tuple[float, ...] = IMPLICIT_SCALES["usd"]
DERIVED_RELATIVE_TOLERANCE = 0.01


def _scaled(num: ExtractedNumber) -> list[tuple[float, float]]:
    """``(|value|, scale)`` at the stated scale, plus the implicit scales when eligible (A25)."""
    out = [(abs(num.value), num.scale)]
    if _implicit_scale_eligible(num):
        out.extend((abs(num.value) * s, s) for s in CHUNK_IMPLICIT_SCALES)
    return out


def chunk_number_matches(x: ExtractedNumber, y: ExtractedNumber) -> bool:
    """Whether answer number ``x`` is stated by chunk number ``y`` (spec R38.1-4).

    A percentage matches only a percentage. Absolute values are compared (direction is
    not checked). Each side is tried at its stated scale and, when eligible
    (``_implicit_scale_eligible``), at 1e3, 1e6 and 1e9, because a table cell carries
    its scale in a header that is often not in the chunk; any combination may match.
    Tolerance is ``max(0.005*|y|, 0.5 * 10**-dx * sx)`` with ``dx`` the decimals of ``x``
    and ``sx`` the scale ``x`` is tried at, so "$82.4 billion" matches "82,378".
    """
    if x.percent != y.percent:
        return False
    for xv, sx in _scaled(x):
        for yv, _ in _scaled(y):
            if abs(xv - yv) <= max(RELATIVE_TOLERANCE * yv, 0.5 * 10 ** (-x.decimals) * sx):
                return True
    return False


def derives(x: ExtractedNumber, a: ExtractedNumber, b: ExtractedNumber) -> bool:
    """Whether ``x`` follows from ``a`` and ``b`` by one operation (spec R38.5, D-P3-7).

    The sum, the absolute difference, either ratio, either percent change
    ``(p - q) / q * 100`` and either ratio times 100, compared in absolute value within
    ``max(0.01*|x|, 0.5 * 10**-dx * sx)``. One level only: the caller passes operands
    that are themselves grounded.
    """
    target = abs(x.value)
    tolerance = max(DERIVED_RELATIVE_TOLERANCE * target, 0.5 * 10 ** (-x.decimals) * x.scale)
    p, q = a.value, b.value
    results = [p + q, p - q]
    for num, den in ((p, q), (q, p)):
        if den != 0:
            results.extend((num / den, num / den * 100, (num - den) / den * 100))
    return any(abs(target - abs(r)) <= tolerance for r in results)
