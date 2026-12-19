"""Tests for evals.compare_chunkers (ingestion v2 plan S7-6, Q16). Synthetic result files only."""
import json

import pytest

from evals import compare_chunkers

# 12 questions in each gated category plus 4 cross_period and 4 cross_company (44 answerable).
CATEGORIES = ["figure_text"] * 12 + ["figure_table"] * 12 + ["narrative"] * 12 + ["cross_period"] * 4 + \
    ["cross_company"] * 4
IDS = [f"q{i + 1:03d}" for i in range(len(CATEGORIES))]
BASE = 0.5


def _file(tmp_path, name, scores, *, version="1", config=None, timings=False, **top):
    """A schema-6 retrieval file whose question i has nDCG@10 ``scores[i]``."""
    questions = []
    for qid, cat, ndcg in zip(IDS, CATEGORIES, scores):
        k10 = {"ndcg": ndcg}
        if timings:
            k10["timings_ms"] = {"embed": 10.0, "total": 10.0 + 100.0 * ndcg}
        questions.append({"id": qid, "category": cat, "error": None, "k10": k10})
    by_category = {cat: {"n": CATEGORIES.count(cat)} for cat in set(CATEGORIES)}
    cfg = {key: f"value-{key}" for key in compare_chunkers.FLAG_KEYS}
    cfg.update(explain={"dense_leg": "plan", "uses_hnsw": True}, chunker_versions_in_scope={version: 1000},
               chunker_config={"v": version}, manifest_sha256=f"m{version}", corpus_stats={"chunks": 1000})
    cfg.update(config or {})
    data = {"kind": "retrieval", "schema_version": 6, "mode": "golden", "include_unanswerable": False,
            "config": cfg, "summary": {"n_errors": 0, "complete": True}, "by_category": by_category,
            "questions": questions, **top}
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _arms(tmp_path, a_scores, b_scores, runs=1, **kwargs):
    a = [_file(tmp_path, f"a{i}", s) for i, s in enumerate(a_scores if runs > 1 else [a_scores])]
    b = [_file(tmp_path, f"b{i}", s, version="2", **kwargs) for i, s in enumerate(b_scores if runs > 1 else [b_scores])]
    return ["--a", *a, "--b", *b]


def _shift(by_category):
    """BASE plus a per-category shift."""
    return [BASE + by_category.get(cat, 0.0) for cat in CATEGORIES]


def _run(argv, capsys):
    code = compare_chunkers.main(argv)
    return code, capsys.readouterr().out


def test_pass_with_an_informational_category_down(tmp_path, capsys):
    # Gated categories +0.08; cross_period -0.30 is informational and does not fail (c).
    a, b = _shift({}), _shift({"figure_text": 0.08, "figure_table": 0.08, "narrative": 0.08, "cross_period": -0.3})
    code, out = _run(_arms(tmp_path, a, b), capsys)
    assert code == 0, out
    assert "(a) mean nDCG@10  A 0.5000  B 0.5382  delta +0.0382" in out and "wins 36  losses 4  ties 4" in out
    assert "cross_period     4  0.5000  0.2000  -0.3000  informational" in out
    assert "figure_table    12  0.5000  0.5800  +0.0800  PASS" in out
    assert "per question, informational" in out and "q037   cross_period" in out
    assert "VERDICT: the rule holds: adopt arm B" in out and "p95" not in out


def test_clause_a_alone_fails(tmp_path, capsys):
    code, out = _run(_arms(tmp_path, _shift({}), [s + 0.01 for s in _shift({})]), capsys)
    assert code == 1 and "delta +0.0100" in out and "VERDICT: the rule fails (a): keep arm A" in out


def test_mean_gain_of_exactly_0_02_passes(tmp_path, capsys):
    code, out = _run(_arms(tmp_path, _shift({}), [s + 0.02 for s in _shift({})]), capsys)
    assert code == 0 and "delta +0.0200" in out


def test_clause_b_alone_fails(tmp_path, capsys):
    # In each gated category 4 questions gain 0.2 and 8 lose 0.01: means rise, losses outnumber wins.
    b = list(_shift({}))
    for start in (0, 12, 24):
        for i in range(start, start + 12):
            b[i] += 0.2 if i - start < 4 else -0.01
    code, out = _run(_arms(tmp_path, _shift({}), b), capsys)
    assert code == 1 and "wins 12  losses 24  ties 8" in out and "VERDICT: the rule fails (b): keep arm A" in out


def test_clause_c_alone_fails(tmp_path, capsys):
    b = _shift({"figure_text": 0.15, "narrative": 0.15, "figure_table": -0.06})
    code, out = _run(_arms(tmp_path, _shift({}), b), capsys)
    assert code == 1 and "figure_table    12  0.5000  0.4400  -0.0600  FAIL" in out
    assert "VERDICT: the rule fails (c): keep arm A" in out


def test_a_drop_of_exactly_0_05_is_allowed(tmp_path, capsys):
    b = _shift({"figure_text": 0.15, "narrative": 0.15, "figure_table": -0.05})
    code, out = _run(_arms(tmp_path, _shift({}), b), capsys)
    assert code == 0 and "-0.0500  PASS" in out


def test_differences_below_4_decimals_are_ties(tmp_path, capsys):
    code, out = _run(_arms(tmp_path, _shift({}), [s + 0.00004 for s in _shift({})]), capsys)
    assert code == 1 and "wins 0  losses 0  ties 44" in out and "fails (a)" in out


def test_three_run_arms_average_each_question(tmp_path, capsys):
    a = [_shift({})] * 3
    b = [_shift({}), _shift({}), [s + 0.09 for s in _shift({})]]  # mean +0.03; the first run alone is +0
    code, out = _run(_arms(tmp_path, a, b, runs=3), capsys)
    assert code == 0 and "arm A: 3 run(s)" in out and "delta +0.0300" in out


def test_latency_p95_is_printed_but_never_gates(tmp_path, capsys):
    b = [s + 0.05 for s in _shift({})]
    argv = ["--a", _file(tmp_path, "a", _shift({}), timings=True), "--b", _file(tmp_path, "b", b, version="2",
                                                                              timings=True)]
    code, out = _run(argv, capsys)
    assert code == 0 and "retrieval+rerank p95 ms (information only): A 50.0  B 55.0" in out


@pytest.mark.parametrize("mutate, fragment", [
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2", config={"FUSION": "linear"})],
     "flags differ from"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2",
                                                          config={"explain": {"uses_hnsw": False}})],
     "explain.uses_hnsw"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2", include_unanswerable=True)],
     "include_unanswerable"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2",
                                                          summary={"n_errors": 1, "complete": True})],
     "n_errors is 1"),
    (lambda tp, s: ["--a", _file(tp, "a", s, config={"chunker_versions_in_scope": {"1": 5, "2": 5}}),
                    "--b", _file(tp, "b", s, version="2")], "exactly one chunker version"),
    (lambda tp, s: ["--a", _file(tp, "a", s), _file(tp, "a2", s, config={"manifest_sha256": "other"}),
                    _file(tp, "a3", s), "--b", *[_file(tp, f"b{i}", s, version="2") for i in range(3)]],
     "ran on another corpus"),
    (lambda tp, s: ["--a", _file(tp, "a", s), _file(tp, "a2", s), "--b", _file(tp, "b", s, version="2"),
                    _file(tp, "b2", s, version="2")], "each arm needs 1 or 3 runs"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", *[_file(tp, f"b{i}", s, version="2") for i in range(3)]],
     "the same number in both"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2", schema_version=5)],
     "needs 6 or later"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2", partial=True)],
     "partial or incomplete"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s[:-1], version="2",
                                                          by_category={c: {"n": CATEGORIES[:-1].count(c)}
                                                                       for c in set(CATEGORIES)})],
     "answerable questions differ"),
    (lambda tp, s: ["--a", _file(tp, "a", s), "--b", _file(tp, "b", s, version="2",
                                                          by_category={"figure_text": {"n": 3}})],
     "by_category."),
    (lambda tp, s: ["--a", str(tp / "missing.json"), "--b", _file(tp, "b", s, version="2")], "unreadable"),
])
def test_bad_inputs_exit_2(tmp_path, capsys, mutate, fragment):
    with pytest.raises(SystemExit) as exc:
        compare_chunkers.main(mutate(tmp_path, _shift({})))
    assert exc.value.code == 2
    assert fragment in capsys.readouterr().err


def test_corpus_keys_may_differ_between_arms_but_flags_may_not(tmp_path, capsys):
    # The arms differ in chunker version, config, manifest and stats (the corpus) and nothing else.
    code, _ = _run(_arms(tmp_path, _shift({}), [s + 0.05 for s in _shift({})]), capsys)
    assert code == 0
    assert set(compare_chunkers.CORPUS_KEYS).isdisjoint(compare_chunkers.FLAG_KEYS)
    assert "CHUNKER" not in compare_chunkers.FLAG_KEYS
