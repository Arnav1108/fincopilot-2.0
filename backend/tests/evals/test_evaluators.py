"""Tests for evals.evaluators (spec tests 20-23a)."""
import hashlib
import inspect
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import synthesizer
from evals import evaluators
from evals.evaluators import extract_numbers, figure_match, figure_recall

FY24_SALES = {"label": "FY24 net sales", "value": 391_035_000_000, "unit": "usd"}


def _fig(value, unit, label="x"):
    return {"label": label, "value": value, "unit": unit}


# ── extract_numbers ────────────────────────────────────────────────────────

def test_extract_dollar_scale_word():
    (num,) = extract_numbers("Net sales were $391.0 billion.")
    assert num.value == pytest.approx(391.0e9)
    assert num.decimals == 1 and num.scale == 1e9 and num.has_scale_word
    assert not num.percent


def test_extract_thousands_separators_and_decimals():
    values = [n.value for n in extract_numbers("Totals: 391,035 and $1,234.56 and .5")]
    assert values == [391035, pytest.approx(1234.56), 0.5]


def test_extract_parenthesised_negative():
    (num,) = extract_numbers("Other income (expense) was (1,234) million")
    assert num.value == pytest.approx(-1234e6)
    (num,) = extract_numbers("net loss of ($2.5 billion)")
    assert num.value == pytest.approx(-2.5e9)


def test_extract_percent_forms():
    a, b = extract_numbers("Gross margin was 45.6% versus 44.1 percent")
    assert a.percent and a.value == pytest.approx(45.6)
    assert b.percent and b.value == pytest.approx(44.1)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("5 thousand", 5e3), ("5k", 5e3), ("5 K", 5e3),
        ("2.1 Million", 2.1e6), ("2.1mn", 2.1e6), ("2.1m", 2.1e6),
        ("3 BILLION", 3e9), ("3bn", 3e9), ("3b", 3e9),
        ("1.2 trillion", 1.2e12),
    ],
)
def test_extract_scale_words(text, expected):
    (num,) = extract_numbers(text)
    assert num.value == pytest.approx(expected)


def test_extract_ignores_scale_letters_inside_words():
    nums = extract_numbers("over 5 months, 2 key items, in 2024 by Q4 and FY2023")
    assert [(n.value, n.has_scale_word) for n in nums] == [(5, False), (2, False), (2024, False)]


# ── figure_match / figure_recall (test 20) ─────────────────────────────────

def test_391_0_billion_matches():
    assert figure_match("Apple's net sales were $391.0 billion.", [FY24_SALES], True) == 1


def test_391_billion_matches():
    assert figure_match("Apple's net sales were $391 billion.", [FY24_SALES], True) == 1


def test_39_1_billion_does_not_match():
    assert figure_match("Apple's net sales were $39.1 billion.", [FY24_SALES], True) == 0


def test_table_figure_in_millions_matches_by_implicit_scale():
    assert figure_match("Total net sales: $391,035 (in millions)", [FY24_SALES], True) == 1


def test_parenthesised_value_is_negative():
    fig = _fig(-1_234_000_000, "usd")
    assert figure_match("Other expense was (1,234) million", [fig], True) == 1
    assert figure_match("Other expense was 1,234 million", [fig], True) == 0


def test_pct_requires_percent_marker():
    fig = _fig(45.62, "pct")
    assert figure_match("Gross margin was 45.6%.", [fig], True) == 1
    assert figure_match("Gross margin was 45.6 percent.", [fig], True) == 1
    assert figure_match("Gross margin was 45.6.", [fig], True) == 0


def test_year_never_matches_through_implicit_scale():
    assert figure_match("In fiscal 2024 sales grew.", [_fig(2_024_000_000, "usd")], True) == 0
    assert figure_match("In fiscal 2024 sales grew.", [_fig(2_024_000, "shares")], True) == 0
    # The same digits outside the year range do get implicit scales.
    assert figure_match("Revenue was 2,200 (millions).", [_fig(2_200_000_000, "usd")], True) == 1


def test_implicit_scales_by_unit():
    assert figure_match("EPS was 6.11", [_fig(6.11, "usd_per_share")], True) == 1
    assert figure_match("EPS was 6.11", [_fig(6_110, "usd_per_share")], True) == 0  # no implicit scale
    assert figure_match("Leverage was 1.5", [_fig(1_500, "ratio")], True) == 0  # no implicit scale
    assert figure_match("15,550 (thousands of shares)", [_fig(15_550_000, "shares")], True) == 1


# count figures also try x1,000 and x1,000,000 (extends spec req 65; golden q045/q050 store barrels per day).
US_LIQUIDS = _fig(1_653_000, "count")


def test_count_matches_thousands_table_value_without_scale_word():
    assert figure_match("U.S. liquids production was 1,653 thousand barrels daily", [US_LIQUIDS], True) == 1
    assert figure_match("U.S. liquids production was 1,653 (thousands of barrels daily)", [US_LIQUIDS], True) == 1
    assert figure_match("15,550 employees", [_fig(15_550_000, "count")], True) == 1


def test_count_matches_millions_value_without_scale_word():
    assert figure_match("Production averaged 4.7 (millions of oil-equivalent barrels daily)",
                        [_fig(4_700_000, "count")], True) == 1


def test_count_plain_value_still_matches():
    assert figure_match("approximately 223,000 people", [_fig(223_000, "count")], True) == 1


def test_count_non_matches():
    # The prior-year column is outside the 0.5% tolerance at every scale.
    assert figure_match("U.S. liquids production was 1,494", [US_LIQUIDS], True) == 0
    # count does not try x1e9 (usd does).
    assert figure_match("1,653 units", [_fig(1_653_000_000_000, "count")], True) == 0
    assert figure_match("1,653 units", [_fig(1_653_000_000_000, "usd")], True) == 1
    # A year never matches through an implicit scale.
    assert figure_match("In 2025 headcount grew.", [_fig(2_025_000, "count")], True) == 0


# ── Precision guard for implicit scales (plan amendment A25, tests X9) ─────

@pytest.mark.parametrize("text,sig", [("1,653", 4), ("4.7", 2), ("4,000", 4), ("0.05", 1), ("4", 1), ("$391,035", 6)])
def test_extract_significant_digits(text, sig):
    (num,) = extract_numbers(text)
    assert num.sig_digits == sig


def test_extract_parenthetical_scale_word():
    (num,) = extract_numbers("Production averaged 4.7 (millions of oil-equivalent barrels daily)")
    assert num.has_scale_word and num.value == pytest.approx(4.7e6)
    (num,) = extract_numbers("Total net sales: $391,035 (in millions)")
    assert num.has_scale_word and num.value == pytest.approx(391_035e6)
    (num,) = extract_numbers("Margin was 4% (millions of users)")  # a percentage is never scaled
    assert num.percent and not num.has_scale_word and num.value == pytest.approx(4)
    (num,) = extract_numbers("4.7 (m)")  # abbreviations in parentheses are not scale words
    assert not num.has_scale_word


def test_low_precision_bare_number_gets_no_implicit_scale():
    # Before A25 the x1e6 candidate accepted 3.5M-4.5M for "4".
    assert figure_match("There were 4 of them.", [_fig(4_000_000, "count")], True) == 0
    assert figure_match("There were 4 of them.", [_fig(4_000_000, "usd")], True) == 0
    assert figure_match("There were 4 of them.", [_fig(4, "count")], True) == 1
    assert figure_match("There were 4 million of them.", [_fig(4_000_000, "count")], True) == 1


def test_dollar_sign_makes_low_precision_number_eligible():
    assert figure_match("Revenue was $4.7 in the billions table.", [_fig(4_700_000_000, "usd")], True) == 1
    assert figure_match("Revenue was $4 in the billions table.", [_fig(4_000_000_000, "usd")], True) == 1


def test_percent_is_never_implicitly_scaled():
    assert figure_match("Growth was 4%.", [_fig(4.0, "pct")], True) == 1
    assert figure_match("Growth was 4%.", [_fig(4_000, "count")], True) == 0


def test_tolerance_uses_shown_decimals():
    # 0.5 * 10^-1 * 1e9 = 5e7 dominates 0.005 * |v| for small v.
    assert figure_match("about $1.2 billion", [_fig(1_249_000_000, "usd")], True) == 1
    assert figure_match("about $1.2 billion", [_fig(1_251_000_000, "usd")], True) == 0


def test_figure_match_zero_when_rag_not_used():
    text = "Apple's net sales were $391.0 billion."
    assert figure_match(text, [FY24_SALES], rag_used=False) == 0
    assert figure_recall(text, [FY24_SALES]) == 1.0


def test_figure_match_needs_every_figure_and_recall_is_fraction():
    figs = [FY24_SALES, _fig(45.62, "pct")]
    text = "Net sales were $391.0 billion with margin 40%."
    assert figure_match(text, figs, True) == 0
    assert figure_recall(text, figs) == 0.5


def test_no_key_figures_gives_null():
    assert figure_match("anything 1 2 3", [], True) is None
    assert figure_recall("anything 1 2 3", []) is None


def test_empty_output_matches_nothing():
    assert figure_match("", [FY24_SALES], True) == 0
    assert evaluators.match_figures("", [FY24_SALES]) == [False]


# ── parse_citations / citations_out_of_range (test 21) ─────────────────────

def test_parse_citations_and_out_of_range():
    output = "Sales rose [1]. Margins held [3][4]. See also [12] and again [1]."
    citations = evaluators.parse_citations(output)
    assert citations == [1, 3, 4, 12]
    assert evaluators.citations_out_of_range(citations, 5) == 1
    assert evaluators.citations_out_of_range(citations, 12) == 0
    assert evaluators.citations_out_of_range(citations, 0) == 4


def test_parse_citations_ignores_non_numeric_brackets():
    assert evaluators.parse_citations("[Source: AAPL.htm] [a] [ 2 ] [] none") == []
    assert evaluators.parse_citations("") == []
    assert evaluators.parse_citations(None) == []


# ── build_judge_context (test 22) ──────────────────────────────────────────

def _chunks(n):
    return [
        {
            "content": f"chunk body {i}",
            "metadata": {"doc_filename": f"DOC{i % 3}_10-K_2024-09-28.htm", "document_id": f"id-{i}"},
            "score": 1.0 - i / 100,
        }
        for i in range(1, n + 1)
    ]


def test_build_judge_context_format_and_limit():
    ctx = evaluators.build_judge_context(_chunks(12))
    blocks = ctx.split("\n\n")
    assert len(blocks) == 10
    assert blocks[0] == "[1] [Source: DOC1_10-K_2024-09-28.htm] chunk body 1"
    assert blocks[9] == "[10] [Source: DOC1_10-K_2024-09-28.htm] chunk body 10"
    assert "chunk body 11" not in ctx and "chunk body 12" not in ctx


def test_build_judge_context_label_fallbacks():
    chunks = [
        {"content": "a", "metadata": {"document_id": "abcdef0123456789"}},
        {"content": "b", "metadata": None},
    ]
    assert evaluators.build_judge_context(chunks) == "[1] [Source: abcdef01] a\n\n[2] [Source: unknown] b"
    assert evaluators.build_judge_context([]) == ""


async def test_build_judge_context_matches_synthesizer_prompt():
    """The context equals the 'Document chunks' section the synthesizer actually sends,
    and holds none of the tool-results JSON that the synthesizer also sends."""
    async def _stream():
        yield MagicMock(choices=[MagicMock(delta=MagicMock(content="ok"))])

    create = AsyncMock(return_value=_stream())
    chunks = _chunks(12)
    state = {
        "query": "What were net sales?",
        "model": "gpt-4o",
        "reranked_chunks": chunks,
        "tool_results": {
            "step_1": {
                "tool_name": "document_retrieval",
                "status": "ok",
                "data": {"chunks": [{"content": "TOOL-JSON-MARKER"}]},
            }
        },
    }
    with patch.object(synthesizer.openai_client.chat.completions, "create", create):
        out = await synthesizer.synthesizer_node(state)
    assert out["final_output"] == "ok"
    user_message = create.await_args.kwargs["messages"][1]["content"]
    ctx = evaluators.build_judge_context(chunks)
    assert user_message.endswith("Document chunks:\n" + ctx)
    assert "TOOL-JSON-MARKER" in user_message
    assert "TOOL-JSON-MARKER" not in ctx and "Tool Results" not in ctx


# ── LLM judges (test 23) ───────────────────────────────────────────────────


def _judge_client(*replies):
    """A mocked OpenAI client whose chat completions return ``replies`` in order."""
    responses = []
    for reply in replies:
        response = MagicMock()
        response.choices = [MagicMock(message=MagicMock(content=reply if isinstance(reply, str) else json.dumps(reply)))]
        responses.append(response)
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=responses)
    return client


def _rag_chunks():
    return [{"content": "Total net sales were 391,035 million.", "metadata": {"doc_filename": "AAPL_10-K.htm"}}]


def test_no_docs_message_matches_synthesizer():
    assert evaluators.NO_DOCS_MESSAGE in inspect.getsource(synthesizer.synthesizer_node)


async def test_abstention_short_circuit_makes_no_judge_call():
    client = _judge_client()
    result = await evaluators.abstention("What is X?", evaluators.NO_DOCS_MESSAGE, answerable=True, client=client)
    client.chat.completions.create.assert_not_called()
    assert result["abstained"] is True and result["abstention_correct"] is False
    assert result["judge_error"] is None


async def test_abstention_correctness_by_answerability():
    client = _judge_client({"abstained": True}, {"abstained": False}, {"abstained": False})
    unans = await evaluators.abstention("q?", "I cannot find that.", answerable=False, client=client)
    assert unans["abstained"] is True and unans["abstention_correct"] is True
    ans = await evaluators.abstention("q?", "Sales were $391B.", answerable=True, client=client)
    assert ans["abstained"] is False and ans["abstention_correct"] is True
    wrong = await evaluators.abstention("q?", "Sales were $391B.", answerable=False, client=client)
    assert wrong["abstention_correct"] is False


async def test_judge_request_parameters_and_context():
    client = _judge_client({"abstained": False}, {"supported_claims": 1, "unsupported_claims": 0, "unsupported": []})
    await evaluators.abstention("What were sales?", "Sales were $391B.", answerable=True, model="gpt-x", client=client)
    await evaluators.faithfulness("What were sales?", "Sales were $391B [1].", _rag_chunks(), True, model="gpt-x", client=client)
    abst_call, faith_call = client.chat.completions.create.await_args_list
    for call in (abst_call, faith_call):
        assert set(call.kwargs) == {"model", "reasoning_effort", "response_format", "messages"}
        assert call.kwargs["model"] == "gpt-x" and call.kwargs["reasoning_effort"] == "low"
        assert call.kwargs["response_format"] == {"type": "json_object"}
    assert abst_call.kwargs["messages"][0]["content"] == evaluators.ABSTENTION_PROMPT
    abst_user = abst_call.kwargs["messages"][1]["content"]
    assert "What were sales?" in abst_user and "Sales were $391B." in abst_user and "391,035" not in abst_user
    assert faith_call.kwargs["messages"][0]["content"] == evaluators.FAITHFULNESS_PROMPT
    faith_user = faith_call.kwargs["messages"][1]["content"]
    assert evaluators.build_judge_context(_rag_chunks()) in faith_user


async def test_malformed_judge_json_retries_once_then_null_with_error():
    client = _judge_client("not json", '{"abstained": "maybe"}')
    result = await evaluators.abstention("q?", "Some answer.", answerable=True, client=client)
    assert client.chat.completions.create.await_count == 2
    assert result["abstained"] is None and result["abstention_correct"] is None
    assert result["judge_error"] and "abstained" in result["judge_error"]

    client = _judge_client("{oops", {"supported_claims": "3"})
    result = await evaluators.faithfulness("q?", "Answer [1].", _rag_chunks(), True, client=client)
    assert client.chat.completions.create.await_count == 2
    assert result["score"] is None and result["judge_error"]


async def test_malformed_then_valid_uses_retry():
    client = _judge_client("{bad", {"supported_claims": 3, "unsupported_claims": 1, "unsupported": ["x"]})
    result = await evaluators.faithfulness("q?", "Answer [1].", _rag_chunks(), True, client=client)
    assert result["score"] == 0.75 and result["judge_error"] is None
    assert result["raw"]["unsupported"] == ["x"]


async def test_judge_api_error_counts_as_failed_attempt():
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("rate limited"))
    result = await evaluators.abstention("q?", "Answer.", answerable=True, client=client)
    assert client.chat.completions.create.await_count == 2
    assert result["abstained"] is None and "rate limited" in result["judge_error"]


async def test_faithfulness_skipped_without_rag_or_output():
    client = _judge_client()
    assert (await evaluators.faithfulness("q?", "Answer.", _rag_chunks(), False, client=client))["score"] is None
    assert (await evaluators.faithfulness("q?", "  ", _rag_chunks(), True, client=client))["score"] is None
    client.chat.completions.create.assert_not_called()


async def test_faithfulness_zero_claims_is_null():
    client = _judge_client({"supported_claims": 0, "unsupported_claims": 0, "unsupported": []})
    result = await evaluators.faithfulness("q?", "Hello.", _rag_chunks(), True, client=client)
    assert result["score"] is None and result["judge_error"] is None


# Regression (plan A22): smoke q005 is unanswerable. The judge counted its abstention
# sentence as an unsupported claim and scored it 0.0, which dragged the smoke mean to 0.8.
Q005_QUESTION = "How many iPhone units did Apple sell in fiscal 2026?"
Q005_ANSWER = (
    "The document chunks provided do not contain specific information about the number of iPhone units sold "
    "by Apple in fiscal 2026. They do provide data on the net sales revenue from iPhones, which was $254,098 "
    "million for the year 2026 [1], [2]. However, without additional data on the average selling price per unit, "
    "it is not possible to calculate the exact number of units sold. If you require detailed unit sales data, it "
    "may be necessary to consult additional sources or specific sections of Apple's financial disclosures that "
    "focus on unit sales metrics."
)
Q005_OLD_JUDGE_REPLY = {
    "supported_claims": 0, "unsupported_claims": 1,
    "unsupported": ["The document chunks provided do not contain specific information about the number of "
                    "iPhone units sold by Apple in fiscal 2026."],
}


async def test_faithfulness_skips_unanswerable_q005_without_judge_call():
    client = _judge_client(Q005_OLD_JUDGE_REPLY)
    result = await evaluators.faithfulness(Q005_QUESTION, Q005_ANSWER, _rag_chunks(), True,
                                           answerable=False, client=client)
    client.chat.completions.create.assert_not_called()
    assert result == {"score": None, "judge_error": None, "raw": None}


async def test_faithfulness_still_judges_all_claims_when_answerable():
    # The same text on an answerable question is still judged, and every claim counts.
    client = _judge_client({"supported_claims": 1, "unsupported_claims": 1, "unsupported": ["x"]})
    result = await evaluators.faithfulness(Q005_QUESTION, Q005_ANSWER, _rag_chunks(), True,
                                           answerable=True, client=client)
    assert client.chat.completions.create.await_count == 1
    assert result["score"] == 0.5


def test_faithfulness_prompt_does_not_count_abstention_statements():
    prompt = evaluators.FAITHFULNESS_PROMPT
    assert "ignore abstention statements" in prompt
    assert "not reported, not in the documents" in prompt
    assert "neither supported nor unsupported" in prompt
    assert "Judge every other claim" in prompt


def test_judge_prompt_sha256():
    shas = evaluators.judge_prompt_sha256()
    assert shas == {
        "faithfulness": hashlib.sha256(evaluators.FAITHFULNESS_PROMPT.encode()).hexdigest(),
        "abstention": hashlib.sha256(evaluators.ABSTENTION_PROMPT.encode()).hexdigest(),
    }


# ── retrieval_outcome (test 23a) ───────────────────────────────────────────

Q_A = "Total net sales were 391,035 million for the fiscal year ended September 28, 2024"
Q_B = "Microsoft Cloud revenue increased 23 percent to 137.4 billion in fiscal year 2024"
OK_RETRIEVAL = {"step_key": "step_0", "tool_name": "document_retrieval", "status": "ok"}


def _evidence(*quotes):
    return [{"document": "D.htm", "answer_quote": q, "answer_pages": None} for q in quotes]


def test_outcome_routed_away_when_only_stubbed_tool_ran():
    tools = [{"step_key": "step_0", "tool_name": "financial_data", "status": "error"}]
    assert evaluators.retrieval_outcome(tools, [], _evidence(Q_A)) == "routed_away"


def test_outcome_routed_away_with_no_plan():
    assert evaluators.retrieval_outcome([], [], _evidence(Q_A)) == "routed_away"


def test_outcome_routed_away_when_retrieval_errored():
    tools = [{**OK_RETRIEVAL, "status": "error"}]
    assert evaluators.retrieval_outcome(tools, [{"content": Q_A}], _evidence(Q_A)) == "routed_away"


def test_outcome_retrieval_empty():
    assert evaluators.retrieval_outcome([OK_RETRIEVAL], [], _evidence(Q_A)) == "retrieval_empty"


def test_outcome_retrieval_miss_when_one_item_missing():
    chunks = [{"content": "Intro. " + Q_A}, {"content": "unrelated"}]
    assert evaluators.retrieval_outcome([OK_RETRIEVAL], chunks, _evidence(Q_A, Q_B)) == "retrieval_miss"


def test_outcome_retrieval_hit_and_top10_window():
    chunks = [{"content": Q_A}, {"content": f"prefix {Q_B} suffix"}]
    assert evaluators.retrieval_outcome([OK_RETRIEVAL], chunks, _evidence(Q_A, Q_B)) == "retrieval_hit"
    late = [{"content": "filler"}] * 10 + [{"content": Q_A}]
    assert evaluators.retrieval_outcome([OK_RETRIEVAL], late, _evidence(Q_A)) == "retrieval_miss"


def test_outcome_rates_exclude_routed_away_from_given_routed():
    outcomes = ["routed_away", "routed_away", "retrieval_empty", "retrieval_miss", "retrieval_hit"]
    rates = evaluators.outcome_rates(outcomes)
    assert rates["routed_away_rate"] == 0.4
    assert rates["retrieval_empty_rate"] == 0.2
    assert rates["retrieval_miss_rate"] == 0.2
    assert rates["retrieval_hit_rate"] == 0.2
    assert rates["retrieval_miss_rate_given_routed"] == pytest.approx(1 / 3)
    assert evaluators.outcome_rates(["routed_away"])["retrieval_miss_rate_given_routed"] is None
    assert evaluators.outcome_rates([])["routed_away_rate"] is None


# ── Judge model settings (model-migration spec D4, R7.1) ─────────────────────

async def test_judge_defaults_come_from_settings():
    client = _judge_client({"abstained": False})
    await evaluators.abstention("q?", "Sales were $391B.", answerable=True, client=client)
    kwargs = client.chat.completions.create.await_args.kwargs
    assert set(kwargs) == {"model", "reasoning_effort", "response_format", "messages"}
    assert (kwargs["model"], kwargs["reasoning_effort"]) == ("gpt-6-luna", "low")


async def test_judge_temperature_sent_only_when_set(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "JUDGE_TEMPERATURE", 0.0)
    monkeypatch.setattr(settings, "JUDGE_MODEL", "gpt-5.4-mini")
    client = _judge_client({"abstained": False})
    await evaluators.abstention("q?", "Sales were $391B.", answerable=True, client=client)
    kwargs = client.chat.completions.create.await_args.kwargs
    assert kwargs["temperature"] == 0.0 and kwargs["model"] == "gpt-5.4-mini"
