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
only, and so is the retrieval-plus-rerank p95 (``total - embed``; A6).
Exit 0 when the rule holds, 1 when it does not, 2 on an unreadable file.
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
    config = data.get("config") or {}
    questions: dict[str, tuple[str, float]] = {}
    for q in data.get("questions") or []:
        try:
            questions[q["id"]] = (q["category"], float(q["k10"]["ndcg"]))
        except (KeyError, TypeError, ValueError):
            fail(f"{path}: question {q.get('id') if isinstance(q, dict) else q!r} has no k10.ndcg")
    if not questions:
        fail(f"{path}: no answerable questions")
    return {"path": path, "data": data, "config": config, "questions": questions}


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
    result = evaluate(arm_a, arm_b)
    report(result, arm_a, arm_b)
    return EXIT_OK if result["holds"] else EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
