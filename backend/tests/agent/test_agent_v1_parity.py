"""Default parity with 41d4331 (agent-v2 spec R1, T1-T4; plan P3-0).

The fixture was recorded from the unmodified v1 nodes by ``fixtures/_record_agent_v1.py``.
Every later Phase 3 step must leave this file green at the default settings.
"""
from __future__ import annotations

import json
import re

import pytest

from tests.agent.fixtures import _record_agent_v1 as rec

EXPECTED = json.loads(rec.FIXTURE.read_text(encoding="utf-8"))

# The P3-8 override regex (plan A6), so this test can show no fixture query flips under it.
_FETCH = re.compile(r"\b(fetch(es|ed|ing)?|get(s|ting)?|download(s|ed|ing)?|retriev(e|es|ed|ing)|pull(s|ed|ing)?)\b", re.I)
_DOCS = re.compile(r"\b(10-?ks?|annual reports?|earnings transcripts?|sec|edgar|filings?)\b", re.I)
_FLIP_WORDS = ("target", "budget", "second", "section", "sector", "security", "forget")


@pytest.fixture(scope="module")
def actual():
    return rec.record()


def test_fixture_is_the_recorder_output_format(actual):
    assert set(actual) == set(EXPECTED)
    assert rec.dumps(EXPECTED) == rec.FIXTURE.read_text(encoding="utf-8")


def test_t1_v1_prompt_constants_unchanged(actual):
    assert actual["prompt_sha256"] == EXPECTED["prompt_sha256"]
    assert set(EXPECTED["prompt_sha256"]) == {"router", "planner", "tool_selector", "rag", "tools", "llm_only"}


@pytest.mark.parametrize("node", ["router", "planner", "tool_selector"])
def test_t2_node_kwargs_and_outputs_unchanged(actual, node):
    assert actual[node]["kwargs"] == EXPECTED[node]["kwargs"]
    assert len(EXPECTED[node]["kwargs"]) == 1
    assert actual[node]["result"] == EXPECTED[node]["result"]
    assert actual[node]["events"] == EXPECTED[node]["events"]


@pytest.mark.parametrize("case", ["one_step", "three_step", "finder"])
def test_t3_executor_unchanged(actual, case):
    got, want = actual[f"executor_{case}"], EXPECTED[f"executor_{case}"]
    assert set(want["result"]) == {"tool_results", "retrieved_chunks", "reranked_chunks", "rag_used"}
    assert got["result"] == want["result"]
    assert got["retrieval_inputs"] == want["retrieval_inputs"]
    assert got["events"] == want["events"]


def test_t3_finder_follow_up_uses_the_question():
    calls = EXPECTED["executor_finder"]["retrieval_inputs"]
    assert [c["query"] for c in calls] == [rec.QUERIES["finder"]]


@pytest.mark.parametrize("case", ["rag", "tools", "mixed"])
def test_t4_synthesizer_message_and_tokens_unchanged(actual, case):
    got, want = actual[f"synthesizer_{case}"], EXPECTED[f"synthesizer_{case}"]
    assert got["kwargs"] == want["kwargs"]
    assert got["kwargs"][0]["messages"][1]["content"] == want["kwargs"][0]["messages"][1]["content"]
    assert got["events"] == want["events"]
    assert got["result"] == want["result"]
    tokens = [e["token"] for e in want["events"] if e["type"] == "token"]
    assert "".join(tokens) == want["result"]["final_output"]


def test_fixture_queries_do_not_flip_under_the_word_boundary_override():
    from evals.evaluators import router_override_predicate

    for query in rec.QUERIES.values():
        assert not any(w in query.lower() for w in _FLIP_WORDS), query
        assert router_override_predicate(query) == bool(_FETCH.search(query) and _DOCS.search(query)), query


def test_t2_no_rewriter_call_at_defaults():
    # Plan P3-6a: with every setting at its default the rewriter is never called.
    from unittest.mock import AsyncMock, MagicMock, patch

    client = MagicMock()
    client.chat.completions.create = AsyncMock()
    with patch("app.agent.query_understanding.openai_client", client):
        assert rec.record() == EXPECTED
    assert client.chat.completions.create.await_count == 0
