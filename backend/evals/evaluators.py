"""Answer evaluators for run_answers (spec reqs 63-68).

Only pure helpers live at module level here; ``app.*`` imports happen inside the
functions that need them, so importing this module never runs ahead of
``bootstrap()`` (spec req 3). The one exception is ``app.services.figures`` (agent-v2
spec R44): it imports nothing from ``app.*``, and ``app/__init__.py`` and
``app/services/__init__.py`` are empty, so importing it runs no app code.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

# The number helpers moved to app/services/figures.py (agent-v2 spec R44); every name
# is re-exported so evaluators.extract_numbers etc. keep working.
from app.services.figures import (  # noqa: F401
    IMPLICIT_SCALE_MIN_SIG_DIGITS,
    IMPLICIT_SCALES,
    RELATIVE_TOLERANCE,
    SCALE_WORDS,
    YEAR_RANGE,
    _NUMBER_RE,
    ExtractedNumber,
    _implicit_scale_eligible,
    _is_year_like,
    extract_numbers,
    number_matches,
)

# ── Figure match (spec req 65) ─────────────────────────────────────────────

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

# The synthesizer numbers only the first SYNTH_CHUNK_CAP reranked chunks (agent-v2 R28).
# SYNTH_CHUNK_LIMIT is that setting's default; synth_chunk_limit() reads the live value.
SYNTH_CHUNK_LIMIT = 10


def synth_chunk_limit() -> int:
    """``settings.SYNTH_CHUNK_CAP`` at call time (lazy import: no app.config before bootstrap)."""
    from app.config import settings

    return settings.SYNTH_CHUNK_CAP


_CITATION_RE = re.compile(r"\[(\d+)\]")


def parse_citations(final_output: str) -> list[int]:
    """Sorted unique ``N`` from every ``[N]`` marker in the answer."""
    return sorted({int(n) for n in _CITATION_RE.findall(final_output or "")})


def citations_out_of_range(citations: Sequence[int], n_synth_chunks: int) -> int:
    """How many cited ``N`` exceed the number of chunks the synthesizer saw."""
    return sum(1 for n in citations if n > n_synth_chunks)


def build_judge_context(reranked_chunks: Sequence[Mapping[str, Any]]) -> str:
    """The numbered chunk list exactly as the synthesizer formats it (spec req 66).

    ``[i] [Source: {label}] {content}`` for ``reranked_chunks[:SYNTH_CHUNK_CAP]``, joined by
    a blank line, with ``label`` from ``app.agent.synthesizer._doc_label``. It holds no
    tool-results JSON, conversation context or system prompt.
    """
    from app.agent.synthesizer import _doc_label

    lines = [
        f"[{i}] [Source: {_doc_label(chunk.get('metadata'))}] {chunk['content']}"
        for i, chunk in enumerate(reranked_chunks[:synth_chunk_limit()], start=1)
    ]
    return "\n\n".join(lines)


# ── Router keyword override (spec req 64) ──────────────────────────────────

def router_override_predicate(query: str) -> bool:
    """Copy of the keyword override in ``router.py`` (whole words, agent v2 plan A6).

    True when ``router_node`` classifies ``query`` as ``complex`` without calling
    the LLM. ``tests/evals/test_run_answers.py`` fails if this copy diverges.
    """
    return bool(_OVERRIDE_FETCH_RE.search(query) and _OVERRIDE_DOCS_RE.search(query))


_OVERRIDE_FETCH_RE = re.compile(
    r"\b(fetch(es|ed|ing)?|get(s|ting)?|download(s|ed|ing)?|retriev(e|es|ed|ing)|pull(s|ed|ing)?)\b", re.IGNORECASE
)
_OVERRIDE_DOCS_RE = re.compile(r"\b(10-?ks?|annual reports?|earnings transcripts?|sec|edgar|filings?)\b", re.IGNORECASE)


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
    ``reranked_chunks[:SYNTH_CHUNK_CAP]``; otherwise ``retrieval_hit``.
    """
    from evals.metrics import is_relevant

    if not any(t.get("tool_name") == "document_retrieval" and t.get("status") == "ok" for t in tools_called):
        return "routed_away"
    if not reranked_chunks:
        return "retrieval_empty"
    window = [chunk.get("content") or "" for chunk in reranked_chunks[:synth_chunk_limit()]]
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
