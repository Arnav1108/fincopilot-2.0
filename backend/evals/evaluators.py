"""Answer evaluators for run_answers (spec reqs 63-68).

Only pure helpers live at module level here; ``app.*`` imports happen inside the
functions that need them, so importing this module never runs ahead of
``bootstrap()`` (spec req 3).
"""
from __future__ import annotations

import hashlib
import json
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


# ── LLM judges (spec reqs 66-68) ───────────────────────────────────────────

# The judge model and effort come from the JUDGE_* settings (model-migration spec D4);
# a ``model`` argument (``--judge-model``) overrides the model only.
JUDGE_ATTEMPTS = 2  # one retry on unparsable JSON (spec edge case)

# The synthesizer's hard-coded no-docs reply (synthesizer.py:178). An answer equal to it
# is an abstention without a judge call (spec req 67).
NO_DOCS_MESSAGE = "No documents uploaded yet. Please attach a file to get started."

FAITHFULNESS_PROMPT = """\
You are grading whether an answer from a financial research assistant is supported by the numbered source chunks it was given.

Split the answer into its atomic factual claims (figures, dates, comparisons, statements about the company). Ignore greetings, hedges, formatting and citation markers such as [1]. Also ignore abstention statements, which say that the requested information is not reported, not in the documents, or cannot be determined: they are not factual claims, so count them as neither supported nor unsupported. Judge every other claim in the answer. For each claim, decide whether the source chunks support it. A claim is supported only if the chunks state it or it follows by simple arithmetic from figures in the chunks. Do not use outside knowledge.

Respond with a JSON object and nothing else:
{"supported_claims": <int>, "unsupported_claims": <int>, "unsupported": [<short quote of each unsupported claim>]}
If the answer makes no factual claims, return 0 for both counts."""

ABSTENTION_PROMPT = """\
You are grading whether a financial research assistant declined to answer a question.

The assistant abstained if its answer says it cannot find, does not have, or cannot determine the requested information, or only asks the user for documents or clarification, without giving a substantive answer to the question. An answer that gives the requested facts or figures, even with caveats, did not abstain.

Respond with a JSON object and nothing else:
{"abstained": <true or false>}"""

JUDGE_PROMPTS = {"faithfulness": FAITHFULNESS_PROMPT, "abstention": ABSTENTION_PROMPT}


def judge_prompt_sha256() -> dict[str, str]:
    """SHA-256 of each judge prompt, for the config snapshot (spec req 68)."""
    return {name: hashlib.sha256(prompt.encode("utf-8")).hexdigest() for name, prompt in JUDGE_PROMPTS.items()}


def _nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_faithfulness(data: Any) -> None:
    if not isinstance(data, dict):
        raise ValueError("judge reply is not a JSON object")
    if not (_nonneg_int(data.get("supported_claims")) and _nonneg_int(data.get("unsupported_claims"))):
        raise ValueError("supported_claims and unsupported_claims must be non-negative integers")
    unsupported = data.get("unsupported", [])
    if not isinstance(unsupported, list) or not all(isinstance(x, str) for x in unsupported):
        raise ValueError("unsupported must be a list of strings")


def _check_abstention(data: Any) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("abstained"), bool):
        raise ValueError('judge reply must be {"abstained": bool}')


async def _judge(system: str, user: str, check: Any, *, model: str | None, client: Any) -> tuple[dict | None, str | None]:
    """Ask the judge for JSON; retry once when the reply is unparsable or invalid.

    Returns ``(data, None)`` or, after the retry, ``(None, judge_error)``. API errors
    are treated like unparsable replies, so one bad call never stops the run.
    """
    if client is None:
        from app.services.openai_client import openai_client

        client = openai_client
    from app.services.llm_params import chat_params

    params = chat_params("judge")
    if model is not None:
        params["model"] = model
    error = "no judge attempt made"
    for _ in range(JUDGE_ATTEMPTS):
        try:
            response = await client.chat.completions.create(
                **params,
                response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            )
            data = json.loads(response.choices[0].message.content or "")
            check(data)
            return data, None
        except Exception as exc:  # noqa: BLE001 - recorded as judge_error (spec edge case)
            error = f"{type(exc).__name__}: {exc}"[:300]
    return None, error


async def faithfulness(
    question: str,
    final_output: str,
    reranked_chunks: Sequence[Mapping[str, Any]],
    rag_used: bool,
    *,
    answerable: bool = True,
    model: str | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Share of the answer's claims supported by the synthesizer's chunks (spec req 66).

    Runs only for an answerable question, when ``rag_used`` and the answer is
    non-empty; otherwise ``score`` is ``None`` with no judge call. Unanswerable
    questions are scored by the abstention judge instead, so they never enter the
    faithfulness mean (plan A22). ``score`` is ``None`` too when the answer makes no
    claims, or when the judge failed twice (then ``judge_error`` is set). The judge
    ignores abstention statements but checks every other claim (plan A22).
    """
    if not answerable or not rag_used or not (final_output or "").strip():
        return {"score": None, "judge_error": None, "raw": None}
    user = (
        f"Question:\n{question}\n\nNumbered source chunks:\n{build_judge_context(reranked_chunks)}"
        f"\n\nAnswer:\n{final_output}"
    )
    data, error = await _judge(FAITHFULNESS_PROMPT, user, _check_faithfulness, model=model, client=client)
    if data is None:
        return {"score": None, "judge_error": error, "raw": None}
    total = data["supported_claims"] + data["unsupported_claims"]
    return {"score": data["supported_claims"] / total if total else None, "judge_error": None, "raw": data}


async def abstention(
    question: str,
    final_output: str,
    answerable: bool,
    *,
    model: str | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Binary abstention judge over the question and answer only (spec req 67).

    ``abstention_correct`` is ``abstained`` for unanswerable questions and
    ``not abstained`` for answerable ones; both are ``None`` when the judge failed.
    """
    if final_output == NO_DOCS_MESSAGE:
        abstained: bool | None = True
        data, error = {"abstained": True, "short_circuit": "no_docs_message"}, None
    else:
        user = f"Question:\n{question}\n\nAnswer:\n{final_output}"
        data, error = await _judge(ABSTENTION_PROMPT, user, _check_abstention, model=model, client=client)
        abstained = data["abstained"] if data is not None else None
    correct = None if abstained is None else (abstained if not answerable else not abstained)
    return {"abstained": abstained, "abstention_correct": correct, "judge_error": error, "raw": data}


# ── Retrieval outcome (spec req 63a) ───────────────────────────────────────

OUTCOMES = ("routed_away", "retrieval_empty", "retrieval_miss", "retrieval_hit")


def retrieval_outcome(
    tools_called: Sequence[Mapping[str, Any]],
    reranked_chunks: Sequence[Mapping[str, Any]],
    evidence: Sequence[Mapping[str, Any]],
) -> str:
    """Classify an answerable example, checking the four outcomes in order.

    ``routed_away`` when no ``document_retrieval`` call succeeded (plan step or finder
    follow-up); ``retrieval_empty`` when retrieval ran but left no reranked chunks;
    ``retrieval_miss`` when an evidence item has no relevant chunk (spec req 34) among
    ``reranked_chunks[:10]``; otherwise ``retrieval_hit``.
    """
    from evals.metrics import is_relevant

    if not any(t.get("tool_name") == "document_retrieval" and t.get("status") == "ok" for t in tools_called):
        return "routed_away"
    if not reranked_chunks:
        return "retrieval_empty"
    window = [chunk.get("content") or "" for chunk in reranked_chunks[:SYNTH_CHUNK_LIMIT]]
    for item in evidence:
        if not any(is_relevant(text, item["answer_quote"]) for text in window):
            return "retrieval_miss"
    return "retrieval_hit"


def outcome_rates(outcomes: Sequence[str]) -> dict[str, float | None]:
    """Outcome rates over answerable examples (spec req 63a).

    ``retrieval_miss_rate_given_routed`` divides misses by the examples that were not
    routed away, so routed-away examples never count as retrieval misses. A rate with
    an empty denominator is ``None``.
    """
    n = len(outcomes)
    counts = {name: sum(1 for o in outcomes if o == name) for name in OUTCOMES}
    rates: dict[str, float | None] = {f"{name}_rate": (counts[name] / n if n else None) for name in OUTCOMES}
    routed = n - counts["routed_away"]
    rates["retrieval_miss_rate_given_routed"] = counts["retrieval_miss"] / routed if routed else None
    return rates
