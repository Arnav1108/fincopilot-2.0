"""Tests for evals.run_answers (spec tests 24-28)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import router
from evals.evaluators import router_override_predicate

# ── Router parity, crafted strings (test 24, part; plan A5) ────────────────
# Substring matching makes "target"/"budget" contain "get" and "second"/"sector"/
# "securities" contain "sec". The golden questions are added at G3.
CRAFTED_QUERIES = [
    "What is the target operating margin in the 10-K?",
    "Which second-quarter filing shows higher revenue?",
    "What budget did the SEC approve?",
    "Summarise the second section of the annual report",
    "Get Apple's 10-K",
    "Fetch Microsoft's latest filing",
    "Download the earnings transcript",
    "Retrieve the EDGAR record for NVDA",
    "Pull the 10k for XOM",
    "What was Apple's revenue in fiscal 2024?",
    "How did JPMorgan's net interest income change?",
    "What are the targets for the securities portfolio?",
    "Describe the sector outlook",
    "Which budget items are in the second half?",
    "Did revenue get better year over year?",
    "List the risk factors in the filing",
    "What is the target dividend payout?",
    "Explain the togetherness of segments in the 10-Q",
    "Was there a pullback in capex per the annual report?",
    "How much did Exxon spend on research?",
]


def test_crafted_queries_cover_both_outcomes():
    assert len(CRAFTED_QUERIES) == 20
    outcomes = {router_override_predicate(q) for q in CRAFTED_QUERIES}
    assert outcomes == {True, False}
    assert any(w in q.lower() for q in CRAFTED_QUERIES for w in ("target", "budget"))
    assert any("second" in q.lower() for q in CRAFTED_QUERIES)


async def _router_calls_llm(query: str) -> bool:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content="simple"))]
    create = AsyncMock(return_value=response)
    state = {
        "query": query,
        "conversation_id": "00000000-0000-0000-0000-000000000002",
        "has_uploaded_documents": True,
        "conversation_summary": "",
        "recent_messages": [],
    }
    with patch.object(router.openai_client.chat.completions, "create", create):
        result = await router.router_node(state)
    assert "error" not in result
    if create.await_count == 0:
        assert result == {"classification": "complex"}
    return create.await_count > 0


@pytest.mark.parametrize("query", CRAFTED_QUERIES)
async def test_router_override_parity_crafted(query):
    assert router_override_predicate(query) == (not await _router_calls_llm(query))
