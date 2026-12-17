import os
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import router
from app.api.v1.router import router as v1_router
from app.config import settings
from app.logging import setup_logging
from app.middleware.logging import RequestLoggingMiddleware
from app.services.rerankers import RerankConfigError, validate_rerank_config

logger = structlog.get_logger(__name__)


async def _detect_pgvector() -> None:
    """Spec req 37 / R9: read pgvector's version once at startup. A failure is logged,
    not fatal: the first retrieve then detects it on its own session."""
    from app.database import AsyncSessionFactory
    from app.services.retrieval import detect_pgvector

    try:
        async with AsyncSessionFactory() as db:
            await detect_pgvector(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pgvector_detection_failed", error=type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    os.environ["LANGCHAIN_API_KEY"] = settings.LANGSMITH_API_KEY
    os.environ["LANGCHAIN_TRACING_V2"] = "true" if settings.LANGCHAIN_TRACING_V2 else "false"
    os.environ["LANGCHAIN_PROJECT"] = settings.LANGSMITH_PROJECT

    # Spec req 25 / D10: an invalid reranker config stops startup, before any DB query.
    try:
        validate_rerank_config(settings)
    except RerankConfigError as exc:
        logger.critical("rerank_config_invalid", message=str(exc))
        raise

    REQUIRED = [
        ("OPENAI_API_KEY", "OpenAI API key"),
        ("CLERK_SECRET_KEY", "Clerk secret key"),
        ("CLERK_JWKS_URL", "Clerk JWKS URL"),
    ]
    missing = [label for field, label in REQUIRED if not getattr(settings, field, None)]
    if missing:
        logger.critical("startup_validation_failed", missing_fields=missing)
        raise RuntimeError(
            "Startup validation failed — missing required configuration: "
            + ", ".join(missing)
        )
    logger.info("startup_validation_passed")
    await _detect_pgvector()

    yield


app = FastAPI(title="FinCopilot API", version="2.0.0", lifespan=lifespan, redirect_slashes=False)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestLoggingMiddleware)  # outermost — runs first on every request

app.include_router(router, prefix="/api")
app.include_router(v1_router, prefix="/api/v1")
