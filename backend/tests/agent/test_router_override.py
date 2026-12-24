"""Router keyword override matches whole words (agent v2 Q6; plan A6, P3-8).

The override (fetch-like verb plus a filing word, classified ``complex`` without an LLM
call) used substring tests, so "target" contained "get" and "second" contained "sec".
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import router
from evals.evaluators import router_override_predicate

GOLDEN = Path(__file__).resolve().parents[2] / "evals" / "golden" / "v1.jsonl"


async def _overridden(query: str) -> bool:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content="simple"))]
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=response)
    state = {"query": query, "conversation_id": "c", "has_uploaded_documents": True, "conversation_summary": "",
             "recent_messages": []}
    with patch("app.agent.router.openai_client", client):
        result = await router.router_node(state)
    return client.chat.completions.create.await_count == 0 and result == {"classification": "complex"}


@pytest.mark.parametrize("query", [
    "What is the target operating margin in the 10-K?",  # "get" inside "target"
    "What budget does the annual report give?",  # "get" inside "budget"
    "Do not forget the filing date",  # "get" inside "forget"
    "Fetch the second quarter numbers",  # "sec" inside "second"
    "Download the section on leases",  # "sec" inside "section"
    "Get the sector outlook",  # "sec" inside "sector"
    "Pull the security holdings",  # "sec" inside "security"
    "What did the 10-K say about document retrieval?",  # "retrieval" is not a listed inflection
])
async def test_substrings_no_longer_trigger(query):
    assert router_override_predicate(query) is False
    assert await _overridden(query) is False


@pytest.mark.parametrize("query", [
    "Fetch Apple's 10-K", "It fetches the filing", "fetched the annual report", "fetching the filings",
    "Get the 10k", "gets the SEC record", "getting the EDGAR filing", "Download the 10-Ks",
    "downloads annual reports", "downloaded the earnings transcript", "downloading earnings transcripts",
    "Retrieve the 10-K", "retrieves the filing", "retrieved the 10ks", "retrieving the SEC filing",
    "Pull the 10-K", "pulls the filing", "pulled the annual report", "pulling the edgar record",
])
async def test_listed_inflections_trigger(query):
    assert router_override_predicate(query) is True
    assert await _overridden(query) is True


def test_predicate_matches_no_golden_question():
    questions = [json.loads(line)["question"] for line in GOLDEN.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(questions) == 60
    assert [q for q in questions if router_override_predicate(q)] == []


def test_router_patterns_equal_the_evaluator_copy():
    from evals import evaluators

    for name in ("_OVERRIDE_FETCH_RE", "_OVERRIDE_DOCS_RE"):
        mine, theirs = getattr(router, name), getattr(evaluators, name)
        assert (mine.pattern, mine.flags) == (theirs.pattern, theirs.flags)
    # Still a copy (P3-8): the evaluators module does not import the router.
    source = Path(evaluators.__file__).read_text(encoding="utf-8")
    assert "app.agent.router" not in source and "app.agent import router" not in source


def test_router_prompt_unchanged():
    # T1 pins it too; the override change must not touch the prompt.
    from tests.agent.test_agent_v1_parity import EXPECTED

    assert hashlib.sha256(router._SYSTEM_PROMPT.encode("utf-8")).hexdigest() == EXPECTED["prompt_sha256"]["router"]
