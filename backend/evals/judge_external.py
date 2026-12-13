"""External judge: export answers for judging outside the harness (plan J-1).

Run from ``backend/`` as::

    python -m evals.judge_external export --answers PATH [--rubric PATH]

``export`` writes ``<answers stem>-judge-input.jsonl``: one line per non-errored example
with ``id``, ``question``, ``answerable``, ``answer`` (``final_output``), ``chunks`` (the
numbered chunks the synthesizer saw, rebuilt from ``synth_chunks`` with the existing
``build_judge_context``), ``rubric_id`` and ``rubrics`` (the rubric names that apply, as
the internal judges decide them). Answers files hold chunk ids, never chunk text, so the
text is read from the database ``DATABASE_URL`` names (read-only SELECT); a chunk that is
not there exits 2. Works for Phase 0 (schema 1) files too, for re-judging parity.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from evals.common import EXIT_OK, bootstrap, fail, redact_secrets

RUBRIC_PATH = Path(__file__).resolve().parent / "rubrics" / "v1.json"
RUBRIC_NAMES = ("faithfulness", "abstention")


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.judge_external", description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export", help="write <stem>-judge-input.jsonl from an answers file")
    exp.add_argument("--answers", type=Path, required=True)
    exp.add_argument("--rubric", type=Path, default=RUBRIC_PATH)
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
    bootstrap(no_trace=True)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
