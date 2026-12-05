"""Tests for evals.common: bootstrap, load_manifest, results_path, exit codes (spec test 6)."""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import evals
from app.config import settings
from evals import common

BACKEND_DIR = Path(evals.__file__).resolve().parent.parent

LANGCHAIN_VARS = ("LANGCHAIN_API_KEY", "LANGCHAIN_TRACING_V2", "LANGCHAIN_PROJECT")


@pytest.fixture
def env(monkeypatch):
    """Register the LANGCHAIN_* variables with monkeypatch so bootstrap's writes are undone."""
    for name in LANGCHAIN_VARS:
        monkeypatch.setenv(name, "pre-test")
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "sentinel-ls-key")
    monkeypatch.setattr(settings, "LANGCHAIN_TRACING_V2", True)
    return monkeypatch


@pytest.fixture
def policy_spy(monkeypatch):
    """Never touch the real event loop policy; record what bootstrap would install."""
    spy = MagicMock()
    monkeypatch.setattr(asyncio, "set_event_loop_policy", spy)
    return spy


def _manifest(**overrides):
    data = {
        "version": 1,
        "corpus_sha256": "0" * 64,
        "clerk_user_id": "eval:rag-golden-v1",
        "user_id": "00000000-0000-0000-0000-000000000001",
        "conversation_id": "00000000-0000-0000-0000-000000000002",
        "seeded_at": "2026-12-06T00:00:00Z",
        "documents": {"AAPL_10-K_2024-09-28.htm": "00000000-0000-0000-0000-000000000003"},
        "chunk_counts": {"AAPL_10-K_2024-09-28.htm": 42},
    }
    data.update(overrides)
    return data


# ── exit codes ─────────────────────────────────────────────────────────────

def test_exit_code_constants():
    assert (common.EXIT_OK, common.EXIT_FAILURE, common.EXIT_CONFIG) == (0, 1, 2)


# ── bootstrap ──────────────────────────────────────────────────────────────

def test_bootstrap_exits_2_outside_backend(env, policy_spy, tmp_path):
    env.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        common.bootstrap()
    assert exc.value.code == 2
    # It exits before changing anything.
    assert all(os.environ[name] == "pre-test" for name in LANGCHAIN_VARS)
    policy_spy.assert_not_called()


def test_bootstrap_exits_2_when_only_app_dir_present(env, policy_spy, tmp_path):
    (tmp_path / "app").mkdir()
    env.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        common.bootstrap()
    assert exc.value.code == 2


def test_bootstrap_sets_langchain_vars(env, policy_spy):
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    assert os.environ["LANGCHAIN_API_KEY"] == "sentinel-ls-key"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "true"
    assert os.environ["LANGCHAIN_PROJECT"] == "fincopilot-evals"


def test_bootstrap_ls_project_and_no_trace(env, policy_spy):
    env.chdir(BACKEND_DIR)
    common.bootstrap(ls_project="my-project", no_trace=True)
    assert os.environ["LANGCHAIN_PROJECT"] == "my-project"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "false"


def test_bootstrap_tracing_off_in_settings(env, policy_spy):
    env.setattr(settings, "LANGCHAIN_TRACING_V2", False)
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    assert os.environ["LANGCHAIN_TRACING_V2"] == "false"


def test_bootstrap_sets_selector_policy_on_win32(env, policy_spy):
    class FakeSelectorPolicy:
        pass

    env.setattr(sys, "platform", "win32")
    env.setattr(asyncio, "WindowsSelectorEventLoopPolicy", FakeSelectorPolicy, raising=False)
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    policy_spy.assert_called_once()
    assert isinstance(policy_spy.call_args.args[0], FakeSelectorPolicy)


def test_bootstrap_leaves_policy_alone_off_windows(env, policy_spy):
    env.setattr(sys, "platform", "linux")
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    policy_spy.assert_not_called()


def test_bootstrap_imports_app_models(env, policy_spy):
    imported = []
    real_import = common.importlib.import_module

    def spy(name, *args, **kwargs):
        imported.append(name)
        return real_import(name, *args, **kwargs)

    env.setattr(common.importlib, "import_module", spy)
    env.chdir(BACKEND_DIR)
    common.bootstrap()
    assert "app.models" in imported


# ── load_manifest ──────────────────────────────────────────────────────────

def test_load_manifest_missing_exits_2(tmp_path):
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(tmp_path / "manifest.json")
    assert exc.value.code == 2


def test_load_manifest_invalid_json_exits_2(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(path)
    assert exc.value.code == 2


def test_load_manifest_missing_key_exits_2(tmp_path, capsys):
    data = _manifest()
    del data["chunk_counts"]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(path)
    assert exc.value.code == 2
    assert "chunk_counts" in capsys.readouterr().err


def test_load_manifest_wrong_version_exits_2(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_manifest(version=2)), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        common.load_manifest(path)
    assert exc.value.code == 2


def test_load_manifest_returns_dict(tmp_path):
    data = _manifest()
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert common.load_manifest(path) == data


# ── results_path ───────────────────────────────────────────────────────────

NOW = datetime(2026, 12, 6, 9, 5, 7, tzinfo=timezone.utc)
SHA = "134fe76aabbccddeeff00112233445566778899"


def test_results_path_naming(tmp_path):
    stem = common.results_path("retrieval", out_dir=tmp_path, now=NOW, sha=SHA)
    assert stem == tmp_path / "retrieval-20261206T090507Z-134fe76"
    assert stem.with_suffix(".json").name == "retrieval-20261206T090507Z-134fe76.json"
    assert stem.with_suffix(".md").name == "retrieval-20261206T090507Z-134fe76.md"


def test_results_path_smoke_and_answers(tmp_path):
    stem = common.results_path("answers", smoke=True, out_dir=tmp_path, now=NOW, sha=SHA)
    assert stem.name == "answers-smoke-20261206T090507Z-134fe76"


def test_results_path_converts_to_utc(tmp_path):
    ist = timezone(timedelta(hours=5, minutes=30))
    local = datetime(2026, 12, 6, 14, 35, 7, tzinfo=ist)
    stem = common.results_path("retrieval", out_dir=tmp_path, now=local, sha=SHA)
    assert stem.name == "retrieval-20261206T090507Z-134fe76"


def test_results_path_unknown_sha(tmp_path):
    stem = common.results_path("retrieval", out_dir=tmp_path, now=NOW, sha="unknown")
    assert stem.name == "retrieval-20261206T090507Z-unknown"


def test_results_path_creates_out_dir(tmp_path):
    out = tmp_path / "a" / "b"
    common.results_path("retrieval", out_dir=out, now=NOW, sha=SHA)
    assert out.is_dir()


def test_results_path_rejects_unknown_kind(tmp_path):
    with pytest.raises(ValueError):
        common.results_path("bogus", out_dir=tmp_path, now=NOW, sha=SHA)


def test_results_path_default_sha_is_real_git_sha(tmp_path):
    stem = common.results_path("retrieval", out_dir=tmp_path, now=NOW)
    sha7 = stem.name.rsplit("-", 1)[1]
    full = common.git_sha()
    assert sha7 == (full[:7] if full != "unknown" else "unknown")
