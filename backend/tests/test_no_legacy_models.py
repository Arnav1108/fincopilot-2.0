"""Static guards for the model migration (docs/specs/model-migration.md R7.4, R7.7).

gpt-4o / gpt-4o-mini shut down on 2027-01-14: no backend code may name them, and
no chat call may send the deprecated ``max_tokens``.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PATHS = ["backend/app", "backend/evals", ":!backend/evals/results"]


def _git_grep(pattern: str) -> str:
    try:
        result = subprocess.run(
            ["git", "grep", "-nE", pattern, "--", *PATHS],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
    except FileNotFoundError:  # pragma: no cover - git missing
        pytest.skip("git is not available")
    if result.returncode not in (0, 1):  # 1 = no match
        pytest.fail(f"git grep failed: {result.stderr}")
    return result.stdout


def test_no_legacy_chat_models():
    assert _git_grep(r"gpt-4o") == ""


def test_no_max_tokens_kwarg():
    assert _git_grep(r"max_tokens\s*=") == ""
