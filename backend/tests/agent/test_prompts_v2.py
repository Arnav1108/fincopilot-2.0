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

from app.agent import query_understanding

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


def checked_prompts() -> dict[str, str]:
    """Every prompt text T10 covers; later steps add theirs."""
    return {"rewriter": query_understanding._SYSTEM_PROMPT_REWRITER}


PINNED_SHA256 = {
    "rewriter": "366c80f4a0ed75bc8bd0473b09939d75c9c69bd84aeb06722bde46d49947eb75",
}


def test_golden_and_corpus_are_loaded():
    assert len(QUESTIONS) == 60
    assert TICKERS == ["AAPL", "JPM", "MSFT", "NVDA", "XOM"]


@pytest.mark.parametrize("name", sorted(PINNED_SHA256))
def test_prompt_sha_pinned(name):
    assert _sha(checked_prompts()[name]) == PINNED_SHA256[name]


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
