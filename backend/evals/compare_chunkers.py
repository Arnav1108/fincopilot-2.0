"""Compare two retrieval arms with the chunker adoption rule (ingestion v2 Q16; plan S7-6).

``python -m evals.compare_chunkers --a <A.json> [<A2> <A3>] --b <B.json> [<B2> <B3>]``

Offline: it reads ``run_retrieval`` result files (schema 6 or later) and makes no call.
Each arm has 1 or 3 runs, the same number in both; a question's nDCG@10 is averaged
over its arm's runs. The rule, fixed before any run (plan S7-6):

(a) mean nDCG@10 of B minus A is +0.02 or more over the answerable questions;
(b) questions B wins >= questions B loses (equal to 4 decimals is a tie);
(c) no category's mean nDCG@10 is lower by more than 0.05, checked only for
    figure_text, figure_table and narrative with at least 12 answerable questions.

cross_period, cross_company and unanswerable are printed per question as information
only, and so is the retrieval-plus-rerank p95 (``total - embed``; A6). Files whose flags
differ, an arm whose runs differ in corpus or hold more than one chunker version, files
with ``n_errors > 0``, partial files and different question sets are refused (exit 2).
Exit 0 when the rule holds, 1 when it does not.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evals.common import EXIT_FAILURE, EXIT_OK, fail, nearest_rank

MIN_MEAN_GAIN = 0.02
MAX_CATEGORY_DROP = 0.05
GATED_CATEGORIES = ("figure_text", "figure_table", "narrative")
MIN_CATEGORY_N = 12
DECIMALS = 4
RUNS_PER_ARM = (1, 3)
MIN_SCHEMA = 6
# Retrieval flags that must be identical in every file of both arms (CH-3 "identical
# flags"). Ingestion-only settings (CHUNKER, EMBEDDING_*_TOKENS) are corpus properties.
FLAG_KEYS = (
    "git_sha", "smoke", "offline", "golden_sha256", "golden_question_count", "corpus_sha256",
    "embedding_model", "embedding_base_url_host", "HYBRID_SEARCH_ALPHA", "retrieval_version", "FUSION",
    "FTS_MODE", "linear_pool_multiplier", "dense_k", "fts_k", "rrf_k", "hnsw_ef_search_applied",
    "hnsw_iterative_scan", "fts_stoplist_sha256", "RERANK_PROVIDER", "RERANK_MODEL", "RERANK_CANDIDATES",
    "RERANK_MAX", "RERANK_MIN", "RERANK_FLOOR", "RERANK_TIMEOUT_S", "rerank_instruction_sha256",
    "rerank_supports_instruction", "RERANK_WITH_HEADER", "FISCAL_FILTER", "RERANK_DOC_MAX_TOKENS",
    "header_format_sha256",
)
FILE_FLAG_KEYS = ("schema_version", "mode", "include_unanswerable")
# Identical within an arm: the corpus the arm ran on.
CORPUS_KEYS = ("chunker_versions_in_scope", "chunker_config", "manifest_sha256", "corpus_stats")


def load_run(path: Path) -> dict[str, Any]:
    """One result file, or exit 2 when it cannot take part in the comparison."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"{path}: unreadable result file: {exc}")
    if not isinstance(data, dict) or data.get("kind") != "retrieval":
        fail(f"{path}: not a run_retrieval result file")
    if not isinstance(data.get("schema_version"), int) or data["schema_version"] < MIN_SCHEMA:
        fail(f"{path}: schema_version {data.get('schema_version')!r}; compare_chunkers needs {MIN_SCHEMA} or later")
    summary, config = data.get("summary") or {}, data.get("config") or {}
    if summary.get("n_errors") != 0:
        fail(f"{path}: summary.n_errors is {summary.get('n_errors')!r}; a run with errors is never compared")
    if data.get("partial") or summary.get("complete") is not True:
        fail(f"{path}: a partial or incomplete run is never compared")
    scope = config.get("chunker_versions_in_scope")
    if not isinstance(scope, dict) or len(scope) != 1:
        fail(f"{path}: chunker_versions_in_scope is {scope!r}; exactly one chunker version is required")
    questions: dict[str, tuple[str, float]] = {}
    for q in data.get("questions") or []:
        try:
            questions[q["id"]] = (q["category"], float(q["k10"]["ndcg"]))
        except (KeyError, TypeError, ValueError):
            fail(f"{path}: question {q.get('id') if isinstance(q, dict) else q!r} has no k10.ndcg")
    if not questions:
        fail(f"{path}: no answerable questions")
    for category in {c for c, _ in questions.values()}:
        n = sum(1 for c, _ in questions.values() if c == category)
        recorded = ((data.get("by_category") or {}).get(category) or {}).get("n")
        if recorded != n:
            fail(f"{path}: by_category.{category}.n is {recorded!r} but questions[] holds {n}")
    return {"path": path, "data": data, "config": config, "questions": questions}


def _flags(run: dict[str, Any]) -> dict[str, Any]:
    flags = {key: run["config"].get(key) for key in FLAG_KEYS}
    flags.update({key: run["data"].get(key) for key in FILE_FLAG_KEYS})
    flags["explain.uses_hnsw"] = (run["config"].get("explain") or {}).get("uses_hnsw")  # CH-6
    return flags


def check_inputs(arm_a: list[dict[str, Any]], arm_b: list[dict[str, Any]]) -> None:
    """Exit 2 unless the two arms can be compared."""
    if len(arm_a) not in RUNS_PER_ARM or len(arm_b) not in RUNS_PER_ARM or len(arm_a) != len(arm_b):
        fail(f"each arm needs 1 or 3 runs, the same number in both; got A={len(arm_a)}, B={len(arm_b)}")
    runs = arm_a + arm_b
    reference = _flags(runs[0])
    for run in runs[1:]:
        differing = sorted(key for key, value in _flags(run).items() if value != reference[key])
        if differing:
            fail(f"{run['path']}: flags differ from {runs[0]['path']}: {', '.join(differing)}")
    for name, arm in (("A", arm_a), ("B", arm_b)):
        for run in arm[1:]:
            differing = [key for key in CORPUS_KEYS if run["config"].get(key) != arm[0]["config"].get(key)]
            if differing:
                fail(f"arm {name}: {run['path']} ran on another corpus than {arm[0]['path']}: {', '.join(differing)}")
    ids = set(runs[0]["questions"])
    for run in runs[1:]:
        if set(run["questions"]) != ids:
            fail(f"{run['path']}: its answerable questions differ from {runs[0]['path']}")


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _arm_scores(arm: list[dict[str, Any]]) -> dict[str, float]:
    return {qid: _mean([run["questions"][qid][1] for run in arm]) for qid in arm[0]["questions"]}


def _latency_p95(arm: list[dict[str, Any]]) -> float | None:
    values = sorted(
        t["total"] - t["embed"]
        for run in arm for q in run["data"]["questions"]
        if isinstance(t := q.get("k10", {}).get("timings_ms"), dict) and "total" in t and "embed" in t
    )
    return nearest_rank(values, 95)


def evaluate(arm_a: list[dict[str, Any]], arm_b: list[dict[str, Any]]) -> dict[str, Any]:
    """The rule's three clauses, per-question deltas and per-category means."""
    a, b = _arm_scores(arm_a), _arm_scores(arm_b)
    category = {qid: cat for qid, (cat, _) in arm_a[0]["questions"].items()}
    ids = sorted(a)
    delta = {qid: round(b[qid] - a[qid], DECIMALS) for qid in ids}
    mean_delta = round(_mean([b[q] for q in ids]) - _mean([a[q] for q in ids]), DECIMALS)
    wins, losses = sum(d > 0 for d in delta.values()), sum(d < 0 for d in delta.values())
    categories = []
    for cat in sorted(set(category.values())):
        members = [q for q in ids if category[q] == cat]
        cat_delta = round(_mean([b[q] for q in members]) - _mean([a[q] for q in members]), DECIMALS)
        gated = cat in GATED_CATEGORIES and len(members) >= MIN_CATEGORY_N
        categories.append({"category": cat, "n": len(members), "a": _mean([a[q] for q in members]),
                           "b": _mean([b[q] for q in members]), "delta": cat_delta, "gated": gated,
                           "ok": not gated or cat_delta >= -MAX_CATEGORY_DROP})
    clauses = {"a": mean_delta >= MIN_MEAN_GAIN, "b": wins >= losses, "c": all(c["ok"] for c in categories)}
    return {"ids": ids, "a": a, "b": b, "category": category, "delta": delta, "mean_delta": mean_delta,
            "mean_a": _mean([a[q] for q in ids]), "mean_b": _mean([b[q] for q in ids]), "wins": wins,
            "losses": losses, "ties": len(ids) - wins - losses, "categories": categories, "clauses": clauses,
            "holds": all(clauses.values())}


def report(result: dict[str, Any], arm_a: list[dict[str, Any]], arm_b: list[dict[str, Any]]) -> None:
    ok = {True: "PASS", False: "FAIL"}
    for name, arm in (("A", arm_a), ("B", arm_b)):
        print(f"arm {name}: {len(arm)} run(s), chunker_versions_in_scope "
              f"{json.dumps(arm[0]['config']['chunker_versions_in_scope'])}")
    c = result["clauses"]
    print(f"answerable questions: {len(result['ids'])}")
    print(f"(a) mean nDCG@10  A {result['mean_a']:.4f}  B {result['mean_b']:.4f}  delta {result['mean_delta']:+.4f}"
          f"  (needs >= +{MIN_MEAN_GAIN:.4f})  {ok[c['a']]}")
    print(f"(b) per question  wins {result['wins']}  losses {result['losses']}  ties {result['ties']}"
          f"  (needs wins >= losses)  {ok[c['b']]}")
    print(f"(c) category means (gated: {', '.join(GATED_CATEGORIES)} with n >= {MIN_CATEGORY_N}; "
          f"needs delta >= -{MAX_CATEGORY_DROP:.4f})")
    print(f"    {'category':<14} {'n':>3}  {'A':>6}  {'B':>6}  {'delta':>7}  gate")
    for cat in result["categories"]:
        gate = ok[cat["ok"]] if cat["gated"] else "informational"
        print(f"    {cat['category']:<14} {cat['n']:>3}  {cat['a']:.4f}  {cat['b']:.4f}  {cat['delta']:+.4f}  {gate}")
    informational = [q for q in result["ids"] if result["category"][q] not in GATED_CATEGORIES]
    if informational:
        print("per question, informational (not part of the verdict):")
        for qid in informational:
            print(f"    {qid:<6} {result['category'][qid]:<14} A {result['a'][qid]:.4f}  B {result['b'][qid]:.4f}"
                  f"  {result['delta'][qid]:+.4f}")
    unanswerable = sorted({e["id"] for run in arm_a for e in run["data"].get("unanswerable_diagnostic") or []})
    if unanswerable:
        print(f"unanswerable, informational (no nDCG@10): {', '.join(unanswerable)}")
    p95 = {name: _latency_p95(arm) for name, arm in (("A", arm_a), ("B", arm_b))}
    if any(v is not None for v in p95.values()):
        shown = "  ".join(f"{name} {'n/a' if v is None else f'{v:.1f}'}" for name, v in p95.items())
        print(f"retrieval+rerank p95 ms (information only): {shown}")
    failed = [f"({key})" for key, passed in c.items() if not passed]
    print("VERDICT: the rule holds: adopt arm B" if result["holds"]
          else f"VERDICT: the rule fails {' '.join(failed)}: keep arm A")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.compare_chunkers", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--a", nargs="+", type=Path, required=True, help="arm A result files (the baseline, 1 or 3)")
    parser.add_argument("--b", nargs="+", type=Path, required=True, help="arm B result files (the candidate, 1 or 3)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    arm_a, arm_b = [load_run(p) for p in args.a], [load_run(p) for p in args.b]
    check_inputs(arm_a, arm_b)
    result = evaluate(arm_a, arm_b)
    report(result, arm_a, arm_b)
    return EXIT_OK if result["holds"] else EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
