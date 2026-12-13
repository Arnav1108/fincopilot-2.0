"""External judge: export answers for judging outside the harness (plan J-1).

Run from ``backend/`` as::

    python -m evals.judge_external export --answers PATH [--rubric PATH]
    python -m evals.judge_external ingest --answers PATH --judge-output PATH --label LABEL [--rubric PATH]

``export`` writes ``<answers stem>-judge-input.jsonl``: one line per non-errored example
with ``id``, ``question``, ``answerable``, ``answer`` (``final_output``), ``chunks`` (the
numbered chunks the synthesizer saw, rebuilt from ``synth_chunks`` with the existing
``build_judge_context``), ``rubric_id`` and ``rubrics`` (the rubric names that apply, as
the internal judges decide them). Answers files hold chunk ids, never chunk text, so the
text is read from the database ``DATABASE_URL`` names (read-only SELECT); a chunk that is
not there exits 2. Works for Phase 0 (schema 1) files too, for re-judging parity.

``ingest`` (plan J-2) reads the external judge's JSON list, one record per exported example:
``{id, rubric_id, faithfulness, abstained}`` (A29). Every record carries ``faithfulness``: null
where the faithfulness rubric does not apply, else a number in [0, 1] or null (no factual
claims). ``abstained`` is a required boolean. Any problem exits 1 and lists each id; an
unreadable file exits 2. On success the scores are merged, the summary and ``by_category``
are recomputed with ``run_answers.summarise``, ``config.judge`` becomes ``external:<label>``
with the rubric id and SHAs, and ``<stem>-judged.json`` is written; the input is never changed.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

from evals.common import EXIT_FAILURE, EXIT_OK, bootstrap, fail, redact_secrets

RUBRIC_PATH = Path(__file__).resolve().parent / "rubrics" / "v1.json"
RUBRIC_NAMES = ("faithfulness", "abstention")
LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def load_json(path: Path, kind: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read {kind} file {path}: {type(exc).__name__}")
    if not isinstance(data, dict):
        fail(f"{kind} file {path} is not a JSON object")
    return data


def load_rubric(path: Path = RUBRIC_PATH) -> dict[str, Any]:
    """The versioned rubric; exit 2 unless every text matches its recorded SHA-256."""
    rubric = load_json(path, "rubric")
    for name in RUBRIC_NAMES:
        entry = (rubric.get("rubrics") or {}).get(name) or {}
        text = entry.get("text")
        if not isinstance(text, str) or hashlib.sha256(text.encode("utf-8")).hexdigest() != entry.get("sha256"):
            fail(f"rubric {path}: {name} text is missing or does not match its sha256")
    return rubric


def load_answers(path: Path) -> dict[str, Any]:
    data = load_json(path, "answers")
    if data.get("kind") != "answers" or not isinstance(data.get("examples"), list):
        fail(f"{path} is not a run_answers file")
    return data


def rubrics_for(example: dict[str, Any]) -> list[str]:
    """Faithfulness only where the internal judge runs it (answerable, rag_used, non-empty)."""
    faithful = example["answerable"] and example["rag_used"] and bool((example["final_output"] or "").strip())
    return ["faithfulness", "abstention"] if faithful else ["abstention"]


async def load_chunks(session_factory: Any, ids: set[uuid.UUID]) -> dict[str, dict[str, Any]]:
    """``{chunk_id: {content, metadata}}`` shaped like the synthesizer's chunks (doc_filename label)."""
    from sqlalchemy import select

    from app.models.document import Document, DocumentChunk

    if not ids:
        return {}
    async with session_factory() as db:
        rows = await db.execute(
            select(DocumentChunk.id, DocumentChunk.content, DocumentChunk.document_id, Document.filename)
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(DocumentChunk.id.in_(ids))
        )
        return {str(cid): {"content": content, "metadata": {"document_id": str(did), "doc_filename": name}}
                for cid, content, did, name in rows.all()}


async def export(answers_path: Path, *, session_factory: Any, rubric_path: Path = RUBRIC_PATH) -> Path:
    """Write ``<stem>-judge-input.jsonl`` and return its path (plan J-1)."""
    from evals.evaluators import build_judge_context

    rubric = load_rubric(rubric_path)
    examples = [e for e in load_answers(answers_path)["examples"] if not e.get("error")]
    wanted = {str(c["chunk_id"]) for e in examples for c in e["synth_chunks"] if c.get("chunk_id")}
    chunks = await load_chunks(session_factory, {uuid.UUID(c) for c in wanted})
    missing = sorted(wanted - set(chunks))
    if missing:
        fail(f"{len(missing)} synth chunk(s) not in the database (is DATABASE_URL the eval copy?): {missing[:3]}")
    out = Path(answers_path).with_name(f"{Path(answers_path).stem}-judge-input.jsonl")
    with out.open("w", encoding="utf-8", newline="\n") as f:
        for e in examples:
            seen = [chunks[str(c["chunk_id"])] for c in e["synth_chunks"] if c.get("chunk_id")]
            line = {"id": e["id"], "question": e["question"], "answerable": e["answerable"],
                    "answer": e["final_output"], "chunks": build_judge_context(seen),
                    "rubric_id": rubric["rubric_id"], "rubrics": rubrics_for(e)}
            f.write(json.dumps(redact_secrets(line), ensure_ascii=False) + "\n")
    return out


def validate(records: Any, exported: dict[str, dict[str, Any]], rubric_id: str) -> list[str]:
    """Every problem in the judge output, each naming its id (plan J-2)."""
    if not isinstance(records, list):
        return ["judge output is not a JSON list"]
    problems, seen = [], set()
    for i, record in enumerate(records):
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            problems.append(f"record {i}: not an object with a string id")
            continue
        where = f"id {record['id']}"
        if record["id"] in seen:
            problems.append(f"{where}: duplicate record")
            continue
        seen.add(record["id"])
        example = exported.get(record["id"])
        if example is None:
            problems.append(f"{where}: unknown id (not an exported example)")
            continue
        if record.get("rubric_id") != rubric_id:
            problems.append(f"{where}: rubric_id is {record.get('rubric_id')!r}, expected {rubric_id!r}")
        if record.get("abstained") is None:
            problems.append(f"{where}: abstained is required (true or false)")
        elif not isinstance(record["abstained"], bool):
            problems.append(f"{where}: abstained is {record['abstained']!r}, expected true or false")
        score = record.get("faithfulness")
        if "faithfulness" not in record:
            problems.append(f"{where}: faithfulness is required (a number in [0, 1] or null)")
        elif score is not None and "faithfulness" not in rubrics_for(example):
            problems.append(f"{where}: faithfulness must be null (the faithfulness rubric does not apply)")
        elif score is not None and (isinstance(score, bool) or not isinstance(score, (int, float))
                                    or not 0.0 <= score <= 1.0):
            problems.append(f"{where}: faithfulness is {score!r}, expected a number in [0, 1] or null")
    problems += [f"id {i}: missing (exported but not in the judge output)" for i in exported if i not in seen]
    return problems


def merge(data: dict[str, Any], records: list[dict[str, Any]], rubric: dict[str, Any], label: str) -> dict[str, Any]:
    """The answers document with the external scores merged and the summaries recomputed."""
    from evals.run_answers import summarise

    by_id = {r["id"]: r for r in records}
    for example in data["examples"]:
        record = by_id.get(example["id"])
        if record is None:  # errored examples are not exported or judged
            continue
        score, abstained = record["faithfulness"], record["abstained"]
        example["scores"]["faithfulness"] = score
        example["scores"]["abstention_correct"] = abstained if not example["answerable"] else not abstained
        example["abstained"] = abstained
        example["judge_raw"] = {"faithfulness": None if score is None else {"score": score},
                                "abstention": {"abstained": abstained}}
        example["judge_errors"] = {}
    examples = data["examples"]
    summary = summarise(examples)
    summary["complete"] = summary["n_errors"] == 0
    summary["live_tools"] = bool(data["config"].get("live_tools"))
    data["summary"] = summary
    data["by_category"] = {c: summarise([e for e in examples if e["category"] == c])
                           for c in sorted({e["category"] for e in examples})}
    data["config"].update(judge=f"external:{label}", judge_rubric_id=rubric["rubric_id"],
                          judge_rubric_sha256={n: rubric["rubrics"][n]["sha256"] for n in RUBRIC_NAMES})
    return data


def ingest(answers_path: Path, judge_output_path: Path, label: str, *, rubric_path: Path = RUBRIC_PATH) -> Path:
    """Validate and merge the external judge output; write and return ``<stem>-judged.json``."""
    if not LABEL_RE.match(label or ""):
        fail(f"--label {label!r} must match {LABEL_RE.pattern}")
    rubric = load_rubric(rubric_path)
    data = load_answers(answers_path)
    try:
        records = json.loads(Path(judge_output_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read judge output {judge_output_path}: {type(exc).__name__}")
    exported = {e["id"]: e for e in data["examples"] if not e.get("error")}
    problems = validate(records, exported, rubric["rubric_id"])
    if problems:
        for problem in problems:
            print(f"FAIL {problem}")
        print(f"{len(problems)} problem(s) in {judge_output_path}; nothing written", file=sys.stderr)
        sys.exit(EXIT_FAILURE)
    out = Path(answers_path).with_name(f"{Path(answers_path).stem}-judged.json")
    out.write_text(json.dumps(merge(data, records, rubric, label), indent=2) + "\n", encoding="utf-8")
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.judge_external", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export", help="write <stem>-judge-input.jsonl from an answers file")
    exp.add_argument("--answers", type=Path, required=True)
    exp.add_argument("--rubric", type=Path, default=RUBRIC_PATH)
    ing = sub.add_parser("ingest", help="merge an external judge output into <stem>-judged.json")
    ing.add_argument("--answers", type=Path, required=True)
    ing.add_argument("--judge-output", type=Path, required=True)
    ing.add_argument("--label", required=True, help="who or what judged, e.g. claude-2026-12 (A29)")
    ing.add_argument("--rubric", type=Path, default=RUBRIC_PATH)
    return parser


async def _main(args: argparse.Namespace) -> int:
    from app.database import AsyncSessionFactory, engine

    try:
        out = await export(args.answers, session_factory=AsyncSessionFactory, rubric_path=args.rubric)
    finally:
        await engine.dispose()
    print(f"wrote {out}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "ingest":  # file only: no database, no network
        print(f"wrote {ingest(args.answers, args.judge_output, args.label, rubric_path=args.rubric)}")
        return EXIT_OK
    bootstrap(no_trace=True)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
