"""Check a retrieval and an answers result file before they count as a smoke or baseline run.

Run from ``backend/`` as::

    python -m evals.check_results --retrieval PATH --answers PATH [--smoke] [--no-langsmith]
    python -m evals.check_results --retrieval-only --retrieval PATH [--smoke]

Spec req 79e plus plan A9: both runs complete, every key of spec reqs 48 and 72
present, every non-null rate or score within [0, 1], a LangSmith URL unless
``--no-langsmith``, no ``partial`` run, ``config.smoke`` equal to ``--smoke``, and
(plan A19) no errored answer example: ``summary.error_count`` must be 0, and (spec req
91d) no ``config.offline`` run. ``--retrieval-only`` checks a retrieval file alone (plan
A8). Exit 0 when every check passes, 1 when any fails (each one is printed), and 2 when a
file is missing or unreadable or the arguments conflict.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from evals.common import CHUNKER_SETTINGS, EXIT_FAILURE, EXIT_OK, PHASE3_SETTINGS, bootstrap, fail

# ── Required keys ──────────────────────────────────────────────────────────

# Config snapshot keys (spec reqs 74-78) shared by both runners. RERANK_ENABLED is
# required up to schema 3 only: S5 removed the setting (spec req 90).
BASE_CONFIG_KEYS = (
    "timestamp_utc", "git_sha", "git_dirty", "python_version", "langsmith_version",
    "HYBRID_SEARCH_ALPHA", "ROUTER_MODEL", "PLANNER_MODEL", "TOOL_SELECTOR_MODEL",
    "SYNTHESIZER_MODEL", "embedding_model", "smoke", "hnsw_ef_search", "pgvector_version",
    "document_count", "chunk_count", "explain", "golden_sha256", "golden_question_count",
    "manifest_sha256", "corpus_sha256",
)
CONFIG_KEYS = BASE_CONFIG_KEYS + ("RERANK_ENABLED",)
ANSWERS_CONFIG_KEYS = ("model", "judge_model", "live_tools", "stubbed_tools")
EXPLAIN_KEYS_V1 = ("top_k_5", "top_k_50", "uses_hnsw")
# Retrieval v2 snapshots (spec reqs 80-81, 91d; plan S1-4/S1-6/S1-7, A4, A9).
EXPLAIN_KEYS_V2 = ("dense_leg", "uses_hnsw")
S1_CONFIG_KEYS = ("offline", "embedding_base_url_host", "EMBEDDING_BATCH_SIZE")
S3_CONFIG_KEYS = (
    "retrieval_version", "FUSION", "FTS_MODE", "linear_pool_multiplier", "dense_k", "fts_k", "rrf_k",
    "hnsw_ef_search_applied", "hnsw_iterative_scan", "fts_stoplist_sha256",
)
V2_CONFIG_KEYS = CONFIG_KEYS + S1_CONFIG_KEYS + S3_CONFIG_KEYS
S5_CONFIG_KEYS = (
    "RERANK_PROVIDER", "RERANK_MODEL", "RERANK_CANDIDATES", "RERANK_MAX", "RERANK_MIN", "RERANK_FLOOR",
    "RERANK_TIMEOUT_S", "rerank_instruction_sha256", "rerank_supports_instruction",
)
V4_CONFIG_KEYS = BASE_CONFIG_KEYS + S1_CONFIG_KEYS + S3_CONFIG_KEYS + S5_CONFIG_KEYS

# Retrieval (spec req 48).
RETRIEVAL_TOP_KEYS = ("kind", "schema_version", "run_id", "mode", "config", "summary", "by_category", "questions")
HEADLINE_KEYS = ("hit", "mrr", "ndcg", "evidence_coverage", "any_hit", "doc_matched_hit")
DIAGNOSTIC_RATE_KEYS = ("pool_recall", "vector_stage_coverage", "fts_stage_coverage", "merged_stage_coverage")
DIAGNOSTIC_KEYS = DIAGNOSTIC_RATE_KEYS + ("ann_truncated_count",)
K5_KEYS = ("first_ranks", "hit", "any_hit", "mrr", "ndcg", "returned")
K5_RATE_KEYS = ("hit", "any_hit", "mrr", "ndcg", "evidence_coverage", "doc_matched_hit")
RETURNED_KEYS = ("chunk_id", "document_id", "score", "relevant_to")
K50_KEYS = ("first_ranks", "pool_recall", "stage_coverage", "ann_truncated", "counts")
HEADLINE_K10_KEYS = ("hit", "mrr", "ndcg", "evidence_coverage")
K10_KEYS = ("first_ranks", "hit", "mrr", "ndcg", "evidence_coverage", "returned", "timings_ms")
# Required retrieval keys per schema version (spec req 89): a file is checked against
# its own version, so Phase 0 (1) and earlier Phase 1 files still pass.
RETRIEVAL_SCHEMAS: dict[int, dict[str, tuple[str, ...]]] = {
    1: {
        "sections": ("headline_k5", "diagnostic_k50"), "question": ("id", "category", "error", "k5", "k50"),
        "config": CONFIG_KEYS, "explain": EXPLAIN_KEYS_V1,
    },
    2: {  # S1: the top_k=10 pass (spec reqs 72-73)
        "sections": ("headline_k5", "headline_k10", "diagnostic_k50"),
        "question": ("id", "category", "error", "k5", "k10", "k50"),
        "config": CONFIG_KEYS, "explain": EXPLAIN_KEYS_V1,
    },
    3: {  # S3: retrieval v2 snapshot keys (spec reqs 80-81)
        "sections": ("headline_k5", "headline_k10", "diagnostic_k50"),
        "question": ("id", "category", "error", "k5", "k10", "k50"),
        "config": V2_CONFIG_KEYS + ("embed_cache",), "explain": EXPLAIN_KEYS_V2,
    },
    4: {  # S5: reranker settings replace RERANK_ENABLED (spec reqs 81, 90)
        "sections": ("headline_k5", "headline_k10", "diagnostic_k50"),
        "question": ("id", "category", "error", "k5", "k10", "k50"),
        "config": V4_CONFIG_KEYS + ("embed_cache",), "explain": EXPLAIN_KEYS_V2,
    },
}
RETRIEVAL_SCHEMAS[5] = RETRIEVAL_SCHEMAS[4]  # S7: plus include_unanswerable (checked in check_retrieval)
# Ingestion v2 (spec reqs 47, 51; plan S7-4b): the chunker settings, the manifest's chunker
# config and corpus stats. A file whose scope holds more than one chunker version is rejected.
S6_CONFIG_KEYS = (
    "CHUNKER", "chunker_versions_in_scope", "RERANK_WITH_HEADER", "FISCAL_FILTER", "RERANK_DOC_MAX_TOKENS",
    "SYNTH_CHUNK_LABEL", "EMBEDDING_BATCH_MAX_TOKENS", "EMBEDDING_INPUT_MAX_TOKENS", "chunker_config",
    "header_format_sha256", "corpus_stats",
)
CORPUS_STATS_KEYS = ("chunks", "tokens_mean", "tokens_p95", "tokens_max", "table_chunk_share")
RETRIEVAL_SCHEMAS[6] = {**RETRIEVAL_SCHEMAS[5], "config": RETRIEVAL_SCHEMAS[5]["config"] + S6_CONFIG_KEYS}
# Schema 5 keys required only when include_unanswerable is true (spec reqs 85-86).
UNANSWERABLE_KEYS = ("id", "category", "rerank_mode", "rerank_scores", "final_count")
K10_RERANK_KEYS = ("rerank_mode", "rerank_scores", "best_relevant_rerank_score")
STAGES = ("vector", "fts", "merged")
COUNT_KEYS = ("vector", "fts", "merged", "final")

# Answers (spec reqs 63, 72).
# Answers config keys added per schema version (spec req 89; plan J-2). Schema 1 (Phase 0)
# files carry no config.judge and were judged internally.
ANSWERS_SCHEMA_CONFIG_KEYS: dict[int, tuple[str, ...]] = {
    1: (), 2: ("judge",),
    3: ("judge", *PHASE3_SETTINGS, *CHUNKER_SETTINGS),  # agent v2 R46 (plan P3-13a)
}
JUDGE_RE = re.compile(r"^(internal|external:[A-Za-z0-9._-]+)$")
ANSWERS_TOP_KEYS = ("kind", "schema_version", "run_id", "config", "langsmith", "summary", "by_category", "examples")
LANGSMITH_KEYS = ("dataset", "experiment_name", "url")
ANSWER_RATE_KEYS = (
    "error_rate", "figure_match_rate", "figure_recall", "faithfulness_mean", "correct_abstention_rate",
    "false_abstention_rate", "rag_used_rate_answerable", "routed_away_rate", "retrieval_empty_rate",
    "retrieval_miss_rate", "retrieval_hit_rate", "retrieval_miss_rate_given_routed",
)
ANSWER_SUMMARY_KEYS = ("n", "n_errors", "error_count", "complete") + ANSWER_RATE_KEYS + (
    "router_override_hits", "filters_used_count", "stubbed_tool_calls", "live_tools",
    "citations_out_of_range_total", "judge_errors",
)
EXAMPLE_KEYS = (
    "id", "classification", "router_override_hit", "plan", "retrieval_queries", "filters_used",
    "tools_called", "stubbed_tool_calls", "retrieval_outcome", "rag_used", "synth_chunks",
    "final_output", "citations", "citations_out_of_range", "error", "latency_ms", "scores", "judge_raw",
)
SCORE_RATE_KEYS = ("figure_match", "figure_recall", "faithfulness", "abstention_correct")
SCORE_KEYS = SCORE_RATE_KEYS + ("citations_out_of_range",)


class Checker:
    """Collects failed checks for one file."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.problems: list[str] = []

    def add(self, message: str) -> None:
        self.problems.append(f"{self.label}: {message}")

    def keys(self, obj: Any, keys: tuple[str, ...], where: str) -> bool:
        """Report each missing key; False when ``obj`` is not a dict at all."""
        if not isinstance(obj, dict):
            self.add(f"{where} is missing or not an object")
            return False
        for key in keys:
            if key not in obj:
                self.add(f"missing key {where}.{key}")
        return True

    def rates(self, obj: Any, keys: tuple[str, ...], where: str) -> None:
        """Every non-null value of ``keys`` lies within [0, 1]."""
        if not isinstance(obj, dict):
            return
        for key in keys:
            value = obj.get(key)
            if value is None:
                continue
            if isinstance(value, bool):
                value = int(value)
            if not isinstance(value, (int, float)) or not 0.0 <= value <= 1.0:
                self.add(f"{where}.{key} = {obj.get(key)!r} is outside [0, 1]")


def _common(
    c: Checker, data: dict[str, Any], kind: str, smoke: bool, config_keys: tuple[str, ...],
    explain_keys: tuple[str, ...],
) -> None:
    if data.get("kind") != kind:
        c.add(f"kind is {data.get('kind')!r}, expected {kind!r}")
    summary = data.get("summary")
    if isinstance(summary, dict) and summary.get("complete") is not True:
        c.add(f"summary.complete is {summary.get('complete')!r}, expected true")
    if data.get("partial"):
        c.add("partial is true: a --limit run is never a smoke or baseline run (plan A9)")
    config = data.get("config")
    if c.keys(config, config_keys, "config"):
        c.keys(config.get("explain"), explain_keys, "config.explain")
        if config.get("smoke") is not smoke:
            c.add(f"config.smoke is {config.get('smoke')!r} but --smoke is {smoke}")
        if config.get("offline") is True:
            c.add("config.offline is true: an offline run is never a smoke or baseline run (spec req 91d)")


def _check_chunker_scope(c: Checker, config: dict[str, Any]) -> None:
    """Schema 6: one chunker version in scope (spec reqs 47, 51) and the corpus stats' keys."""
    if "chunker_versions_in_scope" in config:
        scope = config["chunker_versions_in_scope"]
        if not isinstance(scope, dict):
            c.add("config.chunker_versions_in_scope is not an object")
        elif len(scope) > 1:
            c.add(f"config.chunker_versions_in_scope holds {len(scope)} chunker versions {sorted(scope)}: "
                  "a mixed corpus is never a smoke or baseline run (spec reqs 47, 51)")
    if "corpus_stats" in config and c.keys(config["corpus_stats"], CORPUS_STATS_KEYS, "config.corpus_stats"):
        c.rates(config["corpus_stats"], ("table_chunk_share",), "config.corpus_stats")


def check_retrieval(data: Any, *, smoke: bool) -> list[str]:
    """Checks for a ``run_retrieval`` JSON file (spec req 48)."""
    c = Checker("retrieval")
    if not c.keys(data, RETRIEVAL_TOP_KEYS, "file"):
        return c.problems
    schema = RETRIEVAL_SCHEMAS.get(data["schema_version"])
    if schema is None:
        c.add(f"schema_version is {data['schema_version']!r}, expected one of {sorted(RETRIEVAL_SCHEMAS)}")
        return c.problems
    _common(c, data, "retrieval", smoke, schema["config"], schema["explain"])
    if data["schema_version"] >= 6 and isinstance(data.get("config"), dict):
        _check_chunker_scope(c, data["config"])
    include = False
    if data["schema_version"] >= 5:
        if "include_unanswerable" not in data:
            c.add("missing key file.include_unanswerable")
        include = data.get("include_unanswerable") is True
    if include:
        diagnostic = data.get("unanswerable_diagnostic")
        if not isinstance(diagnostic, list):
            c.add("unanswerable_diagnostic is missing or not a list")
        for i, entry in enumerate(diagnostic if isinstance(diagnostic, list) else []):
            c.keys(entry, UNANSWERABLE_KEYS, f"unanswerable_diagnostic[{i}]")
        c.keys(data["summary"], ("unanswerable_top1_score_mean",), "summary")

    sections = [("summary", data["summary"])]
    if isinstance(data["by_category"], dict):
        sections += [(f"by_category.{cat}", sec) for cat, sec in data["by_category"].items()]
    for where, section in sections:
        if not c.keys(section, schema["sections"], where):
            continue
        if where == "summary":
            c.keys(section, ("n_answerable", "n_errors", "complete"), where)
        else:
            c.keys(section, ("n",), where)
        if "headline_k5" in section and c.keys(section["headline_k5"], HEADLINE_KEYS, f"{where}.headline_k5"):
            c.rates(section["headline_k5"], HEADLINE_KEYS, f"{where}.headline_k5")
        if "headline_k10" in schema["sections"] and "headline_k10" in section and c.keys(
            section["headline_k10"], HEADLINE_K10_KEYS, f"{where}.headline_k10"
        ):
            c.rates(section["headline_k10"], HEADLINE_K10_KEYS, f"{where}.headline_k10")
        if "diagnostic_k50" in section and c.keys(
            section["diagnostic_k50"], DIAGNOSTIC_KEYS, f"{where}.diagnostic_k50"
        ):
            c.rates(section["diagnostic_k50"], DIAGNOSTIC_RATE_KEYS, f"{where}.diagnostic_k50")

    for i, q in enumerate(data["questions"] if isinstance(data["questions"], list) else []):
        where = f"questions[{i}]"
        if not c.keys(q, schema["question"], where) or q.get("error"):
            continue
        if "k5" in q and c.keys(q["k5"], K5_KEYS, f"{where}.k5"):
            c.rates(q["k5"], K5_RATE_KEYS, f"{where}.k5")
            for j, item in enumerate(q["k5"].get("returned") or []):
                c.keys(item, RETURNED_KEYS, f"{where}.k5.returned[{j}]")
        if "k10" in schema["question"] and "k10" in q and c.keys(q["k10"], K10_KEYS, f"{where}.k10"):
            c.rates(q["k10"], HEADLINE_K10_KEYS, f"{where}.k10")
            if include:
                c.keys(q["k10"], K10_RERANK_KEYS, f"{where}.k10")
            for j, item in enumerate(q["k10"].get("returned") or []):
                c.keys(item, RETURNED_KEYS, f"{where}.k10.returned[{j}]")
        if "k50" in q and c.keys(q["k50"], K50_KEYS, f"{where}.k50"):
            c.rates(q["k50"], ("pool_recall",), f"{where}.k50")
            coverage = q["k50"].get("stage_coverage")
            if coverage is not None and c.keys(coverage, STAGES, f"{where}.k50.stage_coverage"):
                c.rates(coverage, STAGES, f"{where}.k50.stage_coverage")
            if q["k50"].get("counts") is not None:
                c.keys(q["k50"]["counts"], COUNT_KEYS, f"{where}.k50.counts")
    return c.problems


def check_answers(data: Any, *, smoke: bool, no_langsmith: bool) -> list[str]:
    """Checks for a ``run_answers`` JSON file (spec req 72)."""
    c = Checker("answers")
    if not c.keys(data, ANSWERS_TOP_KEYS, "file"):
        return c.problems
    # Answers files stay schema 1; a retrieval v2 snapshot is told by its own key.
    config = data["config"] if isinstance(data["config"], dict) else {}
    if "RERANK_PROVIDER" in config:  # S5 snapshot
        _common(c, data, "answers", smoke, V4_CONFIG_KEYS + ANSWERS_CONFIG_KEYS, EXPLAIN_KEYS_V2)
    elif config.get("retrieval_version") == "v2":
        _common(c, data, "answers", smoke, V2_CONFIG_KEYS + ANSWERS_CONFIG_KEYS, EXPLAIN_KEYS_V2)
    else:
        _common(c, data, "answers", smoke, CONFIG_KEYS + ANSWERS_CONFIG_KEYS, EXPLAIN_KEYS_V1)
    version = data["schema_version"]
    if version not in ANSWERS_SCHEMA_CONFIG_KEYS:
        c.add(f"schema_version is {version!r}, expected one of {sorted(ANSWERS_SCHEMA_CONFIG_KEYS)}")
    else:
        c.keys(config, ANSWERS_SCHEMA_CONFIG_KEYS[version], "config")
    judge = config.get("judge", "internal")
    if judge == "external:pending":
        c.add("config.judge is external:pending: merge the judge output first (python -m evals.judge_external "
              "ingest); an unmerged file is never a smoke or baseline run (plan J-2)")
    elif not isinstance(judge, str) or not JUDGE_RE.match(judge):
        c.add(f"config.judge is {judge!r}, expected internal or external:<label>")

    if c.keys(data["langsmith"], LANGSMITH_KEYS, "langsmith") and not no_langsmith:
        if not data["langsmith"].get("url"):
            c.add("langsmith.url is null; the run printed no experiment URL (pass --no-langsmith if intended)")
    if c.keys(data["summary"], ANSWER_SUMMARY_KEYS, "summary"):
        c.rates(data["summary"], ANSWER_RATE_KEYS, "summary")
    if isinstance(data["by_category"], dict):
        for cat, section in data["by_category"].items():
            c.rates(section, ANSWER_RATE_KEYS, f"by_category.{cat}")
    examples = data["examples"] if isinstance(data["examples"], list) else []
    # Plan A19: errored examples leave most rates, so no run with one counts.
    error_count = data["summary"].get("error_count") if isinstance(data["summary"], dict) else None
    errored = [str(e.get("id")) for e in examples if isinstance(e, dict) and e.get("error")]
    if (isinstance(error_count, int) and error_count > 0) or errored:
        c.add(f"summary.error_count is {error_count!r} (errored examples: {', '.join(errored) or 'none listed'}); "
              "a run with errored examples is never a smoke or baseline run (plan A19)")
    for i, example in enumerate(examples):
        where = f"examples[{i}]"
        if c.keys(example, EXAMPLE_KEYS, where) and "scores" in example:
            if c.keys(example["scores"], SCORE_KEYS, f"{where}.scores"):
                c.rates(example["scores"], SCORE_RATE_KEYS, f"{where}.scores")
    return c.problems


def load(path: Path) -> Any:
    """Parse a result file; exits 2 if it is missing or unreadable."""
    if not path.is_file():
        fail(f"result file not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"result file unreadable: {path}: {exc}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.check_results", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--retrieval", type=Path, required=True, help="retrieval-*.json file")
    parser.add_argument("--answers", type=Path, default=None,
                        help="answers-*.json file (required unless --retrieval-only)")
    parser.add_argument("--retrieval-only", action="store_true",
                        help="check only the retrieval file; --answers must not be given (plan A8)")
    parser.add_argument("--smoke", action="store_true", help="the files must be smoke runs")
    parser.add_argument("--no-langsmith", action="store_true", help="the answers run used --no-langsmith")
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI; conflicting or missing file arguments exit 2."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.retrieval_only and args.answers is not None:
        parser.error("--answers cannot be combined with --retrieval-only")
    if not args.retrieval_only and args.answers is None:
        parser.error("the following arguments are required: --answers (or pass --retrieval-only)")
    return args


def run(args: argparse.Namespace) -> int:
    retrieval_only = bool(getattr(args, "retrieval_only", False))
    if not retrieval_only and args.answers is None:
        fail("--answers is required unless --retrieval-only is given")
    retrieval = load(args.retrieval)
    problems = check_retrieval(retrieval, smoke=args.smoke)
    if not retrieval_only:
        problems += check_answers(load(args.answers), smoke=args.smoke, no_langsmith=args.no_langsmith)
    for problem in problems:
        print(f"FAIL {problem}")
    if problems:
        print(f"{len(problems)} check(s) failed")
        return EXIT_FAILURE
    names = args.retrieval.name if retrieval_only else f"{args.retrieval.name} and {args.answers.name}"
    print(f"OK: {names} pass{'es' if retrieval_only else ''} every check")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    bootstrap()
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
