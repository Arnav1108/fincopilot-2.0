"""Shared bootstrap and helpers for the eval CLIs.

``bootstrap()`` must be the first call in every entry point, before any
``app.*`` import other than ``app.config`` (spec req 3).
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.metadata
import json
import math
import os
import platform
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# ── Exit codes (spec req 2) ────────────────────────────────────────────────
EXIT_OK = 0  # success
EXIT_FAILURE = 1  # eval, validation or data failure (including any errored question)
EXIT_CONFIG = 2  # configuration or precondition failure

# ── Paths ──────────────────────────────────────────────────────────────────
EVALS_DIR = Path(__file__).resolve().parent
RESULTS_DIR = EVALS_DIR / "results"
DEFAULT_MANIFEST_PATH = Path("evals/golden/manifest.json")
SMOKE_MANIFEST_PATH = Path("evals/golden/manifest.smoke.json")

DEFAULT_LS_PROJECT = "fincopilot-evals"

RESULT_KINDS = ("retrieval", "answers")

# Keys of manifest.json (spec req 19).
MANIFEST_KEYS = (
    "version",
    "corpus_sha256",
    "clerk_user_id",
    "user_id",
    "conversation_id",
    "seeded_at",
    "documents",
    "chunk_counts",
)


def fail(message: str, code: int = EXIT_CONFIG) -> NoReturn:
    """Print ``message`` to stderr and exit with ``code``."""
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def check_rerank_config() -> None:
    """Spec req 25: after ``bootstrap()``, exit 2 with the message on an invalid
    reranker config."""
    from app.config import settings
    from app.services.rerankers import RerankConfigError, validate_rerank_config

    try:
        validate_rerank_config(settings)
    except RerankConfigError as exc:
        fail(str(exc))


def bootstrap(*, ls_project: str | None = None, no_trace: bool = False) -> None:
    """Prepare the process for an eval run (spec reqs 1, 3, 4, 5).

    - Exits 2 unless the working directory is ``backend/`` (holds ``app/`` and ``evals/``).
    - On Windows, installs the selector event loop policy (asyncpg needs it).
    - Sets the three ``LANGCHAIN_*`` variables the way ``app/main.py`` does, with the
      project defaulting to ``fincopilot-evals``; ``no_trace`` turns tracing off.
    - Imports ``app.models`` so every mapper is configured before the first query.
    """
    cwd = Path.cwd()
    if not ((cwd / "app").is_dir() and (cwd / "evals").is_dir()):
        fail(
            f"run eval commands from backend/ (python -m evals.<module>); cwd is {cwd}",
            EXIT_CONFIG,
        )

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    from app.config import settings

    os.environ["LANGCHAIN_API_KEY"] = settings.LANGSMITH_API_KEY
    tracing_on = settings.LANGCHAIN_TRACING_V2 and not no_trace
    os.environ["LANGCHAIN_TRACING_V2"] = "true" if tracing_on else "false"
    os.environ["LANGCHAIN_PROJECT"] = ls_project or DEFAULT_LS_PROJECT

    importlib.import_module("app.models")
    from sqlalchemy.orm import configure_mappers

    configure_mappers()


def load_manifest(path: str | Path = DEFAULT_MANIFEST_PATH) -> dict[str, Any]:
    """Read a seed manifest. Exits 2 if it is missing, unreadable or incomplete."""
    path = Path(path)
    if not path.is_file():
        fail(f"manifest not found: {path} (run `python -m evals.seed_corpus seed` first)")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"manifest unreadable: {path}: {exc}")
    if not isinstance(manifest, dict):
        fail(f"manifest is not a JSON object: {path}")
    missing = [k for k in MANIFEST_KEYS if k not in manifest]
    if missing:
        fail(f"manifest {path} is missing keys: {', '.join(missing)}")
    if manifest["version"] != 1:
        fail(f"manifest {path} has unsupported version {manifest['version']!r}")
    return manifest


async def verify_manifest(db: "AsyncSession", manifest: dict[str, Any]) -> list[str]:
    """Check that the database still holds the seeded corpus the manifest describes.

    Returns one message per problem; an empty list means the DB matches. Runners
    exit 2 on any problem, before making an OpenAI call (spec edge case "manifest
    missing, or DB does not match it"). Per manifest document it checks that the
    row exists in the manifest's user and conversation, has status ``ready``, has
    ``chunk_count`` equal to the manifest's count, and has exactly that many chunk
    rows in the manifest conversation. Every chunk of the manifest conversation must
    also carry the manifest's ``chunker_version`` (1 when the manifest predates it;
    ingestion v2 req 50): one message per document with chunks of another version.
    """
    from sqlalchemy import func, select

    from app.models.document import Document, DocumentChunk, DocumentStatus

    documents = manifest.get("documents") or {}
    chunk_counts = manifest.get("chunk_counts") or {}
    if not documents:
        return ["manifest lists no documents"]
    errors: list[str] = []
    if set(documents) != set(chunk_counts):
        errors.append("manifest documents and chunk_counts list different filenames")

    try:
        user_id = uuid.UUID(str(manifest["user_id"]))
        conversation_id = uuid.UUID(str(manifest["conversation_id"]))
        doc_ids = {name: uuid.UUID(str(doc_id)) for name, doc_id in documents.items()}
    except (KeyError, ValueError) as exc:
        return errors + [f"manifest has an invalid id: {exc}"]

    rows = await db.execute(select(Document).where(Document.id.in_(list(doc_ids.values()))))
    found = {doc.id: doc for doc in rows.scalars()}
    count_rows = await db.execute(
        select(DocumentChunk.document_id, func.count())
        .where(
            DocumentChunk.document_id.in_(list(doc_ids.values())),
            DocumentChunk.conversation_id == conversation_id,
            DocumentChunk.user_id == user_id,
        )
        .group_by(DocumentChunk.document_id)
    )
    actual_counts = {doc_id: n for doc_id, n in count_rows.all()}

    for name in sorted(doc_ids):
        doc_id = doc_ids[name]
        doc = found.get(doc_id)
        if doc is None:
            errors.append(f"{name}: document {doc_id} not found")
            continue
        if doc.user_id != user_id or doc.conversation_id != conversation_id:
            errors.append(f"{name}: document {doc_id} is not in the manifest user/conversation")
        if doc.status != DocumentStatus.ready:
            status = getattr(doc.status, "value", doc.status)
            errors.append(f"{name}: status is {status}, expected ready")
        expected = chunk_counts.get(name)
        if doc.chunk_count != expected:
            errors.append(f"{name}: chunk_count is {doc.chunk_count}, manifest says {expected}")
        actual = actual_counts.get(doc_id, 0)
        if actual != expected:
            errors.append(f"{name}: {actual} chunk rows in the conversation, manifest says {expected}")

    version = manifest.get("chunker_version", 1)
    wrong = await db.execute(
        select(DocumentChunk.document_id, DocumentChunk.chunker_version, func.count())
        .where(DocumentChunk.conversation_id == conversation_id, DocumentChunk.user_id == user_id,
               DocumentChunk.chunker_version != version)
        .group_by(DocumentChunk.document_id, DocumentChunk.chunker_version)
        .order_by(DocumentChunk.document_id, DocumentChunk.chunker_version)
    )
    names = {doc_id: name for name, doc_id in doc_ids.items()}
    for doc_id, found_version, n in wrong.all():
        errors.append(f"{names.get(doc_id, doc_id)}: {n} chunks have chunker_version {found_version}, "
                      f"manifest says {version}")
    return errors


# ── Config snapshot (spec reqs 74-79) ──────────────────────────────────────

DEFAULT_EMBEDDING_HOST = "api.openai.com"


def embedding_base_url_host(base_url: str) -> str:
    """The host of ``EMBEDDING_BASE_URL`` only, never the full URL (it could carry a
    path or credentials); the SDK default host when it is empty (plan S1-6)."""
    if not base_url:
        return DEFAULT_EMBEDDING_HOST
    parts = urlsplit(base_url if "//" in base_url else f"//{base_url}")
    return parts.hostname or DEFAULT_EMBEDDING_HOST

REDACTED = "<redacted>"

# Settings recorded verbatim (spec req 75).
RECORDED_SETTINGS = (
    "HYBRID_SEARCH_ALPHA",
    "FUSION",  # spec req 81 (S3)
    "FTS_MODE",
    # spec req 81 (S5); RERANK_MODEL is recorded resolved, in config_snapshot
    "RERANK_PROVIDER",
    "RERANK_CANDIDATES",
    "RERANK_MAX",
    "RERANK_MIN",
    "RERANK_FLOOR",
    "RERANK_TIMEOUT_S",
    "ROUTER_MODEL",
    "PLANNER_MODEL",
    "TOOL_SELECTOR_MODEL",
    "SYNTHESIZER_MODEL",
    # model-migration spec R5 / A13: recorded, not required by check_results.
    "JUDGE_MODEL",
    "SUMMARY_MODEL",
    "MEMORY_EXTRACTION_MODEL",
    "TITLE_MODEL",
    "REWRITER_MODEL",  # agent v2 R4 (plan P3-1)
    *(
        f"{step}_{name}"
        for name in ("REASONING_EFFORT", "TEMPERATURE")
        # Same order as app.config.STEPS (not imported here: bootstrap runs first).
        for step in ("ROUTER", "PLANNER", "TOOL_SELECTOR", "SYNTHESIZER", "JUDGE", "SUMMARY", "MEMORY_EXTRACTION", "TITLE", "REWRITER")
    ),
)

# Ingestion v2 settings (spec req 51; plan S7-4b). config_snapshot records them in retrieval
# snapshots only; run_answers adds them to the answers config itself from schema 3 (agent v2 R46).
CHUNKER_SETTINGS = (
    "CHUNKER", "RERANK_WITH_HEADER", "FISCAL_FILTER", "RERANK_DOC_MAX_TOKENS", "SYNTH_CHUNK_LABEL",
    "EMBEDDING_BATCH_MAX_TOKENS", "EMBEDDING_INPUT_MAX_TOKENS",
)

# Agent v2 settings that are not models (spec R46 as amended: no QUERY_HYDE, Q5; no
# GROUNDING_ON_FAIL, Q3). Recorded, with CHUNKER_SETTINGS, in answers config from schema 3;
# the rewriter's model, effort and temperature are in RECORDED_SETTINGS.
PHASE3_SETTINGS = (
    "QUERY_REWRITE", "QUERY_ENTITY_SPLIT", "QUERY_REWRITE_MAX_VARIANTS", "QUERY_VARIANT_DEPTH",
    "QUERY_UNDERSTAND_TIMEOUT_S", "QUERY_MAX_CONCURRENCY", "RETRIEVAL_CALLS_MAX", "RETRIEVAL_MERGE", "AGENT_TOP_K",
    "AGENT_PROMPTS", "SYNTH_PROMPT", "SYNTH_CHUNK_CAP", "SYNTH_RETRIEVAL_JSON", "SYNTH_TOOL_JSON_MAX_CHARS",
    "SOURCES_MATCH_SYNTH", "GROUNDING_CHECKS",
)


def nearest_rank(ordered: list[int], pct: float) -> int | None:
    """The nearest-rank percentile of an ascending list, or None when it is empty."""
    if not ordered:
        return None
    return ordered[max(1, math.ceil(pct / 100 * len(ordered))) - 1]


async def chunker_snapshot(db: "AsyncSession", manifest: dict[str, Any], conversation_id: uuid.UUID) -> dict[str, Any]:
    """The chunker keys of a retrieval snapshot (spec req 51).

    ``chunker_config`` is read from the manifest, never from the environment: it is the
    configuration the corpus was built with (null for a manifest that predates it).
    ``chunker_versions_in_scope`` counts the conversation's chunks per version (JSON keys
    are strings). Corpus stats count cl100k tokens of each chunk's stored ``content``.
    """
    import tiktoken
    from sqlalchemy import func, select

    from app.config import settings
    from app.ingestion.v2.chunker import header_format_sha256
    from app.models.document import DocumentChunk

    out: dict[str, Any] = {name: getattr(settings, name) for name in CHUNKER_SETTINGS}
    in_conversation = DocumentChunk.conversation_id == conversation_id
    versions = await db.execute(
        select(DocumentChunk.chunker_version, func.count()).where(in_conversation)
        .group_by(DocumentChunk.chunker_version).order_by(DocumentChunk.chunker_version)
    )
    out["chunker_versions_in_scope"] = {str(version): n for version, n in versions.all()}
    out["chunker_config"] = manifest.get("chunker_config")
    out["header_format_sha256"] = header_format_sha256()
    rows = (await db.execute(select(DocumentChunk.content, DocumentChunk.chunk_type).where(in_conversation))).all()
    enc = tiktoken.get_encoding("cl100k_base")
    tokens = sorted(len(enc.encode(content, disallowed_special=())) for content, _ in rows)
    n = len(tokens)
    out["corpus_stats"] = {
        "chunks": n,
        "tokens_mean": round(sum(tokens) / n, 1) if n else None,
        "tokens_p95": nearest_rank(tokens, 95),
        "tokens_max": tokens[-1] if n else None,
        "table_chunk_share": round(sum(1 for _, kind in rows if kind == "table") / n, 4) if n else None,
    }
    return out


# Settings whose values must never appear in any eval output (spec reqs 7, 79).
SECRET_SETTINGS = (
    "DATABASE_URL",
    "REDIS_URL",
    "OPENAI_API_KEY",
    "LANGSMITH_API_KEY",
    "SEC_EDGAR_CONTACT_EMAIL",
    "CLERK_SECRET_KEY",
    "CLERK_WEBHOOK_SECRET",
    "TAVILY_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "SERPER_API_KEY",
    "EMBEDDING_API_KEY",
    "VOYAGE_API_KEY",  # spec req 82 (S5)
    "COHERE_API_KEY",
)

HNSW_INDEX_NAMES = ("ix_document_chunks_embedding_hnsw", "ix_document_chunks_embedding")

# Constant unit query vector for the EXPLAIN statement (spec reqs 77, 80).
_EXPLAIN_QUERY_VECTOR = [1.0] + [0.0] * 1535
# Plan A9: the dense leg of run_retrieval's top_k=10 call is the one explained.
_EXPLAIN_TOP_K = 10
# The 1536-float literal is replaced in the stored plan text; it carries no information.
_VECTOR_LITERAL_RE = re.compile(r"'\[[-0-9.,e ]{100,}\]'")


def redact_secrets(value: Any) -> Any:
    """Return ``value`` with every secret setting value replaced by ``<redacted>``.

    Walks dicts, lists and tuples; replaces any occurrence of a non-empty secret
    value inside a string (spec req 7).
    """
    from app.config import settings

    secrets = sorted(
        {str(getattr(settings, name, "") or "") for name in SECRET_SETTINGS} - {""},
        key=len,
        reverse=True,
    )

    def scrub(item: Any) -> Any:
        if isinstance(item, str):
            for secret in secrets:
                if secret in item:
                    item = item.replace(secret, REDACTED)
            return item
        if isinstance(item, dict):
            return {scrub(k): scrub(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [scrub(v) for v in item]
        return item

    return scrub(value)


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)


def file_sha256(path: str | Path) -> str | None:
    """Hex SHA-256 of a file's bytes, or ``None`` if it cannot be read."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _golden_question_count(path: str | Path) -> int | None:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return sum(1 for line in text.splitlines() if line.strip())


def git_dirty() -> bool | None:
    """True if ``git status --porcelain`` prints anything; ``None`` if git fails."""
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(out.stdout.strip())


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def dense_leg_limit(top_k: int = _EXPLAIN_TOP_K) -> int:
    """The dense leg's LIMIT for a ``top_k`` call under the current ``FUSION``."""
    from app.config import settings
    from app.services.retrieval import DENSE_K, LINEAR_POOL_MULTIPLIER

    return top_k * LINEAR_POOL_MULTIPLIER if settings.FUSION == "linear" else DENSE_K


def dense_leg_statement(user_id: uuid.UUID, conversation_id: uuid.UUID):
    """``retrieval.dense_leg_statement`` itself (spec req 80: one source), with the
    constant unit query vector and the limit of the top_k=10 call (plan A9)."""
    from app.services import retrieval

    return retrieval.dense_leg_statement(
        user_id, conversation_id, _EXPLAIN_QUERY_VECTOR, limit=dense_leg_limit()
    )


def ef_search_applied() -> int:
    """The ``hnsw.ef_search`` the prelude applies for the explained call (spec req 28)."""
    from app.services.retrieval import HNSW_EF_SEARCH

    return max(HNSW_EF_SEARCH, dense_leg_limit())


async def _explain(db: "AsyncSession", user_id: uuid.UUID, conversation_id: uuid.UUID) -> str:
    """EXPLAIN (never ANALYZE) the dense leg after the prelude's ``set_config`` calls,
    in a savepoint that is rolled back, so the session keeps its own settings."""
    from app.services import retrieval

    iterative = await retrieval._iterative_scan_available(db)
    conn = await db.connection()
    sql = str(dense_leg_statement(user_id, conversation_id).compile(
        dialect=conn.dialect, compile_kwargs={"literal_binds": True}
    ))
    savepoint = await db.begin_nested()
    try:
        await db.execute(retrieval._prelude_statement(
            user_id, conversation_id, ef_search=ef_search_applied(), iterative_scan=iterative
        ))
        result = await conn.exec_driver_sql("EXPLAIN " + sql)
        plan = "\n".join(str(row[0]) for row in result.all())
    finally:
        await savepoint.rollback()
    return _VECTOR_LITERAL_RE.sub("'<unit query vector>'", plan)


async def _scalar_or_error(db: "AsyncSession", sql: str) -> Any:
    """Run one scalar query inside a savepoint; return its value or the error string."""
    from sqlalchemy import text

    try:
        async with db.begin_nested():
            return (await db.execute(text(sql))).scalar()
    except Exception as exc:  # noqa: BLE001 - recorded, not raised (spec req 76)
        return f"error: {exc}"


async def config_snapshot(
    db: "AsyncSession",
    *,
    runner: str,
    cli_args: Any,
    golden_path: str | Path,
    manifest_path: str | Path,
) -> dict[str, Any]:
    """Everything needed to reproduce or compare a run (spec reqs 7, 74-79; plan A4).

    ``runner`` is ``"retrieval"`` or ``"answers"``. ``cli_args`` is the parsed argparse
    namespace or a dict; ``run_answers`` adds the derived ``stubbed_tools`` and
    ``not_registered`` to it (plan O4). Read-only: it runs EXPLAIN (never ANALYZE),
    ``SHOW`` and ``SELECT`` statements only. Secret setting values are redacted from
    the whole result.
    """
    from sqlalchemy import func, select

    from app.config import settings
    from app.models.document import Document, DocumentChunk

    if runner not in RESULT_KINDS:
        raise ValueError(f"runner must be one of {RESULT_KINDS}, got {runner!r}")
    args = _jsonable(vars(cli_args) if not isinstance(cli_args, dict) else cli_args)
    manifest = load_manifest(manifest_path)
    user_id = uuid.UUID(str(manifest["user_id"]))
    conversation_id = uuid.UUID(str(manifest["conversation_id"]))

    snapshot: dict[str, Any] = {
        "runner": runner,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": git_sha(),
        "git_dirty": git_dirty(),
        "python_version": platform.python_version(),
        "langsmith_version": _package_version("langsmith"),
    }
    snapshot.update({name: getattr(settings, name) for name in RECORDED_SETTINGS})
    snapshot["embedding_model"] = settings.EMBEDDING_MODEL_ID
    snapshot["embedding_base_url_host"] = embedding_base_url_host(settings.EMBEDDING_BASE_URL)
    snapshot["EMBEDDING_BATCH_SIZE"] = settings.EMBEDDING_BATCH_SIZE
    for key in ("model", "judge_model"):
        if key in args:
            snapshot[key] = args[key]
    snapshot["smoke"] = bool(args.get("smoke", False))
    snapshot["offline"] = bool(args.get("offline", False))  # spec reqs 81 (S1), 91d
    if runner == "answers":
        snapshot["live_tools"] = bool(args.get("live_tools", False))
        snapshot["stubbed_tools"] = sorted(args.get("stubbed_tools") or [])
        snapshot["not_registered"] = sorted(args.get("not_registered") or [])

    # EXPLAIN first: it loads the vector library in this session, so the SHOW below
    # sees pgvector's hnsw.ef_search setting (the session default: the prelude's
    # set_config ran in a rolled-back savepoint).
    from app.services import retrieval

    dense_leg = await _explain(db, user_id, conversation_id)
    snapshot["explain"] = {
        "dense_leg": dense_leg,
        "uses_hnsw": any(name in dense_leg for name in HNSW_INDEX_NAMES),
    }
    snapshot["hnsw_ef_search"] = await _scalar_or_error(db, "SHOW hnsw.ef_search")
    # Spec req 81 (S3).
    snapshot["retrieval_version"] = "v2"
    snapshot["linear_pool_multiplier"] = retrieval.LINEAR_POOL_MULTIPLIER
    snapshot["dense_k"] = retrieval.DENSE_K
    snapshot["fts_k"] = retrieval.FTS_K
    snapshot["rrf_k"] = retrieval.RRF_K
    snapshot["hnsw_ef_search_applied"] = ef_search_applied()
    snapshot["hnsw_iterative_scan"] = (
        "strict_order" if await retrieval._iterative_scan_available(db) else "unavailable"
    )
    from app.services.fts_terms import STOPLIST_SHA256

    snapshot["fts_stoplist_sha256"] = STOPLIST_SHA256  # plan A4: null in S3, filled in S4-2
    # Spec req 81 (S5): the effective model and whether the instruction is sent.
    from app.services.rerankers import RERANK_INSTRUCTION_SHA256, get_reranker
    from app.services.rerankers.registry import effective_model

    snapshot["RERANK_MODEL"] = effective_model(settings)
    snapshot["rerank_instruction_sha256"] = RERANK_INSTRUCTION_SHA256
    snapshot["rerank_supports_instruction"] = bool(get_reranker(settings).supports_instruction)
    snapshot["pgvector_version"] = await _scalar_or_error(
        db, "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
    )
    snapshot["document_count"] = (
        await db.execute(
            select(func.count()).select_from(Document).where(Document.conversation_id == conversation_id)
        )
    ).scalar_one()
    snapshot["chunk_count"] = (
        await db.execute(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.conversation_id == conversation_id)
        )
    ).scalar_one()
    if runner == "retrieval":
        snapshot.update(await chunker_snapshot(db, manifest, conversation_id))

    snapshot["golden_sha256"] = file_sha256(golden_path)
    snapshot["golden_question_count"] = _golden_question_count(golden_path)
    snapshot["manifest_sha256"] = file_sha256(manifest_path)
    snapshot["corpus_sha256"] = manifest["corpus_sha256"]
    snapshot["cli_args"] = args
    return redact_secrets(snapshot)


def git_sha() -> str:
    """Full ``git rev-parse HEAD``, or ``"unknown"`` on any failure."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = out.stdout.strip()
    return sha or "unknown"


def results_path(
    kind: str,
    *,
    smoke: bool = False,
    out_dir: str | Path | None = None,
    now: datetime | None = None,
    sha: str | None = None,
) -> Path:
    """Path stem for a run's output files (spec req 50, 79d).

    Returns ``<out_dir>/<kind>[-smoke]-<YYYYMMDDTHHMMSSZ>-<sha7>`` with no suffix;
    callers add ``.json`` and ``.md`` with ``with_suffix`` so both files share
    one stem. ``out_dir`` defaults to ``evals/results`` and is created if missing.
    """
    if kind not in RESULT_KINDS:
        raise ValueError(f"kind must be one of {RESULT_KINDS}, got {kind!r}")
    directory = Path(out_dir) if out_dir is not None else RESULTS_DIR
    directory.mkdir(parents=True, exist_ok=True)

    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    full_sha = sha if sha is not None else git_sha()
    sha7 = full_sha[:7] if full_sha != "unknown" else "unknown"
    prefix = f"{kind}-smoke" if smoke else kind
    return directory / f"{prefix}-{stamp:%Y%m%dT%H%M%SZ}-{sha7}"
