"""Reranker config validation at startup (plan S5-5, X3/X4; spec req 25, D10)."""
import re
import sys
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from structlog.testing import capture_logs

from app import main
from app.config import settings
from app.services.rerankers import RerankConfigError
from app.services.rerankers.registry import LOCAL_EXTRA_MESSAGE
from evals import run_answers, run_retrieval


@pytest.fixture(autouse=True)
def _keep_test_logging(monkeypatch):
    # The real setup_logging would replace capture_logs' structlog config for later tests.
    monkeypatch.setattr(main, "setup_logging", lambda: None)


@pytest.fixture
def voyage_without_key(monkeypatch):
    monkeypatch.setattr(settings, "RERANK_PROVIDER", "voyage")
    monkeypatch.setattr(settings, "RERANK_MODEL", "rerank-3")
    monkeypatch.setattr(settings, "VOYAGE_API_KEY", "")


async def test_lifespan_refuses_to_start_on_invalid_config(voyage_without_key, monkeypatch):
    # X3: CRITICAL rerank_config_invalid, then the error; no DB query (detection never runs).
    detect = AsyncMock()
    monkeypatch.setattr(main, "_detect_pgvector", detect)
    with capture_logs() as logs, pytest.raises(RerankConfigError, match="needs VOYAGE_API_KEY"):
        async with main.lifespan(FastAPI()):
            pytest.fail("the app must not start")
    critical = [e for e in logs if e["event"] == "rerank_config_invalid"]
    assert critical and critical[0]["log_level"] == "critical"
    assert critical[0]["message"] == "RERANK_PROVIDER=voyage needs VOYAGE_API_KEY"
    detect.assert_not_awaited()


async def test_lifespan_refuses_local_without_the_extra(monkeypatch):
    # The extra is simulated as missing; sentence_transformers is never imported.
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    monkeypatch.setattr(settings, "RERANK_PROVIDER", "local")
    detect = AsyncMock()
    monkeypatch.setattr(main, "_detect_pgvector", detect)
    with capture_logs() as logs, pytest.raises(RerankConfigError, match=re.escape(LOCAL_EXTRA_MESSAGE)):
        async with main.lifespan(FastAPI()):
            pytest.fail("the app must not start")
    assert [e["message"] for e in logs if e["event"] == "rerank_config_invalid"] == [LOCAL_EXTRA_MESSAGE]
    detect.assert_not_awaited()


async def test_lifespan_starts_with_the_default_passthrough(monkeypatch):
    detect = AsyncMock()
    monkeypatch.setattr(main, "_detect_pgvector", detect)
    for name in ("OPENAI_API_KEY", "CLERK_SECRET_KEY", "CLERK_JWKS_URL"):
        monkeypatch.setattr(settings, name, getattr(settings, name) or "set-for-test")
    with capture_logs() as logs:
        async with main.lifespan(FastAPI()):
            pass
    assert not [e for e in logs if e["event"] == "rerank_config_invalid"]
    detect.assert_awaited_once()


@pytest.mark.parametrize("runner, argv", [
    (run_retrieval, ["--smoke", "--offline", "--no-trace"]),
    (run_answers, ["--smoke", "--no-trace", "--no-langsmith"]),
])
def test_runners_exit_2_after_bootstrap(voyage_without_key, monkeypatch, capsys, runner, argv):
    # X4: validation runs after bootstrap() and before any run.
    order = []
    monkeypatch.setattr(runner, "bootstrap", lambda **kw: order.append("bootstrap"))

    async def never(args):
        order.append("run")
        return 0

    monkeypatch.setattr(runner, "_main", never)
    with pytest.raises(SystemExit) as exc:
        runner.main(argv)
    assert exc.value.code == 2 and order == ["bootstrap"]
    assert "error: RERANK_PROVIDER=voyage needs VOYAGE_API_KEY" in capsys.readouterr().err
