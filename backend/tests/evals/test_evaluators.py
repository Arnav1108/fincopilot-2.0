"""Tests for evals.evaluators (spec tests 20-23a)."""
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


def test_implicit_scales_only_for_usd_and_shares():
    assert figure_match("EPS was 6.11", [_fig(6.11, "usd_per_share")], True) == 1
    assert figure_match("15,550 employees", [_fig(15_550_000, "count")], True) == 0
    assert figure_match("15,550 (thousands of shares)", [_fig(15_550_000, "shares")], True) == 1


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
