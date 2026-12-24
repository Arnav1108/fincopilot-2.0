"""Agent v2 prompt pins and hygiene (spec R6c, D-P3-8; plan A8, Appendix B/C; T10).

No new prompt text may share a 30-character window (case-insensitive) with a
``golden/v1.jsonl`` question, or name a corpus company or ticker. For planner v2 and
selector v2 only the lines that are not in v1 are checked (their v1 examples name
Apple and Microsoft; A8).
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from app.agent import grounding, planner, query_understanding, synthesizer, tool_selector

GOLDEN = Path(__file__).resolve().parents[2] / "evals" / "golden"
QUESTIONS = [json.loads(line)["question"].lower()
             for line in (GOLDEN / "v1.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
TICKERS = sorted({c["ticker"] for c in json.loads((GOLDEN / "corpus.json").read_text(encoding="utf-8"))})
NAMES = ["Apple", "Microsoft", "NVIDIA", "JPMorgan", "Chase", "Exxon", "ExxonMobil"]
_CORPUS_RE = re.compile(r"\b(" + "|".join(map(re.escape, TICKERS + NAMES)) + r")\b", re.IGNORECASE)
WINDOW = 30


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def shared_windows(text: str) -> list[str]:
    low = text.lower()
    return sorted({low[i:i + WINDOW] for i in range(len(low) - WINDOW + 1)
                   if any(low[i:i + WINDOW] in q for q in QUESTIONS)})


def new_lines(v2: str, v1: str) -> str:
    old = set(v1.splitlines())
    return "\n".join(line for line in v2.splitlines() if line not in old)


def prompts() -> dict[str, str]:
    """Every v2 prompt constant, whole (SHA-pinned); later steps add theirs."""
    return {
        "rewriter": query_understanding._SYSTEM_PROMPT_REWRITER,
        "planner_v2": planner._SYSTEM_PROMPT_V2,
        "selector_v2": tool_selector._SYSTEM_PROMPT_V2,
        "rag_v2": synthesizer._SYSTEM_PROMPT_RAG_V2,
        "repair": grounding._GROUNDING_REPAIR_PROMPT,
    }


def checked_prompts() -> dict[str, str]:
    """The text T10 covers: whole new prompts, and for planner/selector v2 the lines not in v1 (A8)."""
    out = prompts()
    out["planner_v2"] = new_lines(planner._SYSTEM_PROMPT_V2, planner._SYSTEM_PROMPT)
    out["selector_v2"] = new_lines(tool_selector._SYSTEM_PROMPT_V2, tool_selector._SYSTEM_PROMPT)
    return out


PINNED_SHA256 = {
    "rewriter": "366c80f4a0ed75bc8bd0473b09939d75c9c69bd84aeb06722bde46d49947eb75",
    "planner_v2": "de35db036580267cf1de0fa8efd9e7fa8bff9205661feb1ff2ca6885eb3c0f33",
    "selector_v2": "99b7ce169c0cff89419ceea00d201b5d049557b8a5cc0353fa3e69ab7d0b740f",
    "rag_v2": "0fe44bbfc56a031a8c4cf03daaaaa0e60cfcdf36a5f0884eb4d1c52654fea8a3",
    "repair": "ed32638422a926c46b4991cde786e32d79977c7a3e87c9b2d5f4072b60d57837",
}


def test_golden_and_corpus_are_loaded():
    assert len(QUESTIONS) == 60
    assert TICKERS == ["AAPL", "JPM", "MSFT", "NVDA", "XOM"]


@pytest.mark.parametrize("name", sorted(PINNED_SHA256))
def test_prompt_sha_pinned(name):
    assert _sha(prompts()[name]) == PINNED_SHA256[name]


@pytest.mark.parametrize("name", sorted(PINNED_SHA256))
def test_t10_no_golden_window(name):
    assert shared_windows(checked_prompts()[name]) == []


@pytest.mark.parametrize("name", sorted(PINNED_SHA256))
def test_t10_no_corpus_company_or_ticker(name):
    assert _CORPUS_RE.findall(checked_prompts()[name]) == []


def test_t10_checker_catches_a_golden_window_and_a_name():
    q001 = QUESTIONS[0]
    assert shared_windows(f"prefix {q001[5:40]} suffix")
    assert _CORPUS_RE.findall("compare aapl with Exxon")
    assert not _CORPUS_RE.findall("purchase pineapple")


def test_rewriter_prompt_has_no_hyde():
    # Q5: no HyDE input line or output key.
    text = query_understanding._SYSTEM_PROMPT_REWRITER
    assert "hyde" not in text.lower()
    assert '"keyword_queries": [string]' in text


# ── Planner and selector v2 (R24, R26; Appendix C) ───────────────────────────

def _changed(v2: str, v1: str) -> tuple[list[str], list[str]]:
    a, b = v1.splitlines(), v2.splitlines()
    return [line for line in b if line not in a], [line for line in a if line not in b]


def test_planner_v2_is_v1_with_the_spec_edits_only():
    added, removed = _changed(planner._SYSTEM_PROMPT_V2, planner._SYSTEM_PROMPT)
    assert [line[:40] for line in removed] == ["- document_retrieval: Search the user's "]
    assert len(added) == 11 and added[0].startswith("- document_retrieval: Search the user's ingested documents (")
    assert sum(line.startswith("  - ") for line in added) == 6
    assert "50-200 chars" not in planner._SYSTEM_PROMPT_V2
    assert '"the quarter ended March 31, 2026"' in planner._SYSTEM_PROMPT_V2  # Appendix C


def test_selector_v2_is_v1_with_the_tool_line_one_rule_and_two_examples():
    added, removed = _changed(tool_selector._SYSTEM_PROMPT_V2, tool_selector._SYSTEM_PROMPT)
    assert len(removed) == 1 and "routed as complex" in removed[0]
    assert len(added) == 4 and added[0].startswith("- document_retrieval: ")
    assert added[1].startswith("- If the question compares two or more companies, still select document_retrieval once")
    assert all(line.startswith('Query: "[has_documents: true]') for line in added[2:])
    assert "routed as complex" not in tool_selector._SYSTEM_PROMPT_V2  # F-P3-05


@pytest.mark.parametrize("v2", [planner._SYSTEM_PROMPT_V2, tool_selector._SYSTEM_PROMPT_V2])
def test_v2_prompts_never_name_the_replaced_golden_phrases(v2):
    for phrase in ("full-time equivalent employees", "provision for credit losses", "September 30, 2026"):
        assert phrase not in v2
