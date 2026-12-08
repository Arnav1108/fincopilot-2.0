"""Golden-set validator (spec reqs 23-32).

Run from ``backend/`` as ``python -m evals.golden.validate``. Prints every failing
question id with its reason and exits 1 on any failure, 0 when the file is valid,
and 2 when an input file is missing.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evals import metrics
from evals.common import DEFAULT_MANIFEST_PATH, EXIT_FAILURE, EXIT_OK, bootstrap, fail, load_manifest

log = structlog.get_logger("evals.golden.validate")

DEFAULT_GOLDEN_PATH = Path("evals/golden/v1.jsonl")

Category = Literal["figure_text", "figure_table", "narrative", "cross_period", "cross_company", "unanswerable"]
Unit = Literal["usd", "usd_per_share", "pct", "shares", "count", "ratio"]

# Required category counts for the full set (spec req 24).
FULL_COUNTS: dict[str, int] = {
    "figure_text": 12,
    "figure_table": 12,
    "narrative": 12,
    "cross_period": 8,
    "cross_company": 8,
    "unanswerable": 8,
}
FIGURE_CATEGORIES = ("figure_text", "figure_table")
SINGLE_ITEM_CATEGORIES = ("figure_text", "figure_table", "narrative")
MIN_QUOTE_CHARS = 30  # after metrics.normalise (spec req 29)
# Plan A10: in full validation, at least this many cross_period questions need evidence
# from 2 distinct documents, so 10-K-vs-10-Q retrieval is tested.
MIN_TWO_DOCUMENT_CROSS_PERIOD = 4


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    document: str
    answer_quote: str
    answer_pages: list[int] | None  # a human reference only; never read by a check (spec req 32)


class KeyFigure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str
    value: float  # base units: whole dollars, percent as 45.6
    unit: Unit


class GoldenQuestion(BaseModel):
    """One line of ``v1.jsonl`` (spec req 23)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^q\d{3}$")
    question: str = Field(min_length=10, max_length=500)
    category: Category
    answerable: bool = Field(strict=True)
    evidence: list[Evidence]
    reference_answer: str = Field(min_length=1)
    key_figures: list[KeyFigure]


@dataclass(frozen=True)
class Problem:
    """One validation failure. ``id`` is the question id (or ``line N`` when unknown)."""

    id: str
    reason: str
    evidence_index: int | None = None

    def __str__(self) -> str:
        where = f" evidence[{self.evidence_index}]" if self.evidence_index is not None else ""
        return f"{self.id}{where}: {self.reason}"


def ticker_of(document: str) -> str:
    """The ticker of a corpus document name ``{ticker}_{form}_{period}.htm`` (spec req 9)."""
    return document.split("_", 1)[0]


# ── Parsing (req 23) ───────────────────────────────────────────────────────

def parse_golden(path: Path) -> tuple[list[GoldenQuestion], list[Problem]]:
    """Parse every non-empty line into a ``GoldenQuestion``; schema errors become problems."""
    if not path.is_file():
        fail(f"golden file not found: {path}")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        fail(f"golden file unreadable: {path}: {exc}")
    questions: list[GoldenQuestion] = []
    problems: list[Problem] = []
    for lineno, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(Problem(f"line {lineno}", f"invalid JSON: {exc}"))
            continue
        qid = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else f"line {lineno}"
        try:
            questions.append(GoldenQuestion.model_validate(raw))
        except ValidationError as exc:
            for err in exc.errors():
                loc = ".".join(str(part) for part in err["loc"]) or "line"
                problems.append(Problem(qid, f"schema: {loc}: {err['msg']}"))
    return questions, problems


# ── Per-question rules (reqs 25-29) ────────────────────────────────────────

def check_question(q: GoldenQuestion, manifest_documents: dict[str, Any]) -> list[Problem]:
    problems: list[Problem] = []

    def add(reason: str, index: int | None = None) -> None:
        problems.append(Problem(q.id, reason, index))

    # req 25
    if q.answerable != (q.category != "unanswerable"):
        add(f"answerable={q.answerable} does not fit category {q.category}")
    if q.category == "unanswerable":
        if q.evidence:
            add("unanswerable question must have evidence == []")
        if q.key_figures:
            add("unanswerable question must have key_figures == []")
        return problems

    # req 26
    if not q.evidence:
        add("answerable question needs at least 1 evidence item")
    for i, item in enumerate(q.evidence):
        if item.document not in manifest_documents:
            add(f"document {item.document!r} is not in the manifest", i)
        # req 29
        if len(metrics.normalise(item.answer_quote)) < MIN_QUOTE_CHARS:
            add(f"answer_quote is shorter than {MIN_QUOTE_CHARS} characters after normalise", i)

    # req 27
    tickers = {ticker_of(item.document) for item in q.evidence}
    if q.category == "cross_period":
        if len(tickers) > 1:
            add(f"cross_period evidence spans several tickers: {sorted(tickers)}")
    elif q.category == "cross_company":
        if len(q.evidence) < 2:
            add("cross_company needs at least 2 evidence items")
        if len(tickers) < 2:
            add("cross_company evidence needs documents of at least 2 distinct tickers")
    elif q.category in SINGLE_ITEM_CATEGORIES and len(q.evidence) != 1:
        add(f"{q.category} needs exactly 1 evidence item, has {len(q.evidence)}")

    # req 28
    if q.category in FIGURE_CATEGORIES and not q.key_figures:
        add(f"{q.category} needs at least 1 key_figures entry")
    return problems


# ── File-level rules (reqs 23, 24) ─────────────────────────────────────────

def check_ids(questions: list[GoldenQuestion]) -> list[Problem]:
    counts = Counter(q.id for q in questions)
    return [Problem(qid, f"duplicate id ({n} lines)") for qid, n in sorted(counts.items()) if n > 1]


def check_counts(questions: list[GoldenQuestion], expected: dict[str, int], label: str) -> list[Problem]:
    problems: list[Problem] = []
    total = sum(expected.values())
    if len(questions) != total:
        problems.append(Problem(label, f"has {len(questions)} questions, expected {total}"))
    counts = Counter(q.category for q in questions)
    for category, want in expected.items():
        if counts.get(category, 0) != want:
            problems.append(Problem(label, f"has {counts.get(category, 0)} {category} questions, expected {want}"))
    return problems


def validate_file(
    golden_path: Path, manifest: dict[str, Any], *, expected_counts: dict[str, int] = FULL_COUNTS
) -> tuple[list[GoldenQuestion], list[Problem]]:
    """Schema, id, count and per-question rules. Returns the parsed questions and problems."""
    questions, problems = parse_golden(golden_path)
    problems += check_ids(questions)
    problems += check_counts(questions, expected_counts, golden_path.name)
    for q in questions:
        problems += check_question(q, manifest["documents"])
    return questions, problems


# ── Corpus rules (reqs 27a, 30, 31; plan A10) ──────────────────────────────

Chunk = tuple[uuid.UUID, uuid.UUID, str]  # (chunk_id, document_id, normalised content)


async def load_chunks(db: Any, conversation_id: uuid.UUID) -> list[Chunk]:
    """Every chunk of the manifest conversation, with its content normalised once."""
    from sqlalchemy import select

    from app.models.document import DocumentChunk

    rows = await db.execute(
        select(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.content).where(
            DocumentChunk.conversation_id == conversation_id
        )
    )
    return [(cid, did, metrics.normalise(content or "")) for cid, did, content in rows.all()]


@dataclass(frozen=True)
class MatchCount:
    """Relevant-chunk counts for one evidence item (spec req 31)."""

    id: str
    evidence_index: int
    document: str
    own_document: int
    corpus: int


def check_corpus(
    questions: list[GoldenQuestion], manifest_documents: dict[str, Any], chunks: list[Chunk]
) -> tuple[list[Problem], list[MatchCount]]:
    """Corpus match (req 30) and the labelling rule (req 27a), plus per-item match counts.

    An item must be relevant (req 34) to at least one chunk of its own labelled document.
    A question with 2 or more items fails when one chunk is relevant to every item: a
    single passage answers it, so evidence must list only that passage.
    """
    problems: list[Problem] = []
    counts: list[MatchCount] = []
    for q in questions:
        relevant: list[set[uuid.UUID]] = []
        for i, item in enumerate(q.evidence):
            windows = metrics.quote_windows(item.answer_quote)
            hits = [(cid, did) for cid, did, text in chunks if metrics.matches_windows(text, windows)]
            relevant.append({cid for cid, _ in hits})
            doc_id = manifest_documents.get(item.document)
            own = sum(1 for _, did in hits if doc_id is not None and str(did) == str(doc_id))
            counts.append(MatchCount(q.id, i, item.document, own, len(hits)))
            if doc_id is not None and own == 0:
                where = f"; found in {len(hits)} chunk(s) of other documents" if hits else ""
                problems.append(Problem(q.id, f"answer_quote matches no chunk of {item.document}{where}", i))
        if len(relevant) >= 2:
            shared = set.intersection(*relevant)
            if shared:
                problems.append(Problem(
                    q.id,
                    f"one chunk ({sorted(shared, key=str)[0]}) is relevant to every evidence item; "
                    "list only that passage (labelling rule 27a)",
                ))
    return problems, counts


def check_cross_period_mix(questions: list[GoldenQuestion]) -> list[Problem]:
    """Plan A10: at least 4 cross_period questions with evidence from 2 distinct documents.

    When the rule fails, every cross_period question without two documents is listed.
    """
    cross = [q for q in questions if q.category == "cross_period"]
    two_doc = [q for q in cross if len({item.document for item in q.evidence}) >= 2]
    if len(two_doc) >= MIN_TWO_DOCUMENT_CROSS_PERIOD:
        return []
    reason = (
        f"only {len(two_doc)} of {len(cross)} cross_period questions use 2 distinct documents; "
        f"at least {MIN_TWO_DOCUMENT_CROSS_PERIOD} must (plan A10)"
    )
    return [Problem(q.id, reason) for q in cross if q not in two_doc]


def print_match_counts(counts: list[MatchCount]) -> None:
    """Per-item duplication diagnostic (spec req 31, audit F5)."""
    print("id    ev  own  corpus  document")
    for c in counts:
        print(f"{c.id:<5} {c.evidence_index:>2} {c.own_document:>4} {c.corpus:>7}  {c.document}")


def report(problems: list[Problem]) -> None:
    for problem in problems:
        print(f"FAIL {problem}")
        log.error("validator_failed", id=problem.id, evidence_index=problem.evidence_index, reason=problem.reason)


# ── CLI ────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.golden.validate", description=__doc__.split("\n", 1)[0])
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN_PATH, help="golden .jsonl file")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH, help="seed manifest")
    return parser


async def run(args: argparse.Namespace, *, session_factory: Any) -> int:
    manifest = load_manifest(args.manifest)
    questions, problems = validate_file(args.golden, manifest)
    problems += check_cross_period_mix(questions)
    async with session_factory() as db:
        chunks = await load_chunks(db, uuid.UUID(str(manifest["conversation_id"])))
    corpus_problems, counts = check_corpus(questions, manifest["documents"], chunks)
    problems += corpus_problems
    print_match_counts(counts)
    if problems:
        report(problems)
        print(f"{len(problems)} problem(s) in {args.golden}")
        return EXIT_FAILURE
    print(f"{args.golden}: {len(questions)} questions valid")
    return EXIT_OK


async def _main(args: argparse.Namespace) -> int:
    from app.database import AsyncSessionFactory, engine

    try:
        return await run(args, session_factory=AsyncSessionFactory)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    bootstrap()
    return asyncio.run(_main(build_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
