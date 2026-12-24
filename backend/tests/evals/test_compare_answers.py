"""Tests for evals.compare_answers (agent v2 Q4, Q14; plan P3-14). Synthetic files; offline."""
import json

import pytest

from evals import compare_answers

IDS = [f"q{i:03d}" for i in range(1, 11)]  # 10 answerable questions, plus one unanswerable
ON_FLAGS = {"QUERY_REWRITE": "multi", "QUERY_ENTITY_SPLIT": "on", "RETRIEVAL_MERGE": "quota", "AGENT_PROMPTS": "v2",
            "SYNTH_PROMPT": "v2", "SYNTH_RETRIEVAL_JSON": "omit", "SOURCES_MATCH_SYNTH": True,
            "GROUNDING_CHECKS": "observe"}


def _file(tmp_path, name, *, fm=5, faith=0.8, false_abst=0, latency=1000.0, flags=None):
    """An answers file: ``fm`` of the 10 answerable questions match, the last ``false_abst`` abstain."""
    examples = [{
        "id": qid, "category": "figure_text", "answerable": True, "error": None, "latency_ms": latency,
        "abstained": i >= 10 - false_abst,
        "scores": {"figure_match": int(i < fm), "faithfulness": faith, "abstention_correct": i < 10 - false_abst},
    } for i, qid in enumerate(IDS)]
    examples.append({"id": "q011", "category": "unanswerable", "answerable": False, "error": None,
                     "latency_ms": latency, "abstained": True,
                     "scores": {"figure_match": None, "faithfulness": None, "abstention_correct": True}})
    data = {"kind": "answers", "schema_version": 3, "config": {**(flags or {})},
            "summary": {"n_errors": 0, "complete": True, "uncited_claim_rate": 0.25}, "examples": examples}
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _main(tmp_path, off=({}, {}), on=({}, {})):
    """Run the tool on two OFF and two ON files built from keyword overrides."""
    off_paths = [_file(tmp_path, f"off{i}", **kw) for i, kw in enumerate(off, 1)]
    on_paths = [_file(tmp_path, f"on{i}", **{"fm": 6, "flags": ON_FLAGS, **kw}) for i, kw in enumerate(on, 1)]
    return compare_answers.main(["--off", *map(str, off_paths), "--on", *map(str, on_paths)])


def test_every_clause_passes_exit_0_and_prints_each_clause(tmp_path, capsys):
    assert _main(tmp_path) == 0
    out = capsys.readouterr().out
    assert ("figure_match      OFF1 0.5000  OFF2 0.5000  ON1 0.6000  ON2 0.6000  OFF 0.5000  ON 0.6000  gain +0.1000"
            "  needs > max(2 x |OFF1 - OFF2| = 0.0000, 0.03) = 0.0300  PASS") in out
    assert "faithfulness" in out and "drop +0.0000  needs <= 0.02  PASS" in out
    assert "false_abstention" in out and "needs ON <= OFF  PASS" in out
    assert "pooled OFF 1000.0  ON 1000.0  added 0.0  limit 1500 (not a veto)  within" in out
    assert "win/loss OFF1 vs ON1: figure_match W 1 L 0; faithfulness W 0 L 0; abstention W 0 L 0" in out
    assert "    q006   figure_text    fm W  faith =  abst =" in out
    assert out.count("win/loss ") == 4  # every OFF x ON run pair
    assert "reported, not gated, ON2: uncited_claim_rate 0.25" in out
    assert "VERDICT: the rule holds: adopt the ON arm" in out


@pytest.mark.parametrize("on, failed", [
    (({"fm": 5}, {"fm": 5}), "figure_match"),  # no gain
    (({"faith": 0.77}, {"faith": 0.77}), "faithfulness"),  # drop 0.03
    (({"false_abst": 1}, {"false_abst": 1}), "false_abstention"),  # 0.1 > 0.0
])
def test_each_quality_clause_failing_alone_exits_1(tmp_path, capsys, on, failed):
    assert _main(tmp_path, on=on) == 1
    assert f"VERDICT: the rule fails ({failed}): every Phase 3 flag stays at its default" in capsys.readouterr().out


def test_faithfulness_drop_of_exactly_002_passes(tmp_path):
    assert _main(tmp_path, on=({"faith": 0.78}, {"faith": 0.78})) == 0


def test_quality_fail_with_latency_fail_exits_1(tmp_path, capsys):
    assert _main(tmp_path, on=({"fm": 5, "latency": 3000.0}, {"fm": 5, "latency": 3000.0})) == 1
    out = capsys.readouterr().out
    assert "added 2000.0" in out and "OVER" in out and "VERDICT: the rule fails (figure_match)" in out


def test_latency_fail_alone_exits_3(tmp_path, capsys):
    assert _main(tmp_path, on=({"latency": 2600.0}, {"latency": 2600.0})) == 3
    assert "adoption needs an explicit decision" in capsys.readouterr().out
    assert _main(tmp_path, on=({"latency": 2500.0}, {"latency": 2500.0})) == 0  # added exactly 1.5 s


def test_noise_term_wins_over_003(tmp_path, capsys):
    # OFF1 0.5 and OFF2 0.6: the noise term 2 x 0.1 = 0.2 replaces the 0.03 floor.
    off = ({"fm": 5}, {"fm": 6})
    assert _main(tmp_path, off=off, on=({"fm": 7}, {"fm": 8})) == 1  # gain 0.2 is not > 0.2
    assert "needs > max(2 x |OFF1 - OFF2| = 0.2000, 0.03) = 0.2000  FAIL" in capsys.readouterr().out
    assert _main(tmp_path, off=off, on=({"fm": 8}, {"fm": 8})) == 0  # gain 0.25


def test_pooled_p95_over_all_examples():
    runs = [{"examples": {f"q{i}": {"latency_ms": float(i)} for i in range(1, 21)}},
            {"examples": {f"q{i}": {"latency_ms": float(100 + i)} for i in range(1, 21)}}]
    # Nearest rank: the 38th of the 40 pooled values, and the 19th of one run's 20.
    assert compare_answers._p95(runs) == 118.0 and compare_answers._p95(runs[:1]) == 19.0
