"""Tests for evals.calibrate_floor (spec req 87; plan S7-2). Fixture files in tmp_path; no DB."""
import json

import pytest

from evals import calibrate_floor


def _file(tmp_path, best=(0.2, 0.4, 0.6, 0.8, None), top1=(0.1, 0.5), include=True, modes=None, error=None):
    questions = [
        {"id": f"q{i:03d}", "category": "figure_text", "error": None,
         "k10": {"rerank_mode": "applied", "rerank_scores": [], "best_relevant_rerank_score": score}}
        for i, score in enumerate(best, 1)
    ]
    for i, mode in (modes or {}).items():
        questions[i]["k10"]["rerank_mode"] = mode
    if error is not None:
        questions[error]["error"], questions[error]["k10"] = "RetrieveFailed: boom", None
    data = {
        "kind": "retrieval", "schema_version": 5, "mode": "golden", "include_unanswerable": include,
        "config": {"RERANK_PROVIDER": "voyage", "RERANK_MODEL": "rerank-3", "git_sha": "abc", "smoke": False,
                   "offline": False},
        "summary": {}, "questions": questions,
        "unanswerable_diagnostic": [
            {"id": f"u{i}", "category": "unanswerable", "error": None, "rerank_mode": "applied",
             "rerank_scores": [{"chunk_id": "c", "score": s}, {"chunk_id": "d", "score": s / 2}], "final_count": 2}
            for i, s in enumerate(top1)
        ],
    }
    path = tmp_path / "retrieval-20261213T000000Z-abc.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_percentile_interpolates_between_order_statistics():
    assert calibrate_floor.percentile([0.8, 0.2, 0.6, 0.4], 5) == pytest.approx(0.23)
    assert calibrate_floor.percentile([0.7], 5) == 0.7
    assert calibrate_floor.percentile([0.0, 1.0], 50) == 0.5


def test_floor_excludes_nulls_and_reports_both_fractions(tmp_path, capsys):
    path = _file(tmp_path)
    assert calibrate_floor.main(["--retrieval", str(path)]) == 0
    result = calibrate_floor.calibrate(json.loads(path.read_text(encoding="utf-8")))
    assert result["floor"] == pytest.approx(0.23)  # 5th percentile of 0.2/0.4/0.6/0.8; None excluded
    assert (result["n_answerable"], result["n_scored"]) == (5, 4)
    assert result["answerable_dropped"] == pytest.approx(0.25)  # 0.2 < 0.23
    assert result["unanswerable_below"] == pytest.approx(0.5)  # top-1 0.1 < 0.23 <= 0.5
    report = path.with_name(f"{path.stem}-floor.md")
    text = report.read_text(encoding="utf-8")
    assert "Proposed RERANK_FLOOR = 0.2300" in text and "voyage / rerank-3" in text
    assert "proposed RERANK_FLOOR=0.2300" in capsys.readouterr().out


@pytest.mark.parametrize("kwargs, fragment", [
    ({"include": False}, "not written by run_retrieval --include-unanswerable"),
    ({"modes": {1: "fallback"}}, "q002 k10 (fallback)"),
    ({"modes": {0: "passthrough"}}, "q001 k10 (passthrough)"),
    ({"error": 2}, "q003 k10 (error)"),
])
def test_unusable_file_exits_2(tmp_path, capsys, kwargs, fragment):
    path = _file(tmp_path, **kwargs)
    with pytest.raises(SystemExit) as exc:
        calibrate_floor.main(["--retrieval", str(path)])
    assert exc.value.code == 2 and fragment in capsys.readouterr().err
    assert not list(tmp_path.glob("*-floor.md"))


def test_non_applied_unanswerable_call_exits_2(tmp_path, capsys):
    path = _file(tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["unanswerable_diagnostic"][0]["rerank_mode"] = "circuit_open"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        calibrate_floor.main(["--retrieval", str(path)])
    assert exc.value.code == 2 and "u0 unanswerable (circuit_open)" in capsys.readouterr().err


def test_unreadable_file_exits_2(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    for path in (bad, tmp_path / "missing.json"):
        with pytest.raises(SystemExit) as exc:
            calibrate_floor.main(["--retrieval", str(path)])
        assert exc.value.code == 2


def test_no_relevant_scores_exits_1(tmp_path):
    assert calibrate_floor.main(["--retrieval", str(_file(tmp_path, best=(None, None)))]) == 1
    assert not list(tmp_path.glob("*-floor.md"))
