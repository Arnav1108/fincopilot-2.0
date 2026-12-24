"""Tests for evals.check_results (plan test X3, spec req 79e, plan A9).

The valid pair is built with the runners' own scoring and summary code, so the
checker's key lists are tested against what the runners actually write.
"""
import copy
import json
import uuid
from unittest.mock import MagicMock

import pytest

from app.config import Settings
from evals import check_results, common, run_answers, run_retrieval

_DEFAULTS = Settings(_env_file=None)


def _config(*, smoke=False, answers=False, v2=True, s5=True, s6=False):
    """A config snapshot: S5's (schema 4), S3's (schema 3, ``s5=False``) or the Phase 0 shape;
    ``s6`` adds ingestion v2's chunker keys (retrieval schema 6)."""
    if v2:
        keys = check_results.V4_CONFIG_KEYS if s5 else check_results.V2_CONFIG_KEYS
        config = {key: f"value-{key}" for key in keys}
        config.update(retrieval_version="v2", offline=False, explain={"dense_leg": "plan", "uses_hnsw": True})
        if not answers:
            config["embed_cache"] = None
    else:
        config = {key: f"value-{key}" for key in check_results.CONFIG_KEYS}
        config["explain"] = {"top_k_5": "plan", "top_k_50": "plan", "uses_hnsw": True}
    if s6:
        config.update({key: f"value-{key}" for key in check_results.S6_CONFIG_KEYS})
        config["chunker_versions_in_scope"] = {"2": 3}
        config["corpus_stats"] = {"chunks": 3, "tokens_mean": 410.0, "tokens_p95": 700, "tokens_max": 700,
                                  "table_chunk_share": 0.3333}
    config["smoke"] = smoke
    if answers:
        config.update(model="gpt-4o", judge_model="gpt-4o", live_tools=False, stubbed_tools=["document_finder"])
    return config


def _retrieval_output(smoke=False, schema_version=run_retrieval.SCHEMA_VERSION, include_unanswerable=False):
    """A file as run_retrieval writes it; ``schema_version=1`` drops the S1 keys (Phase 0 shape).
    From schema 5, ``include_unanswerable`` adds the diagnostic keys (spec reqs 85-86)."""
    a, b, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    doc = uuid.uuid4()
    sets = [{a}, {b}]
    results = [MagicMock(chunk_id=cid, document_id=doc, similarity_score=0.8) for cid in (a, other, b)]
    trace = MagicMock(vector=[MagicMock(chunk_id=c) for c in (a, other, b)], fts=[MagicMock(chunk_id=a)],
                      merged=[MagicMock(chunk_id=c) for c in (a, other, b)], dense_k=150,
                      timings_ms={"embed": 1.0, "vector": 2.0, "total": 5.0})
    records = [{
        "id": "q001", "category": "cross_company", "error": None,
        "k5": run_retrieval.score_k5(results, sets, [doc, doc]),
        "k10": run_retrieval.score_k10(results, trace, sets),
        "k50": run_retrieval.score_k50(results, trace, sets, 30),
    }]
    overall, by_category = run_retrieval.summarise(records)
    summary = {"n_answerable": 1, "n_errors": 0, "complete": True, "headline_k5": overall["headline_k5"],
               "headline_k10": overall["headline_k10"], "diagnostic_k50": overall["diagnostic_k50"]}
    if schema_version == 1:
        del summary["headline_k10"]
        for record in records:
            del record["k10"]
        for section in by_category.values():
            del section["headline_k10"]
    output = {
        "kind": "retrieval", "schema_version": schema_version, "run_id": str(uuid.uuid4()), "mode": "golden",
        "config": _config(smoke=smoke, v2=schema_version >= 3, s5=schema_version >= 4, s6=schema_version >= 6),
        "duration_s": 1.0,
        "summary": summary,
        "skipped_unanswerable": {"count": 0, "ids": []}, "by_category": by_category, "questions": records,
    }
    if schema_version >= 5:
        output["include_unanswerable"] = include_unanswerable
    if include_unanswerable:
        trace.rerank_mode, trace.rerank_scores = "applied", [MagicMock(chunk_id=a, score=0.9)]
        for record in records:
            record["k10"].update(run_retrieval.rerank_fields(trace, sets))
        output["unanswerable_diagnostic"] = [{"id": "q009", "category": "unanswerable", "error": None,
                                              "rerank_mode": "applied", "rerank_scores": [], "final_count": 0}]
        summary["unanswerable_top1_score_mean"] = None
    return output


def _answers_output(smoke=False, url="https://smith.langchain.com/x", errored=0, v2=True, s5=True, judge="internal"):
    example = {
        "id": "q001", "category": "figure_text", "answerable": True, "question": "What were sales?",
        "classification": "simple", "router_override_hit": False, "plan": [], "retrieval_queries": [],
        "filters_used": False, "tools_called": [{"step_key": "step_0", "tool_name": "document_retrieval",
                                                 "status": "ok"}],
        "stubbed_tool_calls": {}, "retrieval_outcome": "retrieval_hit", "rag_used": True, "synth_chunks": [],
        "final_output": "Sales were $391B [1].", "citations": [1], "citations_out_of_range": 1, "error": None,
        "latency_ms": 12.0,
        "scores": {"figure_match": 1, "figure_recall": 1.0, "faithfulness": 0.75, "abstention_correct": True,
                   "citations_out_of_range": 1},
        "judge_raw": {"faithfulness": None, "abstention": None}, "judge_errors": {}, "abstained": False,
    }
    examples = [example]
    for i in range(errored):  # shaped as run_answers.score_example writes an errored example
        examples.append({
            **example, "id": f"q{i + 2:03d}", "final_output": "", "citations": [], "citations_out_of_range": 0,
            "error": "RuntimeError: graph blew up", "abstained": None,
            "scores": {"figure_match": 0, "figure_recall": 0.0, "faithfulness": None, "abstention_correct": None,
                       "citations_out_of_range": 0},
        })
    config = _config(smoke=smoke, answers=True, v2=v2, s5=s5)
    config["judge"] = judge  # answers schema 2 (plan J-2)
    # Schema 3 (agent v2 R46): the Phase 3 flags and the chunker settings, at their defaults.
    config.update({k: getattr(_DEFAULTS, k) for k in (*common.PHASE3_SETTINGS, *common.CHUNKER_SETTINGS)})
    if judge.startswith("external"):
        config["judge_model"] = None
    return run_answers.build_output(
        run_id=str(uuid.uuid4()), config=config, examples=examples,
        duration_s=1.0,
        langsmith={"dataset": "fincopilot-rag-golden-v1", "experiment_name": "rag-p0-x", "url": url},
        partial=False,
    )


def _files(tmp_path, retrieval, answers):
    r, a = tmp_path / "retrieval.json", tmp_path / "answers.json"
    r.write_text(json.dumps(retrieval), encoding="utf-8")
    a.write_text(json.dumps(answers), encoding="utf-8")
    return r, a


def _run(tmp_path, retrieval, answers, *extra):
    r, a = _files(tmp_path, retrieval, answers)
    args = check_results.build_parser().parse_args(["--retrieval", str(r), "--answers", str(a), *extra])
    return check_results.run(args)


def test_valid_pair_passes(tmp_path, capsys):
    assert _run(tmp_path, _retrieval_output(), _answers_output()) == 0
    assert "pass every check" in capsys.readouterr().out


def test_valid_smoke_pair_and_no_langsmith(tmp_path):
    assert _run(tmp_path, _retrieval_output(smoke=True), _answers_output(smoke=True), "--smoke") == 0
    assert _run(tmp_path, _retrieval_output(), _answers_output(url=None), "--no-langsmith") == 0


def _break(target, path, value=..., delete=False):
    data = copy.deepcopy(target)
    node = data
    for key in path[:-1]:
        node = node[key]
    if delete:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return data


@pytest.mark.parametrize("which, path, value, delete, fragment", [
    ("retrieval", ("summary", "diagnostic_k50"), None, True, "missing key summary.diagnostic_k50"),
    ("retrieval", ("questions", 0, "k50", "counts", "fts"), None, True, "missing key questions[0].k50.counts.fts"),
    ("answers", ("summary", "retrieval_miss_rate_given_routed"), None, True,
     "missing key summary.retrieval_miss_rate_given_routed"),
    ("answers", ("examples", 0, "synth_chunks"), None, True, "missing key examples[0].synth_chunks"),
    ("answers", ("config", "stubbed_tools"), None, True, "missing key config.stubbed_tools"),
    ("answers", ("summary", "error_count"), None, True, "missing key summary.error_count"),
    ("answers", ("summary", "error_rate"), None, True, "missing key summary.error_rate"),
    ("answers", ("summary", "error_rate"), 1.5, False, "summary.error_rate = 1.5 is outside [0, 1]"),
    ("retrieval", ("summary", "complete"), False, False, "summary.complete is False"),
    ("answers", ("summary", "complete"), False, False, "summary.complete is False"),
    ("retrieval", ("summary", "headline_k5", "mrr"), 1.2, False, "summary.headline_k5.mrr = 1.2 is outside [0, 1]"),
    ("answers", ("summary", "faithfulness_mean"), 1.2, False, "summary.faithfulness_mean = 1.2 is outside [0, 1]"),
    ("answers", ("examples", 0, "scores", "figure_recall"), -0.1, False, "is outside [0, 1]"),
    ("answers", ("langsmith", "url"), None, False, "langsmith.url is null"),
    ("answers", ("partial",), True, False, "partial is true"),
    ("retrieval", ("partial",), True, False, "partial is true"),
    ("retrieval", ("config", "smoke"), True, False, "config.smoke is True but --smoke is False"),
    ("retrieval", ("config", "offline"), True, False, "config.offline is true: an offline run is never"),
    ("answers", ("kind",), "retrieval", False, "kind is 'retrieval', expected 'answers'"),
])
def test_each_failed_check_exits_1(tmp_path, capsys, which, path, value, delete, fragment):
    retrieval, answers = _retrieval_output(), _answers_output()
    if which == "retrieval":
        retrieval = _break(retrieval, path, value, delete)
    else:
        answers = _break(answers, path, value, delete)
    assert _run(tmp_path, retrieval, answers) == 1
    out = capsys.readouterr().out
    assert f"FAIL {which}: " in out and fragment in out


def test_schema_1_to_6_files_pass_against_their_own_version(tmp_path):
    # Spec req 89: Phase 0 (1), S1 (2), S3 (3), S5 (4) and Phase 1 (5) files still pass; the
    # runner now writes 6 (ingestion v2 req 51). Answers files keep their own config shapes.
    assert run_retrieval.SCHEMA_VERSION == 6
    assert _run(tmp_path, _retrieval_output(include_unanswerable=True), _answers_output()) == 0
    for version in (1, 2, 3, 4, 5, 6):
        for v2, s5 in ((False, False), (True, False), (True, True)):
            assert _run(tmp_path, _retrieval_output(schema_version=version), _answers_output(v2=v2, s5=s5)) == 0


@pytest.mark.parametrize("key", check_results.S6_CONFIG_KEYS)
def test_schema_6_requires_the_chunker_keys(tmp_path, capsys, key):
    retrieval = _retrieval_output()
    del retrieval["config"][key]
    assert _run(tmp_path, retrieval, _answers_output()) == 1
    assert f"retrieval: missing key config.{key}" in capsys.readouterr().out


def test_schema_6_rejects_mixed_chunker_versions_and_checks_corpus_stats(tmp_path, capsys):
    mixed = _break(_retrieval_output(), ("config", "chunker_versions_in_scope"), {"1": 4, "2": 3})
    assert _run(tmp_path, mixed, _answers_output()) == 1
    assert "holds 2 chunker versions ['1', '2']: a mixed corpus is never" in capsys.readouterr().out
    assert _run(tmp_path, _break(_retrieval_output(), ("config", "chunker_versions_in_scope"), []),
                _answers_output()) == 1
    assert "chunker_versions_in_scope is not an object" in capsys.readouterr().out
    assert _run(tmp_path, _break(_retrieval_output(), ("config", "corpus_stats", "tokens_p95"), delete=True),
                _answers_output()) == 1
    assert "missing key config.corpus_stats.tokens_p95" in capsys.readouterr().out
    assert _run(tmp_path, _break(_retrieval_output(), ("config", "corpus_stats", "table_chunk_share"), 1.5),
                _answers_output()) == 1
    # A schema-5 file has no scope key and is still accepted; one version in scope passes.
    assert _run(tmp_path, _retrieval_output(schema_version=5), _answers_output()) == 0
    assert _run(tmp_path, _break(_retrieval_output(), ("config", "chunker_versions_in_scope"), {"1": 9}),
                _answers_output()) == 0


# Answers files are told apart by RERANK_PROVIDER itself, so it is not deleted there.
@pytest.mark.parametrize("which, key", [
    *(("retrieval", k) for k in check_results.S5_CONFIG_KEYS),
    *(("answers", k) for k in check_results.S5_CONFIG_KEYS if k != "RERANK_PROVIDER"),
])
def test_schema_4_requires_the_reranker_keys(tmp_path, capsys, which, key):
    retrieval, answers = _retrieval_output(), _answers_output()
    target = retrieval if which == "retrieval" else answers
    del target["config"][key]
    assert _run(tmp_path, retrieval, answers) == 1
    assert f"{which}: missing key config.{key}" in capsys.readouterr().out


def test_rerank_enabled_required_up_to_schema_3_only(tmp_path, capsys):
    assert "RERANK_ENABLED" not in _retrieval_output()["config"]  # spec req 90
    old = _break(_retrieval_output(schema_version=3), ("config", "RERANK_ENABLED"), delete=True)
    assert _run(tmp_path, old, _answers_output()) == 1
    assert "missing key config.RERANK_ENABLED" in capsys.readouterr().out


@pytest.mark.parametrize("key", [*check_results.S1_CONFIG_KEYS, *check_results.S3_CONFIG_KEYS, "embed_cache"])
def test_schema_3_requires_retrieval_v2_config_keys(tmp_path, capsys, key):
    assert _run(tmp_path, _break(_retrieval_output(), ("config", key), delete=True), _answers_output()) == 1
    assert f"missing key config.{key}" in capsys.readouterr().out


@pytest.mark.parametrize("which", ["retrieval", "answers"])
def test_v2_config_requires_the_dense_leg_explain(tmp_path, capsys, which):
    retrieval, answers = _retrieval_output(), _answers_output()
    target = retrieval if which == "retrieval" else answers
    target["config"]["explain"] = {"top_k_5": "plan", "top_k_50": "plan", "uses_hnsw": True}
    assert _run(tmp_path, retrieval, answers) == 1
    assert f"{which}: missing key config.explain.dense_leg" in capsys.readouterr().out


@pytest.mark.parametrize("path, fragment", [
    (("summary", "headline_k10"), "missing key summary.headline_k10"),
    (("by_category", "cross_company", "headline_k10"), "missing key by_category.cross_company.headline_k10"),
    (("summary", "headline_k10", "ndcg"), "missing key summary.headline_k10.ndcg"),
    (("questions", 0, "k10"), "missing key questions[0].k10"),
    (("questions", 0, "k10", "timings_ms"), "missing key questions[0].k10.timings_ms"),
])
def test_schema_2_file_without_k10_keys_fails(tmp_path, capsys, path, fragment):
    assert _run(tmp_path, _break(_retrieval_output(), path, delete=True), _answers_output()) == 1
    assert fragment in capsys.readouterr().out


def test_schema_2_k10_rates_are_checked(tmp_path, capsys):
    retrieval = _break(_retrieval_output(), ("summary", "headline_k10", "ndcg"), 1.5)
    assert _run(tmp_path, retrieval, _answers_output()) == 1
    assert "summary.headline_k10.ndcg = 1.5 is outside [0, 1]" in capsys.readouterr().out


def test_unknown_schema_version_fails(tmp_path, capsys):
    retrieval = _retrieval_output()
    retrieval["schema_version"] = 99
    assert _run(tmp_path, retrieval, _answers_output()) == 1
    assert "schema_version is 99, expected one of [1, 2, 3, 4, 5, 6]" in capsys.readouterr().out


# ── --retrieval-only (plan A8, test X10) ───────────────────────────────────

def _retrieval_only(tmp_path, retrieval, *extra):
    r, _ = _files(tmp_path, retrieval, _answers_output())
    return check_results.run(check_results.parse_args(["--retrieval-only", "--retrieval", str(r), *extra]))


def test_retrieval_only_valid_file_exits_0(tmp_path, capsys):
    assert _retrieval_only(tmp_path, _retrieval_output()) == 0
    assert "retrieval.json passes every check" in capsys.readouterr().out


def test_retrieval_only_offline_file_exits_1_with_one_failure(tmp_path, capsys):
    retrieval = _retrieval_output(smoke=True)
    retrieval["config"]["offline"] = True
    assert _retrieval_only(tmp_path, retrieval, "--smoke") == 1
    fails = [line for line in capsys.readouterr().out.splitlines() if line.startswith("FAIL ")]
    assert fails == ["FAIL retrieval: config.offline is true: an offline run is never a smoke or baseline run "
                     "(spec req 91d)"]


def test_retrieval_only_with_answers_exits_2(tmp_path):
    r, a = _files(tmp_path, _retrieval_output(), _answers_output())
    with pytest.raises(SystemExit) as exc:
        check_results.parse_args(["--retrieval-only", "--retrieval", str(r), "--answers", str(a)])
    assert exc.value.code == 2


def test_missing_answers_without_retrieval_only_exits_2(tmp_path):
    r, _ = _files(tmp_path, _retrieval_output(), _answers_output())
    with pytest.raises(SystemExit) as exc:
        check_results.parse_args(["--retrieval", str(r)])
    assert exc.value.code == 2


def test_counts_are_not_treated_as_rates(tmp_path):
    answers = _answers_output()
    answers["summary"]["citations_out_of_range_total"] = 7
    answers["examples"][0]["scores"]["citations_out_of_range"] = 7
    retrieval = _retrieval_output()
    retrieval["summary"]["diagnostic_k50"]["ann_truncated_count"] = 3
    assert _run(tmp_path, retrieval, answers) == 0


@pytest.mark.parametrize("extra", [(), ("--smoke",)])
def test_errored_examples_reject_smoke_and_baseline_runs(tmp_path, capsys, extra):
    """Plan A19: error_count > 0 fails the check on its own, not only through ``complete``."""
    smoke = bool(extra)
    answers = _answers_output(smoke=smoke, errored=2)
    assert (answers["summary"]["error_count"], answers["summary"]["error_rate"]) == (2, pytest.approx(2 / 3))
    answers["summary"]["complete"] = True  # isolate the error_count check
    assert _run(tmp_path, _retrieval_output(smoke=smoke), answers, *extra) == 1
    out = capsys.readouterr().out
    assert "FAIL answers: summary.error_count is 2 (errored examples: q002, q003)" in out
    assert "1 check(s) failed" in out


def test_errored_example_rejected_even_if_summary_says_zero(tmp_path, capsys):
    answers = _answers_output(errored=1)
    answers["summary"].update(error_count=0, error_rate=0.0, n_errors=0, complete=True)
    assert _run(tmp_path, _retrieval_output(), answers) == 1
    assert "summary.error_count is 0 (errored examples: q002)" in capsys.readouterr().out


def test_smoke_flag_rejects_full_run(tmp_path, capsys):
    assert _run(tmp_path, _retrieval_output(), _answers_output(), "--smoke") == 1
    out = capsys.readouterr().out
    assert "retrieval: config.smoke is False but --smoke is True" in out
    assert "answers: config.smoke is False but --smoke is True" in out


def test_replay_file_is_not_a_baseline_retrieval_file(tmp_path, capsys):
    retrieval = _retrieval_output()
    retrieval["mode"] = "replay"
    del retrieval["summary"]["diagnostic_k50"]
    assert _run(tmp_path, retrieval, _answers_output()) == 1


def test_missing_or_unreadable_file_exits_2(tmp_path):
    r, a = _files(tmp_path, _retrieval_output(), _answers_output())
    args = check_results.build_parser().parse_args(["--retrieval", str(tmp_path / "nope.json"), "--answers", str(a)])
    with pytest.raises(SystemExit) as exc:
        check_results.run(args)
    assert exc.value.code == 2
    a.write_text("{not json", encoding="utf-8")
    args = check_results.build_parser().parse_args(["--retrieval", str(r), "--answers", str(a)])
    with pytest.raises(SystemExit) as exc:
        check_results.run(args)
    assert exc.value.code == 2


def test_main_calls_bootstrap_first(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(check_results, "bootstrap", lambda: order.append("bootstrap"))
    r, a = _files(tmp_path, _retrieval_output(), _answers_output())
    original = check_results.run
    monkeypatch.setattr(check_results, "run", lambda args: order.append("run") or original(args))
    assert check_results.main(["--retrieval", str(r), "--answers", str(a)]) == 0
    assert order == ["bootstrap", "run"]


def test_schema_5_requires_include_unanswerable(tmp_path, capsys):
    retrieval = _retrieval_output()
    del retrieval["include_unanswerable"]
    assert _run(tmp_path, retrieval, _answers_output()) == 1
    assert "retrieval: missing key file.include_unanswerable" in capsys.readouterr().out
    assert _run(tmp_path, _retrieval_output(schema_version=4), _answers_output()) == 0  # not before 5


@pytest.mark.parametrize("path, fragment", [
    (("unanswerable_diagnostic",), "unanswerable_diagnostic is missing or not a list"),
    (("unanswerable_diagnostic", 0, "rerank_scores"), "missing key unanswerable_diagnostic[0].rerank_scores"),
    (("summary", "unanswerable_top1_score_mean"), "missing key summary.unanswerable_top1_score_mean"),
    (("questions", 0, "k10", "best_relevant_rerank_score"), "missing key questions[0].k10.best_relevant_rerank_score"),
])
def test_schema_5_diagnostic_keys_required_only_with_the_flag(tmp_path, capsys, path, fragment):
    retrieval = _retrieval_output(include_unanswerable=True)
    target = retrieval
    for step in path[:-1]:
        target = target[step]
    del target[path[-1]]
    assert _run(tmp_path, retrieval, _answers_output()) == 1
    assert fragment in capsys.readouterr().out


# ── J-2: answers schema 2 and config.judge (X14b) ──────────────────────────

def test_external_merged_file_passes_and_pending_is_rejected(tmp_path, capsys):
    assert run_answers.SCHEMA_VERSION == 3
    assert _run(tmp_path, _retrieval_output(), _answers_output(judge="external:claude-2026-12")) == 0
    assert _run(tmp_path, _retrieval_output(), _answers_output(judge="external:pending")) == 1
    assert "config.judge is external:pending" in capsys.readouterr().out


def test_phase0_schema_1_answers_file_passes_unchanged(tmp_path):
    phase0 = _answers_output(v2=False, s5=False)
    phase0["schema_version"] = 1
    del phase0["config"]["judge"]  # judged internally, before config.judge existed
    assert _run(tmp_path, _retrieval_output(schema_version=1), phase0) == 0


@pytest.mark.parametrize("judge, fragment", [
    (None, "missing key config.judge"), ("external:", "config.judge is 'external:'"), ("gpt", "config.judge is 'gpt'"),
])
def test_schema_2_answers_need_a_valid_judge(tmp_path, capsys, judge, fragment):
    answers = _answers_output()
    if judge is None:
        del answers["config"]["judge"]
    else:
        answers["config"]["judge"] = judge
    assert _run(tmp_path, _retrieval_output(), answers) == 1
    assert fragment in capsys.readouterr().out


# ── Agent v2 R46: answers schema 3 (plan P3-13a; T26) ─────────────────────────

def test_answers_schema_3_requires_the_phase3_and_chunker_keys():
    assert check_results.ANSWERS_SCHEMA_CONFIG_KEYS[3] == ("judge", *common.PHASE3_SETTINGS, *common.CHUNKER_SETTINGS)
    assert len(common.PHASE3_SETTINGS) == 16 and not {"QUERY_HYDE", "GROUNDING_ON_FAIL"} & set(common.PHASE3_SETTINGS)
    assert all(k in type(_DEFAULTS).model_fields for k in common.PHASE3_SETTINGS)


def test_answers_schema_2_and_3_files_pass(tmp_path):
    v3 = _answers_output()
    assert v3["schema_version"] == 3 and _run(tmp_path, _retrieval_output(), v3) == 0
    v2 = _answers_output()
    v2["schema_version"] = 2
    for key in (*common.PHASE3_SETTINGS, *common.CHUNKER_SETTINGS):
        del v2["config"][key]
    assert _run(tmp_path, _retrieval_output(), v2) == 0


@pytest.mark.parametrize("key", ["QUERY_REWRITE", "GROUNDING_CHECKS", "SYNTH_CHUNK_LABEL"])
def test_answers_schema_3_file_missing_a_key_fails(tmp_path, capsys, key):
    answers = _answers_output()
    del answers["config"][key]
    assert _run(tmp_path, _retrieval_output(), answers) == 1
    assert f"missing key config.{key}" in capsys.readouterr().out
