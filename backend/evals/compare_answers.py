"""Compare the Phase 3 OFF and ON answers arms with the adoption rule (agent v2 Q4, Q14; plan P3-14).

``python -m evals.compare_answers --off <OFF1.json> <OFF2.json> --on <ON1.json> <ON2.json>``

Offline: it reads ``run_answers`` result files (schema 3 or later) and makes no call. Each
arm has two runs; an arm's value is the mean of its two runs, each over the answerable
questions. The quality clauses, fixed before any run (plan "Acceptance rule"):

- figure_match(ON) - figure_match(OFF) > max(2 x |OFF1 - OFF2|, 0.03);
- faithfulness_mean(OFF) - faithfulness_mean(ON) <= 0.02;
- false_abstention_rate(ON) <= false_abstention_rate(OFF).

Latency is not a veto (A3, A14): the added p95 is the p95 of the pooled latencies of ON1+ON2
minus that of OFF1+OFF2, over all examples. Exit 0 when every quality clause passes and the
added p95 is <= 1.5 s; 1 when a quality clause fails; 3 when quality passes but the added
p95 is > 1.5 s (adoption then needs an explicit decision); 2 for refused input. The
per-question win/loss tables, the grounding rates and retrieval calls are printed, not gated.

Refused (exit 2): a file that is not a schema 3 answers file, has errors or is partial;
different question sets; Phase 3 flags that differ within an arm; and any SHARED_KEYS
value (SHAs, non-Phase-3 settings, models, embedding host, judge) that differs anywhere.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evals.common import (
    CHUNKER_SETTINGS,
    EXIT_FAILURE,
    EXIT_OK,
    PHASE3_SETTINGS,
    RECORDED_SETTINGS,
    fail,
    nearest_rank,
)

MIN_SCHEMA = 3
# Identical in all four files, so that OFF vs ON is a valid comparison (plan P3-14, A13): the
# code and input SHAs, the retrieval flags, models, efforts and temperatures of
# RECORDED_SETTINGS, the chunker settings (SYNTH_CHUNK_LABEL included), the embedding
# host and the judge. Only PHASE3_SETTINGS (and config.rewrite_cache, A11) may differ.
SHARED_KEYS = (
    "git_sha", "golden_sha256", "golden_question_count", "manifest_sha256", "corpus_sha256",
    *RECORDED_SETTINGS, *CHUNKER_SETTINGS, "RERANK_MODEL", "embedding_model", "embedding_base_url_host",
    "EMBEDDING_BATCH_SIZE", "model", "judge", "judge_model", "judge_prompt_sha256", "smoke", "offline",
    "live_tools", "stubbed_tools",
)
EXIT_LATENCY = 3
NOISE_FLOOR = 0.03
MAX_FAITHFULNESS_DROP = 0.02
MAX_ADDED_P95_MS = 1500.0
DECIMALS = 4
REPORTED_SUMMARY_KEYS = (
    "uncited_claim_rate", "ungrounded_figure_rate", "out_of_range_rate", "repair_rate", "abstained_heuristic_rate",
    "retrieval_calls_mean", "retrieval_calls_max", "filters_relaxed_count", "understanding_failed_count",
)


def load_run(path: Path, name: str) -> dict[str, Any]:
    """One answers file, with its examples by id."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"{path}: unreadable result file: {exc}")
    if not isinstance(data, dict) or data.get("kind") != "answers" or not isinstance(data.get("examples"), list):
        fail(f"{path}: not a run_answers result file")
    if not isinstance(data.get("schema_version"), int) or data["schema_version"] < MIN_SCHEMA:
        fail(f"{path}: schema_version {data.get('schema_version')!r}; compare_answers needs {MIN_SCHEMA} or later")
    summary = data.get("summary") or {}
    errored = sorted(e.get("id") for e in data["examples"] if e.get("error"))
    if summary.get("n_errors") != 0 or errored:
        fail(f"{path}: summary.n_errors is {summary.get('n_errors')!r} (errored: {', '.join(map(str, errored))}); "
             "a run with errors is never compared")
    if data.get("partial") or summary.get("complete") is not True:
        fail(f"{path}: a partial or incomplete run is never compared")
    return {"name": name, "path": path, "data": data, "config": data.get("config") or {},
            "examples": {e["id"]: e for e in data["examples"]}}


def _differing(runs: list[dict[str, Any]], keys: tuple[str, ...]) -> list[str]:
    first = runs[0]["config"]
    return sorted({key for run in runs[1:] for key in keys if run["config"].get(key) != first.get(key)})


def check_inputs(off: list[dict[str, Any]], on: list[dict[str, Any]]) -> None:
    """Exit 2 unless OFF vs ON differs in Phase 3 settings only (plan P3-14, A13)."""
    runs = off + on
    ids = set(runs[0]["examples"])
    for run in runs[1:]:
        if set(run["examples"]) != ids:
            fail(f"{run['path']}: its questions differ from {runs[0]['path']}")
    for arm in (off, on):
        differing = _differing(arm, PHASE3_SETTINGS)
        if differing:
            fail(f"{arm[1]['path']}: Phase 3 flags differ from {arm[0]['path']} in the same arm: {', '.join(differing)}")
    differing = _differing(runs, SHARED_KEYS)
    if differing:
        fail(f"OFF and ON differ in settings that are not Phase 3 settings: {', '.join(differing)}")


def _answerable(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in run["examples"].values() if e.get("answerable")]


def _mean_of(run: dict[str, Any], key: str) -> float:
    values = [float(e["scores"][key]) for e in _answerable(run) if e["scores"].get(key) is not None]
    if not values:
        fail(f"{run['path']}: no answerable example has a {key} score")
    return sum(values) / len(values)


def _false_abstention(run: dict[str, Any]) -> float:
    flags = [bool(e["abstained"]) for e in _answerable(run) if e.get("abstained") is not None]
    if not flags:
        fail(f"{run['path']}: no answerable example has an abstention verdict")
    return sum(flags) / len(flags)


def _p95(runs: list[dict[str, Any]]) -> float | None:
    return nearest_rank(sorted(e["latency_ms"] for r in runs for e in r["examples"].values()
                               if e.get("latency_ms") is not None), 95)


def evaluate(off: list[dict[str, Any]], on: list[dict[str, Any]]) -> dict[str, Any]:
    """The three quality clauses, with their numbers, and the latency check."""
    per_run = {r["name"]: {"figure_match": _mean_of(r, "figure_match"), "faithfulness": _mean_of(r, "faithfulness"),
                           "false_abstention": _false_abstention(r), "p95": _p95([r])} for r in off + on}
    arm = {name: {m: sum(per_run[r["name"]][m] for r in runs) / len(runs)
                  for m in ("figure_match", "faithfulness", "false_abstention")}
           for name, runs in (("OFF", off), ("ON", on))}
    noise = round(2 * abs(per_run[off[0]["name"]]["figure_match"] - per_run[off[1]["name"]]["figure_match"]), DECIMALS)
    threshold = max(noise, NOISE_FLOOR)
    gain = round(arm["ON"]["figure_match"] - arm["OFF"]["figure_match"], DECIMALS)
    drop = round(arm["OFF"]["faithfulness"] - arm["ON"]["faithfulness"], DECIMALS)
    fa_on, fa_off = round(arm["ON"]["false_abstention"], DECIMALS), round(arm["OFF"]["false_abstention"], DECIMALS)
    clauses = {"figure_match": gain > threshold, "faithfulness": drop <= MAX_FAITHFULNESS_DROP,
               "false_abstention": fa_on <= fa_off}
    p95_off, p95_on = _p95(off), _p95(on)
    added = None if p95_off is None or p95_on is None else round(p95_on - p95_off, 1)
    return {"per_run": per_run, "arm": arm, "noise": noise, "threshold": threshold, "gain": gain, "drop": drop,
            "clauses": clauses, "quality": all(clauses.values()), "p95_off": p95_off, "p95_on": p95_on,
            "added_p95": added, "latency_over": added is not None and added > MAX_ADDED_P95_MS}


def _outcome(a: Any, b: Any) -> str:
    """W when ON (b) is better than OFF (a), L when worse, = when equal or unscored."""
    if a is None or b is None or float(a) == float(b):
        return "="
    return "W" if float(b) > float(a) else "L"


def win_loss(off_run: dict[str, Any], on_run: dict[str, Any]) -> list[tuple[str, str, str, str, str]]:
    """``(id, category, figure_match, faithfulness, abstention)`` outcomes per question, sorted by id."""
    rows = []
    for qid in sorted(off_run["examples"]):
        a, b = off_run["examples"][qid]["scores"], on_run["examples"][qid]["scores"]
        rows.append((qid, off_run["examples"][qid]["category"], _outcome(a.get("figure_match"), b.get("figure_match")),
                     _outcome(a.get("faithfulness"), b.get("faithfulness")),
                     _outcome(a.get("abstention_correct"), b.get("abstention_correct"))))
    return rows


def report(result: dict[str, Any], off: list[dict[str, Any]], on: list[dict[str, Any]]) -> None:
    ok = {True: "PASS", False: "FAIL"}
    for off_run in off:
        for on_run in on:
            rows = win_loss(off_run, on_run)
            counts = "; ".join(f"{m} W {sum(r[i] == 'W' for r in rows)} L {sum(r[i] == 'L' for r in rows)}"
                               for i, m in ((2, "figure_match"), (3, "faithfulness"), (4, "abstention")))
            print(f"win/loss {off_run['name']} vs {on_run['name']}: {counts}")
            for qid, category, fm, faith, abst in rows:
                print(f"    {qid:<6} {category:<14} fm {fm}  faith {faith}  abst {abst}")
    pr, arm, c = result["per_run"], result["arm"], result["clauses"]
    runs = lambda m: "  ".join(f"{name} {v[m]:.4f}" for name, v in pr.items())  # noqa: E731
    print(f"figure_match      {runs('figure_match')}  OFF {arm['OFF']['figure_match']:.4f}  ON "
          f"{arm['ON']['figure_match']:.4f}  gain {result['gain']:+.4f}  needs > max(2 x |OFF1 - OFF2| = "
          f"{result['noise']:.4f}, {NOISE_FLOOR:.2f}) = {result['threshold']:.4f}  {ok[c['figure_match']]}")
    print(f"faithfulness      {runs('faithfulness')}  OFF {arm['OFF']['faithfulness']:.4f}  ON "
          f"{arm['ON']['faithfulness']:.4f}  drop {result['drop']:+.4f}  needs <= {MAX_FAITHFULNESS_DROP:.2f}  "
          f"{ok[c['faithfulness']]}")
    print(f"false_abstention  {runs('false_abstention')}  OFF {arm['OFF']['false_abstention']:.4f}  ON "
          f"{arm['ON']['false_abstention']:.4f}  needs ON <= OFF  {ok[c['false_abstention']]}")
    fmt = lambda v: "n/a" if v is None else f"{v:.1f}"  # noqa: E731
    per_run_p95 = "  ".join(f"{n} {fmt(v['p95'])}" for n, v in pr.items())
    print(f"latency p95 ms    {per_run_p95}  pooled OFF "
          f"{fmt(result['p95_off'])}  ON {fmt(result['p95_on'])}  added {fmt(result['added_p95'])}  "
          f"limit {MAX_ADDED_P95_MS:.0f} (not a veto)  {'OVER' if result['latency_over'] else 'within'}")
    for run in off + on:
        summary = run["data"].get("summary") or {}
        print(f"reported, not gated, {run['name']}: "
              + "  ".join(f"{k} {summary.get(k)}" for k in REPORTED_SUMMARY_KEYS))
    if not result["quality"]:
        failed = ", ".join(name for name, passed in c.items() if not passed)
        print(f"VERDICT: the rule fails ({failed}): every Phase 3 flag stays at its default")
    elif result["latency_over"]:
        print("VERDICT: the quality clauses pass but the added p95 is over 1.5 s: adoption needs an explicit decision")
    else:
        print("VERDICT: the rule holds: adopt the ON arm")


def exit_code(result: dict[str, Any]) -> int:
    if not result["quality"]:
        return EXIT_FAILURE
    return EXIT_LATENCY if result["latency_over"] else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.compare_answers", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--off", nargs=2, type=Path, required=True, metavar=("OFF1", "OFF2"),
                        help="the two OFF answers files (Phase 3 defaults)")
    parser.add_argument("--on", nargs=2, type=Path, required=True, metavar=("ON1", "ON2"),
                        help="the two ON answers files")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    off = [load_run(p, f"OFF{i}") for i, p in enumerate(args.off, 1)]
    on = [load_run(p, f"ON{i}") for i, p in enumerate(args.on, 1)]
    check_inputs(off, on)
    result = evaluate(off, on)
    report(result, off, on)
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
