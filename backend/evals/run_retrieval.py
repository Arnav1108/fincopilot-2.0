"""Retrieval eval: score ``RetrievalService.retrieve`` over the golden set (spec reqs 42-50).

Run from ``backend/`` as ``python -m evals.run_retrieval``. Only ``app.config`` may be
imported before ``bootstrap()`` (spec req 3), so every other ``app.*`` import happens
inside the functions below.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import structlog

from evals import metrics
from evals.common import (
    DEFAULT_MANIFEST_PATH,
    SMOKE_MANIFEST_PATH,
    EXIT_FAILURE,
    EXIT_OK,
    bootstrap,
    check_rerank_config,
    config_snapshot,
    embedding_base_url_host,
    fail,
    load_manifest,
    redact_secrets,
    results_path,
    verify_manifest,
)

log = structlog.get_logger("evals.run_retrieval")

DEFAULT_GOLDEN_PATH = Path("evals/golden/v1.jsonl")
SMOKE_GOLDEN_PATH = Path("evals/golden/smoke.jsonl")
HEADLINE_K = 5
GATE_K = 10  # spec reqs 72-73: nDCG@10 is the Phase 1 gate metric
DIAGNOSTIC_K = 50
SCHEMA_VERSION = 6  # 2: k10 per question and headline_k10 (spec reqs 73, 89); 3: retrieval v2 config (req 81);
# 4: reranker settings replace RERANK_ENABLED (reqs 81, 90); 5: include_unanswerable and its diagnostic (85-86);
# 6: chunker settings, chunker_versions_in_scope and corpus stats (ingestion v2 req 51)
# A failing retrieve is retried up to 3 times, 2 s apart (spec edge case).
RETRIES = 3
RETRY_DELAY_S = 2.0
_sleep = asyncio.sleep  # module-level so tests can skip the back-off
OFFLINE_NOTICE = "offline: fake embeddings and reranker; metrics are not meaningful"
DEFAULT_EMBED_CACHE = Path("evals/results/embed-cache.json")  # inside the gitignored results/
EMBED_CACHE_VERSION = 1

HEADLINE_KEYS = ("hit", "mrr", "ndcg", "evidence_coverage", "any_hit", "doc_matched_hit")
HEADLINE_K10_KEYS = ("hit", "mrr", "ndcg", "evidence_coverage")
STAGES = ("vector", "fts", "merged")
# Per-question k=50 values averaged into ``diagnostic_k50`` (``ann_truncated`` is summed).
DIAGNOSTIC_KEYS = ("pool_recall", "vector_stage_coverage", "fts_stage_coverage", "merged_stage_coverage")


# ── Inputs ─────────────────────────────────────────────────────────────────

def load_golden(path: str | Path) -> list[dict[str, Any]]:
    """Read a golden ``.jsonl`` file. Exits 2 if it is missing or not valid JSON lines.

    Schema checks belong to ``python -m evals.golden.validate``; the runner only needs
    each line's ``id``, ``question``, ``category``, ``answerable`` and ``evidence``.
    """
    path = Path(path)
    if not path.is_file():
        fail(f"golden file not found: {path}")
    questions: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        fail(f"golden file unreadable: {path}: {exc}")
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            fail(f"{path}:{lineno}: invalid JSON ({exc}); run python -m evals.golden.validate")
        missing = [k for k in ("id", "question", "category", "answerable", "evidence") if k not in item]
        if missing:
            fail(f"{path}:{lineno}: missing {', '.join(missing)}; run python -m evals.golden.validate")
        questions.append(item)
    if not questions:
        fail(f"golden file has no questions: {path}")
    return questions


async def load_chunks(db: Any, conversation_id: uuid.UUID) -> list[tuple[uuid.UUID, uuid.UUID, str]]:
    """Every ``(chunk_id, document_id, normalised content)`` of the manifest conversation."""
    from sqlalchemy import select

    from app.models.document import DocumentChunk

    rows = await db.execute(
        select(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.content).where(
            DocumentChunk.conversation_id == conversation_id
        )
    )
    return [(cid, did, metrics.normalise(content or "")) for cid, did, content in rows.all()]


def relevant_sets(
    evidence: list[dict[str, Any]], chunks: list[tuple[uuid.UUID, uuid.UUID, str]]
) -> list[set[uuid.UUID]]:
    """Chunk ids relevant to each evidence item (spec reqs 34, 42)."""
    sets: list[set[uuid.UUID]] = []
    for item in evidence:
        windows = metrics.quote_windows(item["answer_quote"])
        sets.append({cid for cid, _, text in chunks if metrics.matches_windows(text, windows)})
    return sets


# ── retrieve with retries ──────────────────────────────────────────────────

class RetrieveFailed(Exception):
    """``retrieve`` still raised after every retry."""


def _error_text(exc: BaseException) -> str:
    """First line of an error, at most 300 characters, with secrets redacted."""
    text = f"{type(exc).__name__}: {exc}".split("\n", 1)[0][:300]
    return redact_secrets(text)


async def call_retrieve(
    session_factory: Any,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    query: str,
    *,
    top_k: int,
    doc_ids: list[uuid.UUID] | None = None,
    ticker: str | None = None,
    form_type: Any = None,
    return_trace: bool = False,
    fiscal_year: int | None = None,
) -> Any:
    """``retrieval_service.retrieve`` in a fresh session, retried up to 3 times 2 s apart."""
    from app.services.retrieval import retrieval_service

    kwargs: dict[str, Any] = {"top_k": top_k}
    if doc_ids is not None:
        kwargs["doc_ids"] = doc_ids
    if ticker is not None:
        kwargs["ticker"] = ticker
    if form_type is not None:
        kwargs["form_type"] = form_type
    if fiscal_year is not None:
        kwargs["fiscal_year"] = fiscal_year
    if return_trace:
        kwargs["return_trace"] = True
    last: BaseException | None = None
    for attempt in range(1 + RETRIES):
        if attempt:
            await _sleep(RETRY_DELAY_S)
        try:
            async with session_factory() as db:
                return await retrieval_service.retrieve(db, user_id, conversation_id, query, **kwargs)
        except Exception as exc:  # noqa: BLE001 - recorded per question (spec edge case)
            last = exc
    raise RetrieveFailed(_error_text(last)) from last


# ── Scoring ────────────────────────────────────────────────────────────────

def _returned(results: list[Any], sets: list[set[uuid.UUID]]) -> list[dict[str, Any]]:
    """Ids, scores and relevance of the returned chunks; never their content (spec req 48)."""
    return [
        {
            "chunk_id": str(r.chunk_id),
            "document_id": str(r.document_id),
            "score": float(r.similarity_score),
            "relevant_to": [i for i, s in enumerate(sets) if r.chunk_id in s],
        }
        for r in results
    ]


def score_k5(
    results: list[Any], sets: list[set[uuid.UUID]], evidence_doc_ids: list[uuid.UUID | None]
) -> dict[str, Any]:
    """Headline metrics for one ``top_k=5`` call (spec reqs 36-40, 43)."""
    ids = [r.chunk_id for r in results]
    scored = metrics.score_at_k(ids, sets, HEADLINE_K)
    scored["doc_matched_hit"] = metrics.doc_matched_hit_at_k(
        [(r.chunk_id, r.document_id) for r in results], sets, evidence_doc_ids, HEADLINE_K
    )
    scored["returned"] = _returned(results, sets)
    return scored


def score_k10(results: list[Any], trace: Any, sets: list[set[uuid.UUID]]) -> dict[str, Any]:
    """Gate metrics for one ``top_k=10, return_trace=True`` call (spec reqs 73, 95).

    ``timings_ms`` is the trace's; retrieval+rerank latency is ``total - embed``.
    """
    scored = metrics.score_at_k([r.chunk_id for r in results], sets, GATE_K)
    return {
        "first_ranks": scored["first_ranks"],
        **{key: scored[key] for key in HEADLINE_K10_KEYS},
        "returned": _returned(results, sets),
        "timings_ms": dict(trace.timings_ms),
    }


def _scores(candidates: Any) -> list[dict[str, Any]]:
    return [{"chunk_id": str(c.chunk_id), "score": float(c.score)} for c in candidates]


def rerank_fields(trace: Any, sets: list[set[uuid.UUID]]) -> dict[str, Any]:
    """``--include-unanswerable``: a k10 call's rerank mode and every score the provider
    returned, before the floor (spec req 86). ``best_relevant_rerank_score`` is the highest
    score among chunks relevant to any evidence item, or None."""
    relevant = set().union(*sets)
    best = max((float(c.score) for c in trace.rerank_scores if c.chunk_id in relevant), default=None)
    return {"rerank_mode": trace.rerank_mode, "rerank_scores": _scores(trace.rerank_scores),
            "best_relevant_rerank_score": best}


async def unanswerable_diagnostic(
    session_factory: Any, user_id: uuid.UUID, conversation_id: uuid.UUID, questions: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Spec req 85: each unanswerable question once, ``top_k=RERANK_MAX`` with a trace.
    Ids, modes and scores only; never the question or chunk text."""
    from app.config import settings

    entries = []
    for q in questions:
        entry: dict[str, Any] = {"id": q["id"], "category": q["category"], "error": None,
                                 "rerank_mode": None, "rerank_scores": [], "final_count": 0}
        try:
            results, trace = await call_retrieve(
                session_factory, user_id, conversation_id, q["question"],
                top_k=settings.RERANK_MAX, return_trace=True,
            )
        except RetrieveFailed as exc:
            entry["error"] = str(exc)
            log.error("eval_question_failed", id=q["id"], error=str(exc))
        else:
            entry.update(rerank_mode=trace.rerank_mode, rerank_scores=_scores(trace.rerank_scores),
                         final_count=len(results))
        entries.append(entry)
    return entries


def top1_score_mean(entries: list[dict[str, Any]]) -> float | None:
    """Mean top-1 rerank score over unanswerable questions that got scores, else None."""
    tops = [max(s["score"] for s in e["rerank_scores"]) for e in entries if e["rerank_scores"]]
    return sum(tops) / len(tops) if tops else None


def _stage_coverage(ids: set[uuid.UUID], sets: list[set[uuid.UUID]]) -> float:
    """Fraction of evidence items with at least one relevant id in ``ids``."""
    return sum(1 for s in sets if s & ids) / len(sets)


def score_k50(
    results: list[Any], trace: Any, sets: list[set[uuid.UUID]], conversation_chunks: int
) -> dict[str, Any]:
    """Diagnostic metrics for one ``top_k=50, return_trace=True`` call (spec reqs 44, 79).

    ``merged`` is the fused pool (``trace.merged``, ``rerank_candidates`` long; with
    ``FUSION=linear`` and ``top_k=50`` it holds up to 150). ``pool_recall`` and the
    ``merged`` stage coverage use its first 50 ids, not the final list, which keeps
    Phase 0's definition for the baseline rung. ``ann_truncated`` flags a dense leg that
    returned fewer than ``dense_k`` rows although the conversation holds at least that
    many chunks (audit F4).
    """
    ids = [r.chunk_id for r in results]
    ranks = metrics.first_ranks(ids[:DIAGNOSTIC_K], sets)
    pool = [c.chunk_id for c in trace.merged][:DIAGNOSTIC_K]
    stages = {
        "vector": [c.chunk_id for c in trace.vector],
        "fts": [c.chunk_id for c in trace.fts],
        "merged": pool,
    }
    return {
        "first_ranks": ranks,
        "pool_recall": metrics.evidence_coverage_at_k(metrics.first_ranks(pool, sets), DIAGNOSTIC_K),
        "stage_coverage": {name: _stage_coverage(set(stage), sets) for name, stage in stages.items()},
        "ann_truncated": len(trace.vector) < trace.dense_k and conversation_chunks >= trace.dense_k,
        "counts": {**{name: len(stage) for name, stage in stages.items()}, "final": len(results)},
    }


# ── Output ─────────────────────────────────────────────────────────────────

def summarise(records: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``headline_k5``, ``headline_k10`` and ``diagnostic_k50``, overall and per category
    (spec reqs 41, 48, 73)."""
    flat = []
    for r in records:
        k5, k10, k50 = r["k5"] or {}, r.get("k10") or {}, r["k50"] or {}
        coverage = k50.get("stage_coverage") or {}
        flat.append({
            "category": r["category"],
            "error": r["error"],
            **{k: k5.get(k) for k in HEADLINE_KEYS},
            **{f"k10_{k}": k10.get(k) for k in HEADLINE_K10_KEYS},
            "pool_recall": k50.get("pool_recall"),
            **{f"{stage}_stage_coverage": coverage.get(stage) for stage in STAGES},
            "ann_truncated": k50.get("ann_truncated"),
        })
    k10_keys = tuple(f"k10_{k}" for k in HEADLINE_K10_KEYS)
    agg = metrics.aggregate(flat, HEADLINE_KEYS + k10_keys + DIAGNOSTIC_KEYS)

    def section(group: dict[str, Any], category: str | None) -> dict[str, Any]:
        members = [f for f in flat if not f["error"] and category in (None, f["category"])]
        return {
            "n": group["n"],
            "n_errors": group["n_errors"],
            "headline_k5": {k: group[k] for k in HEADLINE_KEYS},
            "headline_k10": {k: group[f"k10_{k}"] for k in HEADLINE_K10_KEYS},
            "diagnostic_k50": {
                **{k: group[k] for k in DIAGNOSTIC_KEYS},
                "ann_truncated_count": sum(1 for f in members if f["ann_truncated"]),
            },
        }

    return (
        section(agg["overall"], None),
        {cat: section(g, cat) for cat, g in agg["by_category"].items()},
    )


def print_headline(summary: dict[str, Any]) -> None:
    print(f"answerable: {summary['n_answerable']}  errors: {summary['n_errors']}  complete: {summary['complete']}")
    for key in HEADLINE_KEYS:
        value = summary["headline_k5"][key]
        label = f"{key}@5" + (" (diagnostic)" if key in ("any_hit", "doc_matched_hit") else "")
        print(f"  {label:<28} {'n/a' if value is None else f'{value:.3f}'}")
    if "headline_k10" in summary:  # golden mode only; spec req 74
        value = summary["headline_k10"]["ndcg"]
        print(f"  {'ndcg@10':<28} {'n/a' if value is None else f'{value:.3f}'}")
    for key, value in summary["diagnostic_k50"].items():
        shown = "n/a" if value is None else (str(value) if isinstance(value, int) else f"{value:.3f}")
        print(f"  {key + ' (diagnostic)':<28} {shown}")


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write an eval output with every secret value redacted, any stored rerank or
    retrieve error text included (spec reqs 7, 82)."""
    path.write_text(json.dumps(redact_secrets(data), indent=2) + "\n", encoding="utf-8")


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool) or isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.3f}"
    if isinstance(value, (dict, list)):
        return "`" + json.dumps(value, sort_keys=True) + "`"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(header: list[str], rows: list[list[Any]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(_fmt(cell) for cell in row) + " |" for row in rows]
    return lines


def config_rows(config: dict[str, Any]) -> list[list[Any]]:
    """Config snapshot rows; the EXPLAIN plans stay in the JSON, only ``uses_hnsw`` is shown."""
    rows: list[list[Any]] = []
    for key, value in config.items():
        if key == "explain":
            rows.append(["explain.uses_hnsw", value.get("uses_hnsw")])
        else:
            rows.append([key, value])
    return rows


def render_markdown(output: dict[str, Any], questions: dict[str, str]) -> str:
    """The Markdown report (spec req 49): config, headline, per-category and diagnostics
    tables, then the questions with ``hit_at_5 == 0``. ``questions`` maps id to text."""
    summary = output["summary"]
    title = "Retrieval eval" + (" (smoke)" if output["config"].get("smoke") else "")
    lines = [f"# {title}: {output['mode']}", "", f"- run_id: `{output['run_id']}`",
             f"- answerable: {summary['n_answerable']}, errors: {summary['n_errors']}, "
             f"complete: {summary['complete']}",
             f"- skipped_unanswerable: {output['skipped_unanswerable']['count']}", ""]
    lines += ["## Config", ""] + _table(["setting", "value"], config_rows(output["config"])) + [""]

    head = summary["headline_k5"]
    lines += ["## Headline (top_k=5)", ""] + _table(["metric", "value"], [
        ["hit@5", head["hit"]], ["mrr@5", head["mrr"]], ["ndcg@5", head["ndcg"]],
        ["evidence_coverage@5", head["evidence_coverage"]],
        ["any_hit@5 (diagnostic)", head["any_hit"]],
        ["doc_matched_hit@5 (diagnostic)", head["doc_matched_hit"]],
    ]) + [""]

    head10 = summary["headline_k10"]
    lines += ["## Headline (top_k=10)", ""] + _table(["metric", "value"], [
        ["hit@10", head10["hit"]], ["mrr@10", head10["mrr"]], ["ndcg@10", head10["ndcg"]],
        ["evidence_coverage@10", head10["evidence_coverage"]],
    ]) + [""]

    lines += ["## By category (top_k=5)", ""] + _table(
        ["category", "n", "errors", *(f"{k}@5" for k in HEADLINE_KEYS)],
        [[cat, sec["n"], sec["n_errors"], *(sec["headline_k5"][k] for k in HEADLINE_KEYS)]
         for cat, sec in output["by_category"].items()],
    ) + [""]

    diag_keys = list(summary["diagnostic_k50"])
    lines += [
        "## Diagnostics (top_k=50, diagnostic)", "",
        "`pool_recall` and `merged_stage_coverage` use the first 50 ids of the fused pool "
        "(`trace.merged`), whose size is the trace's `rerank_candidates`.", "",
    ] + _table(
        ["scope", "n", *diag_keys],
        [["overall", summary["n_answerable"] - summary["n_errors"], *summary["diagnostic_k50"].values()]]
        + [[cat, sec["n"], *(sec["diagnostic_k50"][k] for k in diag_keys)]
           for cat, sec in output["by_category"].items()],
    ) + [""]

    misses = [q for q in output["questions"] if not q["error"] and q["k5"] and q["k5"]["hit"] == 0]
    lines += ["## Questions with hit@5 = 0", ""]
    if misses:
        lines += _table(["id", "category", "question"], [[q["id"], q["category"], questions.get(q["id"], "")]
                                                         for q in misses])
    else:
        lines.append("None.")
    errored = [q for q in output["questions"] if q["error"]]
    if errored:
        lines += ["", "## Errored questions", ""] + _table(["id", "category", "error"],
                                                           [[q["id"], q["category"], q["error"]] for q in errored])
    if output.get("include_unanswerable"):
        lines += ["", "## Unanswerable diagnostic (top_k=RERANK_MAX)", "",
                  f"unanswerable_top1_score_mean: {_fmt(summary['unanswerable_top1_score_mean'])}", ""]
        lines += _table(["id", "category", "rerank_mode", "top1_score", "final_count", "error"], [
            [e["id"], e["category"], e["rerank_mode"],
             max((s["score"] for s in e["rerank_scores"]), default=None), e["final_count"], e["error"]]
            for e in output["unanswerable_diagnostic"]])
    return "\n".join(lines) + "\n"


# ── Offline mode (spec reqs 91c, 91d) ──────────────────────────────────────

@contextlib.contextmanager
def offline_mode(enabled: bool):
    """With ``--offline``, swap ``retrieval._embed_query`` for ``fake_embed`` and install
    ``fake_rerank_transport("overlap")`` for this run (reqs 91c, 91d; plan A6).

    No ``openai`` client is created and no vendor is contacted. Both are restored afterwards.
    """
    if not enabled:
        yield
        return
    from app.services import retrieval
    from evals.fakes import fake_embed, fake_rerank_transport

    original, original_transport = retrieval._embed_query, retrieval._rerank_transport
    retrieval._embed_query = fake_embed
    retrieval._rerank_transport = fake_rerank_transport("overlap")
    print(OFFLINE_NOTICE)
    try:
        yield
    finally:
        retrieval._embed_query, retrieval._rerank_transport = original, original_transport


# ── Query-embedding cache (plan S1-7) ──────────────────────────────────────

class EmbedCache:
    """``--embed-cache``: query vectors keyed by ``sha256(text)``, never the text itself.

    The header pins ``embedding_model_id``, ``base_url_host`` and ``dims``; a file whose
    header differs from the current settings, or a corrupt file, exits 2 before any
    embedding call. A miss calls the real ``_embed_query`` once and rewrites the file
    atomically, so an aborted run keeps what it paid for. ``stats`` is the run's
    ``config.embed_cache`` and is updated as the run proceeds.
    """

    def __init__(self, path: Path, header: dict[str, Any], entries: dict[str, list[float]]) -> None:
        self.path, self.header, self.entries = path, header, entries
        self.stats: dict[str, Any] = {"path": path.as_posix(), "hits": 0, "misses": 0,
                                      "source_host": header["base_url_host"]}

    @classmethod
    def open(cls, path: Path) -> EmbedCache:
        from app.config import settings
        from app.models.document import DocumentChunk

        expected = {"version": EMBED_CACHE_VERSION, "embedding_model_id": settings.EMBEDDING_MODEL_ID,
                    "base_url_host": embedding_base_url_host(settings.EMBEDDING_BASE_URL),
                    "dims": DocumentChunk.embedding.type.dim}
        if not path.exists():
            return cls(path, expected, {})
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            header, entries = data["header"], data["entries"]
            dims = int(header["dims"])
            valid = isinstance(entries, dict) and all(
                isinstance(v, list) and len(v) == dims and all(isinstance(x, (int, float)) for x in v)
                for v in entries.values()
            )
        except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
            fail(f"embed cache {path} is corrupt: {type(exc).__name__}; delete it or pass another path")
        if not valid:
            fail(f"embed cache {path} is corrupt: bad entries; delete it or pass another path")
        for key, value in expected.items():
            if header.get(key) != value:
                fail(f"embed cache {path} has {key}={header.get(key)!r}, current settings give {value!r}; "
                     "use another cache file")
        return cls(path, header, entries)

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"header": self.header, "entries": self.entries}), encoding="utf-8")
        os.replace(tmp, self.path)

    def wrap(self, embed: Any) -> Any:
        async def cached_embed(query: str) -> list[float]:
            key = hashlib.sha256(query.encode("utf-8")).hexdigest()
            if key in self.entries:
                self.stats["hits"] += 1
                return list(self.entries[key])
            vector = await embed(query)
            if len(vector) != self.header["dims"]:
                fail(f"embedding endpoint returned {len(vector)} dims, the cache expects {self.header['dims']}")
            self.entries[key] = [float(x) for x in vector]
            self.stats["misses"] += 1
            self._flush()
            return vector

        return cached_embed


@contextlib.contextmanager
def embed_cache_mode(cache: EmbedCache | None):
    """Route ``retrieval._embed_query`` through ``cache`` for this run; restored afterwards."""
    if cache is None:
        yield
        return
    from app.services import retrieval

    original = retrieval._embed_query
    retrieval._embed_query = cache.wrap(original)
    try:
        yield
    finally:
        retrieval._embed_query = original


# ── Golden mode ────────────────────────────────────────────────────────────

async def run(args: argparse.Namespace, *, session_factory: Any) -> int:
    """Run the retrieval eval (golden or replay mode) and write the results. Returns the exit code."""
    if getattr(args, "include_unanswerable", False) and args.replay:
        fail("--include-unanswerable is golden-only; it cannot be combined with --replay")
    offline = bool(getattr(args, "offline", False))
    cache_path = getattr(args, "embed_cache", None)
    if offline and cache_path:
        fail("--embed-cache cannot be combined with --offline")
    cache = EmbedCache.open(Path(cache_path)) if cache_path else None
    with offline_mode(offline), embed_cache_mode(cache):
        return await _run(args, session_factory=session_factory, embed_cache=cache)


async def _run(args: argparse.Namespace, *, session_factory: Any, embed_cache: EmbedCache | None) -> int:
    manifest = load_manifest(args.manifest)
    golden = load_golden(args.golden)
    replay = load_replay(args.replay, golden) if args.replay else None
    user_id = uuid.UUID(str(manifest["user_id"]))
    conversation_id = uuid.UUID(str(manifest["conversation_id"]))
    doc_ids = {name: uuid.UUID(str(i)) for name, i in manifest["documents"].items()}

    async with session_factory() as db:
        from app.services.retrieval import detect_pgvector

        await detect_pgvector(db)  # spec req 37: at startup, after bootstrap()
        problems = await verify_manifest(db, manifest)
        if problems:
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            fail("database does not match the manifest; reseed with python -m evals.seed_corpus seed --reset")
        config = await config_snapshot(
            db, runner="retrieval", cli_args=args, golden_path=args.golden, manifest_path=args.manifest
        )
        config["embed_cache"] = embed_cache.stats if embed_cache else None  # filled in as the run goes
        chunks = await load_chunks(db, conversation_id)

    if replay is not None:
        return await run_replay(
            args, golden=golden, replay=replay, config=config, chunks=chunks, doc_ids=doc_ids,
            user_id=user_id, conversation_id=conversation_id, session_factory=session_factory,
        )
    answerable = [q for q in golden if q["answerable"]]
    skipped = [q["id"] for q in golden if not q["answerable"]]
    include = bool(getattr(args, "include_unanswerable", False))
    run_id = str(uuid.uuid4())
    started = time.perf_counter()
    log.info("eval_run_started", run_id=run_id, kind="retrieval", n=len(answerable), duration_s=0.0)

    records: list[dict[str, Any]] = []
    for q in answerable:
        sets = relevant_sets(q["evidence"], chunks)
        evidence_doc_ids = [doc_ids.get(e["document"]) for e in q["evidence"]]
        record: dict[str, Any] = {
            "id": q["id"], "category": q["category"], "error": None, "k5": None, "k10": None, "k50": None,
        }
        try:
            # One call per k: a longer list is never sliced to score a shorter k
            # (spec reqs 43-45, 72; audit F3).
            results = await call_retrieve(
                session_factory, user_id, conversation_id, q["question"], top_k=HEADLINE_K
            )
            record["k5"] = score_k5(results, sets, evidence_doc_ids)
            results10, trace10 = await call_retrieve(
                session_factory, user_id, conversation_id, q["question"], top_k=GATE_K, return_trace=True,
            )
            record["k10"] = score_k10(results10, trace10, sets)
            if include:
                record["k10"].update(rerank_fields(trace10, sets))
            results50, trace = await call_retrieve(
                session_factory, user_id, conversation_id, q["question"],
                top_k=DIAGNOSTIC_K, return_trace=True,
            )
            record["k50"] = score_k50(results50, trace, sets, len(chunks))
        except RetrieveFailed as exc:
            record["error"] = str(exc)
            log.error("eval_question_failed", id=q["id"], error=str(exc))
        records.append(record)

    diagnostic = await unanswerable_diagnostic(
        session_factory, user_id, conversation_id, [q for q in golden if not q["answerable"]]
    ) if include else []
    overall, by_category = summarise(records)
    n_errors = overall["n_errors"]
    duration_s = round(time.perf_counter() - started, 3)
    output = {
        "kind": "retrieval",
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "mode": "golden",
        "include_unanswerable": include,
        "config": config,
        "duration_s": duration_s,
        "summary": {
            "n_answerable": len(answerable),
            "n_errors": n_errors,
            "complete": n_errors == 0,
            "headline_k5": overall["headline_k5"],
            "headline_k10": overall["headline_k10"],
            "diagnostic_k50": overall["diagnostic_k50"],
        },
        "skipped_unanswerable": {"count": len(skipped), "ids": skipped},
        "by_category": by_category,
        "questions": records,
    }
    if include:  # spec req 85; the headline sections above are unchanged
        output["summary"]["unanswerable_top1_score_mean"] = top1_score_mean(diagnostic)
        output["unanswerable_diagnostic"] = diagnostic
    stem = results_path("retrieval", smoke=args.smoke, out_dir=args.out, sha=config["git_sha"])
    json_path, md_path = stem.with_suffix(".json"), stem.with_suffix(".md")
    write_json(json_path, output)
    md_path.write_text(render_markdown(output, {q["id"]: q["question"] for q in golden}), encoding="utf-8")
    log.info("eval_run_completed", run_id=run_id, kind="retrieval", n=len(answerable), duration_s=duration_s)
    print_headline(output["summary"])
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    return EXIT_FAILURE if n_errors or any(e["error"] for e in diagnostic) else EXIT_OK


# ── Replay mode (spec req 47) ──────────────────────────────────────────────

def load_replay(path: Path, golden: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """``{question id: retrieval_queries}`` from an answers JSON file.

    Exits 2 if the file is missing or unreadable, is not an answers file, has an
    example without ``retrieval_queries``, or names a question the golden file lacks.
    """
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"replay file unreadable: {path}: {exc}")
    examples = data.get("examples") if isinstance(data, dict) else None
    if not isinstance(examples, list) or not examples:
        fail(f"replay file has no examples: {path}")
    missing = [str(e.get("id")) for e in examples if not isinstance(e.get("retrieval_queries"), list)]
    if missing:
        fail(f"replay file {path} has no retrieval_queries for: {', '.join(missing)}")
    known = {q["id"] for q in golden}
    unknown = sorted(str(e.get("id")) for e in examples if e.get("id") not in known)
    if unknown:
        fail(f"replay file {path} names questions not in the golden file: {', '.join(unknown)}")
    return {e["id"]: e["retrieval_queries"] for e in examples}


def _replay_question(q: dict[str, Any], pairs: list[dict[str, Any]], sets: list[set[uuid.UUID]]) -> dict[str, Any]:
    """Question-level hit and any_hit: an item counts when any query found it in its top 5."""
    found = [False] * len(sets)
    for pair in pairs:
        for i, rank in enumerate(pair["k5"]["first_ranks"]):
            found[i] = found[i] or (rank is not None and rank <= HEADLINE_K)
    return {"hit": int(all(found)), "any_hit": int(any(found))}


async def run_replay(
    args: argparse.Namespace, *, golden: list[dict[str, Any]], replay: dict[str, list[dict[str, Any]]],
    config: dict[str, Any], chunks: list[tuple[uuid.UUID, uuid.UUID, str]], doc_ids: dict[str, uuid.UUID],
    user_id: uuid.UUID, conversation_id: uuid.UUID, session_factory: Any,
) -> int:
    """Re-run the agent's captured queries at ``top_k=5`` and score them (spec req 47).

    Captured ``doc_ids`` that are not manifest documents are dropped (as the executor
    does) and recorded; an empty remainder means no filter. The captured ticker and
    doc_type are normalised as the tool does and passed to ``retrieve``; the captured
    fiscal_year is passed too when ``FISCAL_FILTER`` is not off (ingestion v2 req 46,
    amending spec req 84), and ignored otherwise. Each pair records ``filters_applied``
    (with a ``fiscal_year`` key only when the flag is on, so default files are unchanged).

    A question with no captured queries (the agent never called ``document_retrieval``)
    has ``hit`` and ``any_hit`` of ``None``, is left out of their denominators, and is
    counted in ``no_queries`` instead (plan A19).
    """
    from app.config import settings
    from app.schemas.tools.document_retrieval import normalise_doc_type, normalise_ticker

    manifest_ids = {str(i) for i in doc_ids.values()}
    questions = [q for q in golden if q["id"] in replay and q["answerable"]]
    skipped = [q["id"] for q in golden if q["id"] in replay and not q["answerable"]]
    run_id = str(uuid.uuid4())
    started = time.perf_counter()
    log.info("eval_run_started", run_id=run_id, kind="retrieval", n=len(questions), duration_s=0.0)

    records: list[dict[str, Any]] = []
    for q in questions:
        sets = relevant_sets(q["evidence"], chunks)
        evidence_doc_ids = [doc_ids.get(e["document"]) for e in q["evidence"]]
        pairs: list[dict[str, Any]] = []
        record: dict[str, Any] = {"id": q["id"], "category": q["category"], "error": None}
        for index, captured in enumerate(replay[q["id"]]):
            raw = [str(d) for d in captured.get("doc_ids") or []]
            kept = [uuid.UUID(d) for d in raw if d in manifest_ids]
            captured_filters = captured.get("filters") or {}
            ticker = normalise_ticker(captured_filters.get("ticker"))
            form_type = normalise_doc_type(captured_filters.get("doc_type"))
            pair = {"query_index": index, "query": captured.get("query"), "doc_ids": [str(d) for d in kept] or None,
                    "dropped_doc_ids": [d for d in raw if d not in manifest_ids],
                    "filters_applied": {"ticker": ticker, "form_type": form_type.value if form_type else None},
                    "error": None, "k5": None}
            fiscal = {}
            if settings.FISCAL_FILTER != "off":
                fy = captured_filters.get("fiscal_year")
                pair["filters_applied"]["fiscal_year"] = fy
                fiscal = {"fiscal_year": fy} if fy is not None else {}
            try:
                results = await call_retrieve(
                    session_factory, user_id, conversation_id, captured.get("query") or "",
                    top_k=HEADLINE_K, doc_ids=kept or None, ticker=ticker, form_type=form_type, **fiscal,
                )
                pair["k5"] = score_k5(results, sets, evidence_doc_ids)
            except RetrieveFailed as exc:
                pair["error"] = str(exc)
                record["error"] = record["error"] or f"query {index}: {exc}"
                log.error("eval_question_failed", id=q["id"], error=str(exc))
            pairs.append(pair)
        scored = [p for p in pairs if p["k5"] is not None]
        record["no_queries"] = not pairs
        record.update({"hit": None, "any_hit": None} if not pairs else _replay_question(q, scored, sets))
        record["n_queries"] = len(pairs)
        record["dropped_doc_ids"] = sorted({d for p in pairs for d in p["dropped_doc_ids"]})
        record["queries"] = pairs
        records.append(record)

    no_queries = [r for r in records if r["no_queries"]]
    question_level = metrics.aggregate([r for r in records if not r["no_queries"]], ("hit", "any_hit"))
    empty_group = {"n": 0, "n_errors": 0, "hit": None, "any_hit": None}
    by_category = {
        cat: {**question_level["by_category"].get(cat, empty_group),
              "no_queries": sum(1 for r in no_queries if r["category"] == cat)}
        for cat in sorted({r["category"] for r in records})
    }
    pair_rows = [{"category": r["category"], "error": p["error"], **{k: (p["k5"] or {}).get(k) for k in HEADLINE_KEYS}}
                 for r in records for p in r["queries"]]
    pair_level = metrics.aggregate(pair_rows, HEADLINE_KEYS)["overall"] if pair_rows else None
    n_errors = question_level["overall"]["n_errors"]
    duration_s = round(time.perf_counter() - started, 3)
    output = {
        "kind": "retrieval",
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "mode": "replay",
        "include_unanswerable": False,  # golden-only flag (spec req 85)
        "replay_source": Path(args.replay).name,
        "config": config,
        "duration_s": duration_s,
        "summary": {
            "n_answerable": len(questions),
            "n_scored": question_level["overall"]["n"],
            "no_queries": len(no_queries),
            "no_queries_ids": [r["id"] for r in no_queries],
            "n_queries": len(pair_rows),
            "n_errors": n_errors,
            "complete": n_errors == 0,
            "headline_k5": {k: question_level["overall"][k] for k in ("hit", "any_hit")},
            "pairs_k5": {k: pair_level[k] for k in HEADLINE_KEYS} if pair_level else None,
            "dropped_doc_ids_count": sum(len(r["dropped_doc_ids"]) for r in records),
        },
        "skipped_unanswerable": {"count": len(skipped), "ids": skipped},
        "by_category": {
            cat: {"n": g["n"], "n_errors": g["n_errors"], "no_queries": g["no_queries"],
                  "headline_k5": {k: g[k] for k in ("hit", "any_hit")}}
            for cat, g in by_category.items()
        },
        "questions": records,
    }
    stem = results_path("retrieval", smoke=args.smoke, out_dir=args.out, sha=config["git_sha"])
    json_path, md_path = stem.with_suffix(".json"), stem.with_suffix(".md")
    write_json(json_path, output)
    md_path.write_text(render_replay_markdown(output, {q["id"]: q["question"] for q in golden}), encoding="utf-8")
    log.info("eval_run_completed", run_id=run_id, kind="retrieval", n=len(questions), duration_s=duration_s)
    head = output["summary"]["headline_k5"]
    print(f"replay: {len(questions)} questions, {len(pair_rows)} queries, errors: {n_errors}, "
          f"no captured queries: {len(no_queries)} (excluded from hit/any_hit)")
    print(f"  hit@5 (question level)       {_fmt(head['hit'])}")
    print(f"  any_hit@5 (question level)   {_fmt(head['any_hit'])}")
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    return EXIT_FAILURE if n_errors else EXIT_OK


def render_replay_markdown(output: dict[str, Any], questions: dict[str, str]) -> str:
    """Replay report: config, question-level and per-query tables, then the misses."""
    summary = output["summary"]
    lines = [f"# Retrieval eval: replay of {output['replay_source']}", "", f"- run_id: `{output['run_id']}`",
             f"- questions: {summary['n_answerable']}, queries: {summary['n_queries']}, "
             f"errors: {summary['n_errors']}, complete: {summary['complete']}",
             f"- no captured queries: {summary['no_queries']} (excluded from hit/any_hit)"
             + (f": {', '.join(summary['no_queries_ids'])}" if summary["no_queries_ids"] else ""),
             f"- dropped doc_ids: {summary['dropped_doc_ids_count']} (filters are not re-applied)", ""]
    lines += ["## Config", ""] + _table(["setting", "value"], config_rows(output["config"])) + [""]
    lines += ["## Question level (top_k=5, any captured query)", ""] + _table(
        ["scope", "n", "no_queries", "hit@5", "any_hit@5"],
        [["overall", summary["n_scored"], summary["no_queries"], summary["headline_k5"]["hit"],
          summary["headline_k5"]["any_hit"]]]
        + [[cat, sec["n"], sec["no_queries"], sec["headline_k5"]["hit"], sec["headline_k5"]["any_hit"]]
           for cat, sec in output["by_category"].items()],
    ) + [""]
    pairs = summary["pairs_k5"] or {}
    lines += ["## Per (question, query) pair (top_k=5)", ""] + _table(
        ["metric", "value"], [[f"{k}@5", pairs.get(k)] for k in HEADLINE_KEYS]) + [""]
    misses = [q for q in output["questions"] if not q["error"] and q["hit"] == 0]
    lines += ["## Questions with hit@5 = 0", ""]
    lines += (_table(["id", "category", "queries", "question"],
                     [[q["id"], q["category"], q["n_queries"], questions.get(q["id"], "")] for q in misses])
              if misses else ["None."])
    return "\n".join(lines) + "\n"


# ── CLI ────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.run_retrieval", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--golden", type=Path, default=None,
                        help=f"golden .jsonl file (default {DEFAULT_GOLDEN_PATH}, or {SMOKE_GOLDEN_PATH} with --smoke)")
    parser.add_argument("--manifest", type=Path, default=None,
                        help=f"seed manifest (default {DEFAULT_MANIFEST_PATH}, or {SMOKE_MANIFEST_PATH} with --smoke)")
    parser.add_argument("--out", type=Path, default=None, help="output directory (default evals/results)")
    parser.add_argument("--replay", type=Path, default=None,
                        help="re-run the retrieval queries captured in an answers-*.json file")
    parser.add_argument("--smoke", action="store_true", help="run the 5-question smoke set (spec req 79d)")
    parser.add_argument("--no-trace", action="store_true", help="turn LangSmith tracing off")
    parser.add_argument("--ls-project", default=None, help="LangSmith project (default fincopilot-evals)")
    parser.add_argument("--embed-cache", type=Path, default=None, metavar="PATH",
                        help=f"cache query embeddings in PATH (documented location {DEFAULT_EMBED_CACHE.as_posix()}"
                             "); a hit makes no embedding call")
    parser.add_argument("--offline", action="store_true",
                        help="fake embeddings, no network (D12); the file is marked offline and never "
                             "counts as a smoke or baseline run")
    parser.add_argument("--include-unanswerable", action="store_true",
                        help="golden mode: also retrieve each unanswerable question once at top_k=RERANK_MAX and "
                             "record rerank scores for floor calibration (spec reqs 85-86)")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI and fill the ``--golden``/``--manifest`` defaults for ``--smoke``."""
    args = build_parser().parse_args(argv)
    if args.golden is None:
        args.golden = SMOKE_GOLDEN_PATH if args.smoke else DEFAULT_GOLDEN_PATH
    if args.manifest is None:
        args.manifest = SMOKE_MANIFEST_PATH if args.smoke else DEFAULT_MANIFEST_PATH
    return args


async def _main(args: argparse.Namespace) -> int:
    from app.database import AsyncSessionFactory, engine

    try:
        return await run(args, session_factory=AsyncSessionFactory)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    bootstrap(ls_project=args.ls_project, no_trace=args.no_trace)
    check_rerank_config()  # spec req 25: exit 2 on an invalid reranker config
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
