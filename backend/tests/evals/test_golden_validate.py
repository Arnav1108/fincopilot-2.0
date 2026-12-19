"""Tests for evals.golden.validate (spec tests 12, 13, 13a; plan X4).

The corpus tests are DB-backed against ``fincopilot_test`` through the root conftest
(plan A2).
"""
import asyncio
import json
import uuid

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.conversation import Conversation
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.models.user import User
from evals.golden import validate
from tests._db import TEST_DATABASE_URL

TEST_URL = TEST_DATABASE_URL

AAPL_K = "AAPL_10-K_2024-09-28.htm"
AAPL_Q = "AAPL_10-Q_2024-12-28.htm"
MSFT_K = "MSFT_10-K_2024-06-30.htm"
MANIFEST_DOCS = {AAPL_K: "00000000-0000-0000-0000-00000000000a",
                 AAPL_Q: "00000000-0000-0000-0000-00000000000b",
                 MSFT_K: "00000000-0000-0000-0000-00000000000c"}
QUOTE = "Total net sales were 391,035 million for the fiscal year ended September 28"
QUOTE_2 = "Microsoft Cloud revenue increased 23 percent to 137.4 billion this fiscal year"
QUOTE_Q = "Total net sales for the three months ended December 28 were 124,300 million"


def _ev(document=AAPL_K, quote=QUOTE, pages=None):
    return {"document": document, "answer_quote": quote, "answer_pages": pages}


def _q(qid, category, **overrides):
    base = {
        "id": qid,
        "question": f"Golden question {qid} about the corpus?",
        "category": category,
        "answerable": category != "unanswerable",
        "evidence": [] if category == "unanswerable" else [_ev()],
        "reference_answer": "Reference answer.",
        "key_figures": [{"label": "net sales", "value": 391035000000, "unit": "usd"}]
        if category in ("figure_text", "figure_table") else [],
    }
    if category == "cross_company":
        base["evidence"] = [_ev(AAPL_K), _ev(MSFT_K, QUOTE_2)]
    if category == "cross_period":
        base["evidence"] = [_ev(AAPL_K), _ev(AAPL_Q, QUOTE_Q)]
    base.update(overrides)
    return base


def _valid_set(two_document_cross_period=4):
    """60 valid questions with the counts of spec req 24. The first
    ``two_document_cross_period`` cross_period questions use 2 documents (plan A10)."""
    lines, n = [], 0
    for category, count in validate.FULL_COUNTS.items():
        for i in range(count):
            n += 1
            line = _q(f"q{n:03d}", category)
            if category == "cross_period" and i >= two_document_cross_period:
                line["evidence"] = [_ev(AAPL_K)]
            lines.append(line)
    return lines


def _write(tmp_path, lines, name="v1.jsonl"):
    path = tmp_path / name
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def _manifest_file(tmp_path, documents=None):
    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:rag-golden-v1",
        "user_id": "00000000-0000-0000-0000-000000000001",
        "conversation_id": "00000000-0000-0000-0000-000000000002",
        "seeded_at": "2026-12-09T00:00:00Z",
        "documents": documents or MANIFEST_DOCS,
        "chunk_counts": {name: 3 for name in (documents or MANIFEST_DOCS)},
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _problems(tmp_path, lines):
    _, problems = validate.validate_file(_write(tmp_path, lines), {"documents": MANIFEST_DOCS})
    return problems


def _with(index, **overrides):
    lines = _valid_set()
    lines[index] = {**lines[index], **overrides}
    return lines


# indices into _valid_set(): figure_text 0-11, figure_table 12-23, narrative 24-35,
# cross_period 36-43, cross_company 44-51, unanswerable 52-59
FT, FTAB, NARR, XP, XC, UNANS = 0, 12, 24, 36, 44, 52


def test_valid_set_passes(tmp_path):
    assert _problems(tmp_path, _valid_set()) == []


# ── req 23: schema ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("overrides, fragment", [
    ({"id": "q1"}, "schema: id"),
    ({"id": "Q001"}, "schema: id"),
    ({"question": "short?"}, "schema: question"),
    ({"question": "x" * 501}, "schema: question"),
    ({"category": "figures"}, "schema: category"),
    ({"answerable": "yes"}, "schema: answerable"),
    ({"reference_answer": ""}, "schema: reference_answer"),
    ({"key_figures": [{"label": "x", "value": 1.0, "unit": "eur"}]}, "schema: key_figures.0.unit"),
    ({"key_figures": [{"label": "x", "unit": "usd"}]}, "schema: key_figures.0.value"),
    ({"evidence": [{"document": AAPL_K, "answer_quote": QUOTE}]}, "schema: evidence.0.answer_pages"),
    ({"evidence": [{**_ev(), "answer_pages": ["3"]}]}, "schema: evidence.0.answer_pages"),
    ({"extra_field": 1}, "schema: extra_field"),
])
def test_schema_rule_failures(tmp_path, overrides, fragment):
    problems = _problems(tmp_path, _with(FT, **overrides))
    assert any(fragment in p.reason for p in problems), problems


def test_schema_passing_variants(tmp_path):
    lines = _valid_set()
    lines[FT]["evidence"] = [_ev(pages=[3, 4])]
    lines[FT]["question"] = "x" * 500
    lines[FT]["key_figures"] = [{"label": "eps", "value": 6, "unit": "usd_per_share"}]
    assert _problems(tmp_path, lines) == []


def test_invalid_json_and_duplicate_ids(tmp_path):
    lines = _valid_set()
    lines[1]["id"] = lines[0]["id"]
    path = _write(tmp_path, lines)
    path.write_text(path.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")
    _, problems = validate.validate_file(path, {"documents": MANIFEST_DOCS})
    reasons = [str(p) for p in problems]
    assert any(r.startswith("line 61: invalid JSON") for r in reasons)
    assert any(r == "q001: duplicate id (2 lines)" for r in reasons)


# ── req 24: counts ─────────────────────────────────────────────────────────

def test_wrong_total_rejected(tmp_path):
    problems = _problems(tmp_path, _valid_set()[:-1])
    assert any("has 59 questions, expected 60" in p.reason for p in problems)
    assert any("has 7 unanswerable questions, expected 8" in p.reason for p in problems)


def test_wrong_category_mix_rejected(tmp_path):
    lines = _valid_set()
    lines[NARR] = _q(lines[NARR]["id"], "figure_text")
    problems = _problems(tmp_path, lines)
    assert any("has 13 figure_text questions, expected 12" in p.reason for p in problems)
    assert any("has 11 narrative questions, expected 12" in p.reason for p in problems)


# ── req 25: answerable iff not unanswerable ────────────────────────────────

def test_answerable_category_mismatch(tmp_path):
    assert any("answerable=False" in p.reason for p in _problems(tmp_path, _with(NARR, answerable=False)))
    assert any("answerable=True" in p.reason for p in _problems(tmp_path, _with(UNANS, answerable=True)))


def test_unanswerable_needs_empty_evidence_and_figures(tmp_path):
    problems = _problems(tmp_path, _with(UNANS, evidence=[_ev()]))
    assert any("evidence == []" in p.reason for p in problems)
    problems = _problems(tmp_path, _with(UNANS, key_figures=[{"label": "x", "value": 1, "unit": "usd"}]))
    assert any("key_figures == []" in p.reason for p in problems)


# ── req 26: evidence present and in the manifest ───────────────────────────

def test_answerable_needs_evidence(tmp_path):
    problems = _problems(tmp_path, _with(NARR, evidence=[]))
    assert any("at least 1 evidence item" in p.reason for p in problems)


def test_evidence_document_must_be_in_manifest(tmp_path):
    problems = _problems(tmp_path, _with(NARR, evidence=[_ev("JPM_10-K_2024-12-31.htm")]))
    assert [(p.evidence_index, "not in the manifest" in p.reason) for p in problems] == [(0, True)]


# ── req 27: evidence count rules ───────────────────────────────────────────

@pytest.mark.parametrize("index", [FT, FTAB, NARR])
def test_single_item_categories_need_exactly_one(tmp_path, index):
    problems = _problems(tmp_path, _with(index, evidence=[_ev(), _ev(AAPL_Q)]))
    assert any("needs exactly 1 evidence item, has 2" in p.reason for p in problems)


def test_cross_period_single_item_passes(tmp_path):
    assert _problems(tmp_path, _with(XP + 7, evidence=[_ev(AAPL_K)])) == []


def test_cross_period_two_documents_same_ticker_passes(tmp_path):
    assert _problems(tmp_path, _with(XP, evidence=[_ev(AAPL_K), _ev(AAPL_Q)])) == []


def test_cross_period_two_tickers_fails(tmp_path):
    problems = _problems(tmp_path, _with(XP, evidence=[_ev(AAPL_K), _ev(MSFT_K, QUOTE_2)]))
    assert any("spans several tickers" in p.reason for p in problems)


def test_cross_company_needs_two_items_from_two_tickers(tmp_path):
    problems = _problems(tmp_path, _with(XC, evidence=[_ev(AAPL_K)]))
    assert any("at least 2 evidence items" in p.reason for p in problems)
    problems = _problems(tmp_path, _with(XC, evidence=[_ev(AAPL_K), _ev(AAPL_Q)]))
    assert any("at least 2 distinct tickers" in p.reason for p in problems)


# ── req 28: key figures ────────────────────────────────────────────────────

@pytest.mark.parametrize("index", [FT, FTAB])
def test_figure_categories_need_key_figures(tmp_path, index):
    assert any("key_figures entry" in p.reason for p in _problems(tmp_path, _with(index, key_figures=[])))


def test_narrative_may_have_no_key_figures(tmp_path):
    assert _problems(tmp_path, _with(NARR, key_figures=[])) == []


# ── req 29: quote length after normalise ───────────────────────────────────

def test_short_quote_rejected_after_normalise(tmp_path):
    # 35 raw characters, but only 21 once punctuation, symbols and extra spaces go.
    quote = "$ 1,234.5 % -- total, net sales!!!!"
    assert len(quote) >= 30
    problems = _problems(tmp_path, _with(NARR, evidence=[_ev(quote=quote)]))
    assert any(p.evidence_index == 0 and "shorter than 30" in p.reason for p in problems)


def test_ticker_of():
    assert validate.ticker_of("AAPL_10-K_2024-09-28.htm") == "AAPL"


# ── DB-backed corpus checks (tests 13, 13a; plan X4) ──────────────────────

OTHER_QUOTE = "Operating expenses increased primarily due to higher research and development headcount"
SHARED = OTHER_QUOTE + " and " + QUOTE_2  # one chunk relevant to both quotes


@pytest.fixture
async def session_factory():
    engine = create_async_engine(TEST_URL, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def corpus(session_factory, tmp_path):
    """AAPL 10-K, AAPL 10-Q and MSFT 10-K, each holding its quotes in separate chunks."""
    contents = {
        AAPL_K: [QUOTE, "Filler about accounting policies.", SHARED],
        AAPL_Q: [QUOTE_Q, "Filler about the quarter."],
        MSFT_K: [QUOTE_2, OTHER_QUOTE],
    }
    async with session_factory() as db:
        user = User(clerk_user_id=f"test_{uuid.uuid4()}")
        db.add(user)
        await db.commit()
        conv = Conversation(user_id=user.id, title="validate test")
        db.add(conv)
        await db.commit()
        documents = {}
        for name, chunks in contents.items():
            doc = Document(user_id=user.id, conversation_id=conv.id, filename=name,
                           doc_type=DocumentType.filing_10k, status=DocumentStatus.ready, chunk_count=len(chunks))
            db.add(doc)
            await db.commit()
            documents[name] = str(doc.id)
            for i, content in enumerate(chunks):
                db.add(DocumentChunk(document_id=doc.id, user_id=user.id, conversation_id=conv.id,
                                     chunk_index=i, content=content))
            await db.commit()
        user_id, conv_id = user.id, conv.id
    manifest = {
        "version": 1, "corpus_sha256": "0" * 64, "clerk_user_id": "eval:test", "user_id": str(user_id),
        "conversation_id": str(conv_id), "seeded_at": "2026-12-09T00:00:00Z", "documents": documents,
        "chunk_counts": {name: len(c) for name, c in contents.items()},
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    yield {"manifest_path": path, "documents": documents}
    async with session_factory() as db:
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


async def _run(session_factory, corpus, tmp_path, lines):
    golden = _write(tmp_path, lines)
    args = validate.build_parser().parse_args(["--golden", str(golden), "--manifest", str(corpus["manifest_path"])])
    return await validate.run(args, session_factory=session_factory)


async def test_full_valid_set_exits_0_and_prints_match_counts(session_factory, corpus, tmp_path, capsys):
    assert await _run(session_factory, corpus, tmp_path, _valid_set()) == 0
    out = capsys.readouterr().out
    assert "60 questions valid" in out
    # req 31: q001's quote has 1 relevant chunk in its own document and 1 in the corpus.
    assert f"q001   0    1       1  {AAPL_K}" in out


def test_missing_inputs_exit_2(tmp_path):
    manifest = _manifest_file(tmp_path)
    golden = _write(tmp_path, _valid_set())
    for argv in (["--golden", str(tmp_path / "x.jsonl"), "--manifest", str(manifest)],
                 ["--golden", str(golden), "--manifest", str(tmp_path / "m.json")]):
        with pytest.raises(SystemExit) as exc:
            asyncio.run(validate.run(validate.build_parser().parse_args(argv), session_factory=None))
        assert exc.value.code == 2


async def test_schema_failure_exits_1_with_question_id(session_factory, corpus, tmp_path, capsys):
    assert await _run(session_factory, corpus, tmp_path, _with(FT, id="q1")) == 1
    assert "FAIL q1" in capsys.readouterr().out


# test 13
async def test_quote_only_in_another_document_fails(session_factory, corpus, tmp_path, capsys):
    lines = _with(NARR, evidence=[_ev(AAPL_K, QUOTE_Q)])  # QUOTE_Q lives in AAPL_Q only
    assert await _run(session_factory, corpus, tmp_path, lines) == 1
    out = capsys.readouterr().out
    assert f"FAIL q025 evidence[0]: answer_quote matches no chunk of {AAPL_K}; found in 1 chunk(s)" in out


async def test_quote_in_no_chunk_fails(session_factory, corpus, tmp_path, capsys):
    lines = _with(NARR, evidence=[_ev(AAPL_K, "This sentence appears nowhere in the seeded fixture corpus")])
    assert await _run(session_factory, corpus, tmp_path, lines) == 1
    assert f"FAIL q025 evidence[0]: answer_quote matches no chunk of {AAPL_K}\n" in capsys.readouterr().out


async def test_quote_in_own_document_passes_despite_punctuation(session_factory, corpus, tmp_path):
    quote = "Total net sales were $391,035 million, for the fiscal year ended September 28"
    assert await _run(session_factory, corpus, tmp_path, _with(NARR, evidence=[_ev(AAPL_K, quote)])) == 0


# test 13a
async def test_labelling_rule_one_chunk_holding_every_quote_fails(session_factory, corpus, tmp_path, capsys):
    # SHARED (an AAPL_K chunk) holds both quotes, so one passage answers the question.
    lines = _with(XC, evidence=[_ev(AAPL_K, OTHER_QUOTE), _ev(MSFT_K, QUOTE_2)])
    assert await _run(session_factory, corpus, tmp_path, lines) == 1
    assert "relevant to every evidence item; list only that passage" in capsys.readouterr().out


def _as_chunker(corpus, version):
    path = corpus["manifest_path"]
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "chunker_version": version}),
                    encoding="utf-8")


# Ingestion v2 plan S7-4c (req 53, Q15): on a chunker_version=2 manifest the labelling rule is a warning.
async def test_labelling_rule_is_a_warning_on_a_v2_manifest(session_factory, corpus, tmp_path, capsys):
    _as_chunker(corpus, 2)
    lines = _with(XC, evidence=[_ev(AAPL_K, OTHER_QUOTE), _ev(MSFT_K, QUOTE_2)])
    assert await _run(session_factory, corpus, tmp_path, lines) == 0
    out = capsys.readouterr().out
    assert "WARN q0" in out and "relevant to every evidence item; list only that passage" in out
    assert "FAIL" not in out and "60 questions valid" in out


async def test_relevance_rule_still_fails_on_a_v2_manifest_and_v1_still_fails_labelling(
    session_factory, corpus, tmp_path, capsys
):
    _as_chunker(corpus, 2)
    missing = _with(NARR, evidence=[_ev(AAPL_K, "This sentence appears nowhere in the seeded fixture corpus")])
    assert await _run(session_factory, corpus, tmp_path, missing) == 1
    assert f"FAIL q025 evidence[0]: answer_quote matches no chunk of {AAPL_K}" in capsys.readouterr().out
    _as_chunker(corpus, 1)  # an explicit version 1 behaves like a manifest without the key
    lines = _with(XC, evidence=[_ev(AAPL_K, OTHER_QUOTE), _ev(MSFT_K, QUOTE_2)])
    assert await _run(session_factory, corpus, tmp_path, lines) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "WARN" not in out


async def test_labelling_rule_quotes_in_different_chunks_pass(session_factory, corpus, tmp_path):
    lines = _with(XC, evidence=[_ev(AAPL_K, QUOTE), _ev(MSFT_K, QUOTE_2)])
    assert await _run(session_factory, corpus, tmp_path, lines) == 0


# plan X4 (A10); the --smoke half is in the smoke tests
async def test_three_two_document_cross_period_questions_fail(session_factory, corpus, tmp_path, capsys):
    assert await _run(session_factory, corpus, tmp_path, _valid_set(two_document_cross_period=3)) == 1
    out = capsys.readouterr().out
    listed = sorted(line.split(":", 1)[0][5:] for line in out.splitlines()
                    if line.startswith("FAIL ") and "plan A10" in line)
    assert listed == [f"q{n:03d}" for n in range(40, 45)]  # the 5 single-document ones
    assert "only 3 of 8 cross_period questions use 2 distinct documents" in out


async def test_four_two_document_cross_period_questions_pass(session_factory, corpus, tmp_path):
    assert await _run(session_factory, corpus, tmp_path, _valid_set(two_document_cross_period=4)) == 0


def test_cross_period_mix_counts_distinct_documents_not_items(tmp_path):
    lines = _valid_set(two_document_cross_period=0)
    questions, _ = validate.parse_golden(_write(tmp_path, lines))
    for q in questions[XP:XP + 4]:
        q.evidence.append(validate.Evidence(document=AAPL_K, answer_quote=QUOTE, answer_pages=None))
    assert len(validate.check_cross_period_mix(questions)) == 8


# ── --smoke (test 13b; plan X4 smoke half) ────────────────────────────────

SMOKE_CATEGORIES = ("figure_text", "figure_table", "narrative", "cross_period", "unanswerable")


def _smoke_lines():
    lines = [_q(f"q{n:03d}", category) for n, category in enumerate(SMOKE_CATEGORIES, start=1)]
    lines[3]["evidence"] = [_ev(AAPL_K)]  # single-item cross_period, under rule 27a
    return lines


@pytest.fixture
def smoke_files(corpus, tmp_path, monkeypatch):
    """A smoke manifest holding only the AAPL 10-K, and a v1.jsonl holding the smoke lines."""
    manifest = json.loads(corpus["manifest_path"].read_text(encoding="utf-8"))
    manifest["documents"] = {AAPL_K: corpus["documents"][AAPL_K]}
    manifest["chunk_counts"] = {AAPL_K: manifest["chunk_counts"][AAPL_K]}
    smoke_manifest = tmp_path / "manifest.smoke.json"
    smoke_manifest.write_text(json.dumps(manifest), encoding="utf-8")
    v1 = _write(tmp_path, _smoke_lines() + [_q("q099", "narrative")], name="v1.jsonl")
    monkeypatch.setattr(validate, "V1_PATH", v1)
    return {"manifest": smoke_manifest, "v1": v1}


async def _run_smoke(session_factory, smoke_files, tmp_path, lines):
    golden = _write(tmp_path, lines, name="smoke.jsonl")
    args = validate.parse_args(["--smoke", "--golden", str(golden), "--manifest", str(smoke_files["manifest"])])
    return await validate.run(args, session_factory=session_factory)


def test_smoke_default_paths():
    smoke = validate.parse_args(["--smoke"])
    assert smoke.golden.as_posix() == "evals/golden/smoke.jsonl"
    assert smoke.manifest.as_posix() == "evals/golden/manifest.smoke.json"
    full = validate.parse_args([])
    assert full.golden.as_posix() == "evals/golden/v1.jsonl" and full.manifest.as_posix() == "evals/golden/manifest.json"


async def test_smoke_valid_five_lines_pass(session_factory, smoke_files, tmp_path, capsys):
    # One single-document cross_period question: the A10 mix rule is not applied under --smoke.
    assert await _run_smoke(session_factory, smoke_files, tmp_path, _smoke_lines()) == 0
    assert "5 questions valid" in capsys.readouterr().out


@pytest.mark.parametrize("mutate, fragment", [
    (lambda lines: lines[:4], "has 4 questions, expected 5"),
    (lambda lines: lines + [_q("q006", "cross_company")], "has 6 questions, expected 5"),
    (lambda lines: [lines[0], _q("q002", "figure_text"), *lines[2:]], "has 2 figure_text questions, expected 1"),
    (lambda lines: [lines[0], _q("q002", "figure_text"), *lines[2:]], "has 0 figure_table questions, expected 1"),
])
async def test_smoke_counts(session_factory, smoke_files, tmp_path, capsys, mutate, fragment):
    lines = mutate(_smoke_lines())
    smoke_files["v1"].write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert await _run_smoke(session_factory, smoke_files, tmp_path, lines) == 1
    assert fragment in capsys.readouterr().out


async def test_smoke_evidence_outside_aapl_10k_fails(session_factory, smoke_files, tmp_path, capsys):
    lines = _smoke_lines()
    lines[2]["evidence"] = [_ev(AAPL_Q, QUOTE_Q)]
    smoke_files["v1"].write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert await _run_smoke(session_factory, smoke_files, tmp_path, lines) == 1
    assert f"FAIL q003 evidence[0]: smoke evidence must come from the AAPL 10-K, not {AAPL_Q}" in capsys.readouterr().out


async def test_smoke_cross_period_with_two_items_fails(session_factory, smoke_files, tmp_path, capsys):
    lines = _smoke_lines()
    lines[3]["evidence"] = [_ev(AAPL_K), _ev(AAPL_K, SHARED)]
    smoke_files["v1"].write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert await _run_smoke(session_factory, smoke_files, tmp_path, lines) == 1
    assert "smoke cross_period question needs exactly 1 evidence item" in capsys.readouterr().out


async def test_smoke_line_one_byte_off_v1_fails(session_factory, smoke_files, tmp_path, capsys):
    v1_lines = _smoke_lines()
    v1_lines[1]["reference_answer"] = "Reference answer!"
    smoke_files["v1"].write_text("".join(json.dumps(line) + "\n" for line in v1_lines), encoding="utf-8")
    assert await _run_smoke(session_factory, smoke_files, tmp_path, _smoke_lines()) == 1
    out = capsys.readouterr().out
    assert "FAIL q002: line differs from the v1.jsonl line with the same id" in out
    assert "FAIL q001" not in out


async def test_smoke_id_missing_from_v1_fails(session_factory, smoke_files, tmp_path, capsys):
    smoke_files["v1"].write_text("".join(json.dumps(line) + "\n" for line in _smoke_lines()[:4]), encoding="utf-8")
    assert await _run_smoke(session_factory, smoke_files, tmp_path, _smoke_lines()) == 1
    assert "FAIL q005: id not found in v1.jsonl" in capsys.readouterr().out


def test_byte_identity_ignores_line_endings_only(tmp_path):
    lines = [json.dumps(line) for line in _smoke_lines()]
    smoke = tmp_path / "smoke.jsonl"
    smoke.write_bytes(("\n".join(lines) + "\n").encode())
    v1 = tmp_path / "v1.jsonl"
    v1.write_bytes(("\r\n".join(lines) + "\r\n").encode())
    assert validate.check_byte_identity(smoke, v1) == []
    v1.write_bytes(("\r\n".join(lines).replace('"q003", ', '"q003",  ') + "\r\n").encode())
    assert [p.id for p in validate.check_byte_identity(smoke, v1)] == ["q003"]
