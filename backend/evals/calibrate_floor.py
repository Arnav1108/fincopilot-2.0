"""Propose a RERANK_FLOOR from a ``run_retrieval --include-unanswerable`` result file.

Run from ``backend/`` as::

    python -m evals.calibrate_floor --retrieval PATH

Spec req 87 (plan S7-2). The proposed floor is the 5th percentile (linear interpolation
between order statistics) of ``best_relevant_rerank_score`` over answerable questions
where it is not null. The report gives the floor, the fraction of those questions whose
best relevant chunk the floor would drop, and the fraction of unanswerable questions
whose top-1 rerank score is below it (one with no scores counts as below). It is written to ``<input stem>-floor.md``.

Exit codes: 0 report written; 1 no answerable question has a relevant reranked chunk;
2 unreadable input, a file not run with ``--include-unanswerable``, or any errored call
or ``rerank_mode`` other than ``applied``. Reads the file only: no database, no network.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from evals.common import EXIT_FAILURE, EXIT_OK, fail

PERCENTILE = 5


def percentile(values: list[float], pct: float) -> float:
    """Linear interpolation between order statistics (numpy's default method)."""
    ordered = sorted(values)
    rank = (len(ordered) - 1) * pct / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def load(path: Path) -> dict[str, Any]:
    """The result file, or exit 2 when it cannot be used for calibration (req 87)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read {path}: {type(exc).__name__}")
    if not isinstance(data, dict) or data.get("kind") != "retrieval" or data.get("include_unanswerable") is not True:
        fail(f"{path.name} was not written by run_retrieval --include-unanswerable")
    calls = [(f"{q['id']} k10", q.get("error"), (q.get("k10") or {}).get("rerank_mode")) for q in data["questions"]]
    calls += [(f"{e['id']} unanswerable", e.get("error"), e.get("rerank_mode")) for e in data["unanswerable_diagnostic"]]
    bad = [f"{name} ({'error' if error else mode})" for name, error, mode in calls if error or mode != "applied"]
    if bad:
        fail(f"every call must have rerank_mode=applied; not applied: {', '.join(bad)}")
    return data


def calibrate(data: dict[str, Any]) -> dict[str, Any] | None:
    """The proposal, or None when no answerable question has a relevant reranked chunk."""
    best = {q["id"]: q["k10"]["best_relevant_rerank_score"] for q in data["questions"]}
    scored = {qid: score for qid, score in best.items() if score is not None}
    if not scored:
        return None
    floor = percentile(list(scored.values()), PERCENTILE)
    top1 = {e["id"]: max((s["score"] for s in e["rerank_scores"]), default=None)
            for e in data["unanswerable_diagnostic"]}
    return {
        "floor": floor,
        "n_answerable": len(best),
        "n_scored": len(scored),
        "answerable_dropped": sum(1 for s in scored.values() if s < floor) / len(scored),
        "n_unanswerable": len(top1),
        "unanswerable_below": (sum(1 for s in top1.values() if s is None or s < floor) / len(top1)) if top1 else None,
        "best": best,
        "top1": top1,
    }


def render(path: Path, data: dict[str, Any], result: dict[str, Any]) -> str:
    config = data.get("config", {})
    fmt = lambda v: "null" if v is None else f"{v:.4f}"  # noqa: E731
    lines = [
        f"# RERANK_FLOOR calibration: {path.name}", "",
        f"- reranker: {config.get('RERANK_PROVIDER')} / {config.get('RERANK_MODEL')}",
        f"- git_sha: {config.get('git_sha')}; smoke: {config.get('smoke')}; offline: {config.get('offline')}", "",
        f"**Proposed RERANK_FLOOR = {fmt(result['floor'])}** ({PERCENTILE}th percentile of "
        f"best_relevant_rerank_score over {result['n_scored']} of {result['n_answerable']} answerable questions)", "",
        f"- answerable questions whose best relevant chunk would be dropped: {fmt(result['answerable_dropped'])}",
        f"- unanswerable questions whose top-1 score is below the floor: {fmt(result['unanswerable_below'])} "
        f"(n={result['n_unanswerable']})", "",
        "| id | kind | score |", "|---|---|---|",
    ]
    lines += [f"| {qid} | best relevant | {fmt(s)} |" for qid, s in result["best"].items()]
    lines += [f"| {qid} | unanswerable top-1 | {fmt(s)} |" for qid, s in result["top1"].items()]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.calibrate_floor", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--retrieval", type=Path, required=True, help="a run_retrieval --include-unanswerable JSON file")
    args = parser.parse_args(argv)
    data = load(args.retrieval)
    result = calibrate(data)
    if result is None:
        print("error: no answerable question has a relevant chunk among its rerank scores", file=sys.stderr)
        return EXIT_FAILURE
    out = args.retrieval.with_name(f"{args.retrieval.stem}-floor.md")
    out.write_text(render(args.retrieval, data, result), encoding="utf-8")
    print(f"proposed RERANK_FLOOR={result['floor']:.4f}; wrote {out}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
