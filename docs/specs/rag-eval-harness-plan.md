# Implementation plan: RAG eval harness (Phase 0)

- **Spec:** `docs/specs/rag-eval-harness.md` (final).
- **Audit:** `docs/audits/rag-p0-eval.md`.
- **Context:** Phase 0 builds a reproducible retrieval and answer baseline without changing production behaviour. This plan orders that work into commits, waves and human checkpoints. Where a decision changes the spec's wording, "Spec amendments" below says so, and this plan wins.

## Conventions
- **Location.** All work happens in one worktree, `C:\Users\KIIT0001\Desktop\fincopilot-rag`, on branch `rag/p0-eval`. Python runs from `backend/` with the worktree venv active (`venv\Scripts\activate`). Git runs from the worktree root, and paths here are relative to it.
- **Commits.** `git add <paths>`, then `git commit -m "<msg>" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" -- <same paths>`. Terminals share one index, and the pathspec keeps another terminal's staged files out.
- **Tests per step.** A step's verification runs only that step's own test files. The full suite (`python -m pytest -q`) runs only at pre-wave steps and wave gates, while no terminal is editing.
- **What "pass" means.** Exit 0 and `N passed`, with 0 failed and 0 errors.
- **Waves.** Inside a wave, each terminal runs its steps top to bottom. A wave starts only after the previous gate passes.
- **Sizes.** `[~N]` is the estimated number of changed lines. If a step goes over 300, split it at the test-number boundary shown.
- **File marks.** C = create, E = edit, D = delete.
- **DB-backed tests.** All of them, `tests/evals/` included, use the root `tests/conftest.py` setup against `fincopilot_test` (A2).

---

## Pre-wave (sequential, each its own commit)

### Setup (manual, by you)
- Save this plan into the worktree.
- `git add docs/specs/rag-eval-harness.md docs/audits/rag-p0-eval.md docs/specs/rag-eval-harness-plan.md`
- Commit `docs: add RAG Phase 0 spec, audit and plan`.

### 0a-1: remove dead backend/requirements.txt (A1)
- **Files:**
  - D `backend/requirements.txt`
  - E `CLAUDE.md` line 12, E `AGENTS.md` line 12. The deps line becomes: "Use `backend/pyproject.toml` for Python deps (the Dockerfiles install with `pip install .`; `backend/requirements.txt` was removed)."
- **Depends on:** Setup
- **Req:** 73 (amended; see Spec amendments)
- **Verify:**
  - `git grep -n "requirements" -- backend/Dockerfile Dockerfile docker-compose.yml` prints nothing, so no build reads the file.
  - `git grep -n "requirements.txt" -- CLAUDE.md AGENTS.md` shows only the new wording.
  - `git status --short` shows exactly ` D backend/requirements.txt`, ` M CLAUDE.md` and ` M AGENTS.md`.
- **Commit:** `chore: remove dead backend/requirements.txt; deps live in pyproject.toml`
- `git add backend/requirements.txt CLAUDE.md AGENTS.md` (stages the deletion) [~5]

### 0a-2: dependency pins in pyproject.toml
- **Files:** E `backend/pyproject.toml`: `langsmith==0.16.8`, and dev `anyio[asyncio]==4.16.0`
- **Depends on:** 0a-1
- **Req:** 73, 73a
- **Verify** (from `backend/` in the worktree):
  1. `py -3.11 -m venv venv`, then `venv\Scripts\activate`.
  2. `python -m pip install -e ".[dev]"` exits 0.
  3. `python -m pip check` prints `No broken requirements found.`
  4. `python -c "import langsmith, anyio; print(langsmith.__version__, anyio.__version__)"` prints `0.16.8 4.16.0`.
  5. `uvicorn app.main:app --port 8000` logs `Application startup complete.` Stop the main checkout's API first.
  6. Send one chat end to end. Use the main checkout's frontend (`npm run dev`), which talks to :8000 (O3), in a conversation with a `ready` document. Tokens stream and the final answer renders.
  7. That run's trace appears in LangSmith project `fincopilot-dev`, and the message carries a trace URL. This exercises `chat.py:363-364`, the only production langsmith call.
  8. `python -m pytest -q`: the only errors are the 95 `tests/agent` ScopeMismatch errors. If anything else fails, re-run it with the old venv (`..\..\FIncopilot-2.0\backend\venv\Scripts\python -m pytest <test>`) to classify it as pre-existing, and list it at STOP-1.
- **Commit:** `build(deps): pin langsmith==0.16.8 and bump dev anyio to 4.16.0`
- `git add backend/pyproject.toml` [~2]

### 0b: agent conftest fix
- **Files:** E `backend/tests/agent/conftest.py`. The override becomes a plain sync fixture: `@pytest.fixture(scope="session", autouse=True)` on `def setup_test_db():`, with body `yield`.
- **Depends on:** 0a-2
- **Req:** none (unblocks test 34)
- **Verify:**
  - `python -m pytest tests/agent -q` gives 0 errors and all tests pass. Any newly exposed real failures are listed at STOP-1, not fixed here.
  - `python -m pytest -q` gives 0 errors and 0 failures.
- **Commit:** `test: make tests/agent setup_test_db override a sync fixture (fixes ScopeMismatch)`
- `git add backend/tests/agent/conftest.py` [~3]

### T1-1: eval package skeleton and bootstrap
- **Files:** C `backend/evals/__init__.py`, C `backend/evals/common.py` (`bootstrap`, `load_manifest`, `results_path`, exit-code constants), C `backend/evals/results/.gitignore`, C `backend/tests/evals/__init__.py`, C `backend/tests/evals/test_common.py`. There is no `tests/evals/conftest.py` (A2).
- **Depends on:** 0b
- **Req:** 1, 2 (constants), 3, 4, 5, 50 (file naming); edge "manifest missing → exit 2"
- **Tests:** 6
- **Verify:**
  - `python -m pytest tests/evals/test_common.py -q` passes.
  - `git check-ignore backend/evals/results/x.json` prints the path.
  - `git check-ignore backend/evals/results/.gitignore` prints nothing.
  - `python -m pytest -q` gives a full pass.
- **Commit:** `feat(evals): add eval package and bootstrap()`
- `git add backend/evals/__init__.py backend/evals/common.py backend/evals/results/.gitignore backend/tests/evals/__init__.py backend/tests/evals/test_common.py` [~170]

### ⛔ STOP-1: review the 0a-1 to T1-1 output, including any failures 0b exposed. Confirm O1 to O4.

---

## Waves overview

| Wave | Gate to start | T1 | T2 | T3 | T4 |
|---|---|---|---|---|---|
| W1 | STOP-1 cleared | T1-2 → T1-3 → T1-4 → T1-5 | T2-1 → T2-2 → T2-3 → T2-4 → T2-5 → T2-6 | T3-1 → T3-2 → T3-3 | T4-1 → T4-2 |
| **Gate G-W1** | every W1 step committed; `python -m pytest -q` passes | | | | |
| W2 | G-W1 | T1-6 → T1-7 → T1-8 → T1-9 → T1-10 | T2-7 → T2-8 → T2-9 | T3-4 → T3-5 → T3-6 → T3-7 → T3-8 | — |
| **Gate G-W2** | every W2 step committed; full suite passes; the req 6 and req 8 greps print nothing | | | | |
| W3 smoke | G-W2 | — | S1, then S2 (manual) | — | — |
| W4 golden | STOP-2 | — | G1 → STOP-3 → G2 | G3 | — |
| W5 baseline | G2, G3 committed | B0 → STOP-4 → B1 → B2 | — | — | — |

How the waves meet the spec's merge order:
- **T4 before T1.** `return_trace` lands in T4-1 (W1). T1 first consumes it in T1-7 (W2).
- **T1 `metrics.py` before T2's validator.** `metrics.py` lands in T1-2/T1-3 (W1). The validator starts at T2-7 (W2).
- **T1 `common.py` before T3.**
  - `bootstrap` (T1-1) is pre-wave, so in W1 both T2's CLIs (T2-2 onward) and T3-3's `run_answers.py` can import it.
  - `verify_manifest` and `config_snapshot` land in T1-4/T1-5 (W1). They are consumed by T3-5 and T1-6 (W2).
- **`is_relevant` before T3's judges.** It lands in T1-2 (W1) and is used by T3-4 (W2).

No file is edited by two terminals in any wave.

---

## Wave 1

### T1-2: normalise, is_relevant, first_ranks
- **Files:** C `backend/evals/metrics.py`, C `backend/tests/evals/test_metrics.py`
- **Depends on:** T1-1
- **Req:** 33, 34, 35
- **Tests:** 1, 2
- **Verify:**
  - `python -m pytest tests/evals/test_metrics.py -q` passes.
  - `python -c "from evals.metrics import normalise as n; print(n('$ 391,035')==n('$391,035'))"` prints `True`.
- **Commit:** `feat(evals): add quote normalisation and relevance predicate`
- `git add backend/evals/metrics.py backend/tests/evals/test_metrics.py` [~150]

### T1-3: rank metrics and aggregate
- **Files:** E `backend/evals/metrics.py`, E `backend/tests/evals/test_metrics.py`
- **Depends on:** T1-2
- **Req:** 36, 36a, 37, 38, 39, 40, 41
- **Tests:** 3, 4, 5, and X1 (`doc_matched_hit`; req 40 has no spec test)
- **Verify:** `python -m pytest tests/evals/test_metrics.py -q` passes.
- **Commit:** `feat(evals): add Hit/MRR/nDCG/coverage metrics and aggregation`
- `git add backend/evals/metrics.py backend/tests/evals/test_metrics.py` [~250]

### T1-4: verify_manifest
- **Files:** E `backend/evals/common.py`, E `backend/tests/evals/test_common.py`
- **Depends on:** T1-3 (terminal order only; logically needs just T1-1)
- **Req:** edge "DB does not match manifest → exit 2 before any OpenAI call"
- **Tests:** 8
- **Verify:** `python -m pytest tests/evals/test_common.py -q` passes.
- **Commit:** `feat(evals): add manifest-vs-DB verification`
- `git add backend/evals/common.py backend/tests/evals/test_common.py` [~120]

### T1-5: config_snapshot
- **Files:** E `backend/evals/common.py`, E `backend/tests/evals/test_common.py`
  - Signature: `config_snapshot(db, *, runner, cli_args, golden_path, manifest_path)` (A4).
  - The EXPLAIN statement mirrors `retrieval.py:110-126`.
- **Depends on:** T1-4
- **Req:** 7, 74, 75, 76, 77, 78, 79
- **Tests:** 7
- **Verify:** `python -m pytest tests/evals/test_common.py -q` passes.
- **Commit:** `feat(evals): add run config snapshot`
- `git add backend/evals/common.py backend/tests/evals/test_common.py` [~200]

### T2-1: EDGAR client and resolve logic
- **Files:**
  - C `backend/evals/golden/__init__.py`
  - C `backend/evals/golden/.gitignore` (`manifest.json`, `manifest.smoke.json`, `cache/`)
  - C `backend/evals/seed_corpus.py`: sequential fetches at least 0.2 s apart, `edgar_user_agent()`, 403/429 retried at 2/4/8 s then exit 1 naming the URL and status, `resolve_corpus()`
  - C `backend/tests/evals/test_seed_corpus.py`
- **Depends on:** T1-1
- **Req:** 9 (entry shape), 10 (selection), 12 (spacing, UA); edge "EDGAR 403/429"
- **Tests:** X2 (resolve picks the first 10-K/10-Q in array order; retry schedule with sleep patched; exhausted retries → exit 1)
- **Verify:**
  - `python -m pytest tests/evals/test_seed_corpus.py -q` passes.
  - `git check-ignore backend/evals/golden/manifest.json backend/evals/golden/cache/a.htm` prints both paths.
- **Commit:** `feat(evals): add EDGAR client and corpus resolver`
- `git add backend/evals/golden/__init__.py backend/evals/golden/.gitignore backend/evals/seed_corpus.py backend/tests/evals/test_seed_corpus.py` [~220]

### T2-2: resolve CLI and pinned corpus.json
- **Files:** E `backend/evals/seed_corpus.py` (argparse `resolve [--write]`, `bootstrap()` first), C `backend/evals/golden/corpus.json` (generated)
- **Depends on:** T2-1. Needs `SEC_EDGAR_CONTACT_EMAIL` and network.
- **Req:** 1, 3 (entry point), 9, 10 (`--write`)
- **Verify:**
  - `python -m evals.seed_corpus resolve` exits 0, prints 10 entries and writes no file.
  - Eyeball the choices: the latest 10-K and 10-Q per ticker.
  - Run `--write`. Then `python -c "import json;d=json.load(open('evals/golden/corpus.json'));print(len(d),sorted({(e['ticker'],e['form']) for e in d}))"` prints `10` and all 10 (ticker, form) pairs.
  - From the worktree root, `python -m evals.seed_corpus resolve` exits 2.
- **Commit:** `feat(evals): add resolve CLI and pin 10-filing EDGAR corpus`
- `git add backend/evals/seed_corpus.py backend/evals/golden/corpus.json` [~190]

### T2-3: seed preconditions, download and verify
- **Files:** E `backend/evals/seed_corpus.py`, E `backend/tests/evals/test_seed_corpus.py`
- **Depends on:** T2-2
- **Req:** 11, 12 (email → exit 2), 13, 20, 21
- **Tests:** 14, 15
- **Verify:**
  - `python -m pytest tests/evals/test_seed_corpus.py -q` passes.
  - `$env:APP_ENV="production"; python -m evals.seed_corpus seed; $LASTEXITCODE` prints `2`.
- **Commit:** `feat(evals): add seed preconditions and SHA-verified download`
- `git add backend/evals/seed_corpus.py backend/tests/evals/test_seed_corpus.py` [~250]

### T2-4: in-process ingestion and manifest
- **Files:** E `backend/evals/seed_corpus.py`, E `backend/tests/evals/test_seed_corpus.py`
- **Depends on:** T2-3
- **Req:** 14, 15, 16, 17, 18, 19, 84 (seed events)
- **Tests:** 16, 17, 18
- **Verify:** `python -m pytest tests/evals/test_seed_corpus.py -q` passes. Live seeds happen at S1 and G1.
- **Commit:** `feat(evals): ingest corpus in-process and write manifest`
- `git add backend/evals/seed_corpus.py backend/tests/evals/test_seed_corpus.py` [~250]

### T2-5: idempotent re-run and --reset
- **Files:** E `backend/evals/seed_corpus.py`, E `backend/tests/evals/test_seed_corpus.py`
- **Depends on:** T2-4
- **Req:** 22; edges "already seeded" and "partial or stale seed"
- **Tests:** 19
- **Verify:** `python -m pytest tests/evals/test_seed_corpus.py -q` passes.
- **Commit:** `feat(evals): make seed idempotent and add --reset`
- `git add backend/evals/seed_corpus.py backend/tests/evals/test_seed_corpus.py` [~120]

### T2-6: seed --smoke
- **Files:** E `backend/evals/seed_corpus.py`, E `backend/tests/evals/test_seed_corpus.py`
- **Depends on:** T2-5
- **Req:** 79a
- **Tests:** 19a
- **Verify:** `python -m pytest tests/evals/test_seed_corpus.py -q` passes.
- **Commit:** `feat(evals): add smoke seeding`
- `git add backend/evals/seed_corpus.py backend/tests/evals/test_seed_corpus.py` [~120]

### T3-1: figure match
- **Files:** C `backend/evals/evaluators.py` (`extract_numbers`, `figure_match`, `figure_recall`), C `backend/tests/evals/test_evaluators.py`
- **Depends on:** STOP-1
- **Req:** 65
- **Tests:** 20
- **Verify:** `python -m pytest tests/evals/test_evaluators.py -q` passes.
- **Commit:** `feat(evals): add deterministic figure-match evaluator`
- `git add backend/evals/evaluators.py backend/tests/evals/test_evaluators.py` [~250]

### T3-2: citations, judge context, router predicate
- **Files:** E `backend/evals/evaluators.py` (`parse_citations`, `citations_out_of_range`, `build_judge_context`, `router_override_predicate`), E `backend/tests/evals/test_evaluators.py`, C `backend/tests/evals/test_run_answers.py` (test 24, crafted strings only; A5)
- **Depends on:** T3-1
- **Req:** 63 (citation fields), 64, 66 (judge context)
- **Tests:** 21, 22, 24 (part)
- **Verify:** `python -m pytest tests/evals/test_evaluators.py tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): add citation parsing, judge context and router predicate`
- `git add backend/evals/evaluators.py backend/tests/evals/test_evaluators.py backend/tests/evals/test_run_answers.py` [~200]

### T3-3: headless state and tool stubs
- **Files:**
  - C `backend/evals/run_answers.py`: `build_initial_state`, the `available_documents` query, and `stub_tools()`, which replaces dict items in place and restores them in `finally`, plus the `--live-tools` set
  - E `backend/tests/evals/test_run_answers.py`
- **Depends on:** T3-2, T1-1
- **Req:** 60, 62, 62a
- **Tests:** 25, 26, 26a
- **Verify:** `python -m pytest tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): add headless agent state and tool stubs`
- `git add backend/evals/run_answers.py backend/tests/evals/test_run_answers.py` [~250]

### T4-1: return_trace and RetrievalTrace
- **Files:**
  - E `backend/app/services/retrieval.py`: `StageCandidate`, `MergedCandidate`, `RetrievalTrace`, `@overload`s, keyword-only `return_trace`, stage capture and timings
  - C `backend/tests/test_retrieval_tracing.py` (copied `make_*` helpers)
  - **A12:** `trace.merged` is the actual pre-rerank pool. When FTS returns no rows or raises, `merged` equals the vector candidates in order, `hybrid_search_applied=False`, and `fts_error` is set when FTS raised. Field values per O1.
- **Depends on:** STOP-1
- **Req:** 51, 52, 53, 54 (amended)
- **Tests:**
  - 29.
  - 30, with the FTS no-match and FTS-raises cases asserting `[c.chunk_id for c in merged] == [c.chunk_id for c in vector]`.
  - Split 30 into its own commit if the step exceeds 300 lines.
- **Verify:**
  - `python -m pytest tests/test_retrieval_tracing.py tests/test_retrieval_service.py tests/tools/test_document_retrieval.py -q` passes.
  - `git diff --stat` touches only the two files above.
- **Commit:** `feat(retrieval): add opt-in return_trace with RetrievalTrace`
- `git add backend/app/services/retrieval.py backend/tests/test_retrieval_tracing.py` [~280]

### T4-2: metadata-only LangSmith spans
- **Files:** E `backend/app/services/retrieval.py` (parent `retrieval` plus 5 children; swallow wrapper logging `retrieval_span_failed` once), E `backend/tests/test_retrieval_tracing.py`
- **Depends on:** T4-1, 0a-2
- **Req:** 55, 56, 57, 58, 59
- **Tests:** 31, 32, 33
- **Verify:** the same three test files as T4-1 pass.
- **Commit:** `feat(retrieval): add metadata-only LangSmith stage spans`
- `git add backend/app/services/retrieval.py backend/tests/test_retrieval_tracing.py` [~250]

### Gate G-W1
- Every W1 step is committed.
- `python -m pytest -q` gives a full pass.

---

## Wave 2

### T1-6: run_retrieval headline path
- **Files:** C `backend/evals/run_retrieval.py`, C `backend/tests/evals/test_run_retrieval.py`. The runner covers:
  - CLI `--golden`, `--manifest`, `--out`, `--no-trace`, `--ls-project`;
  - `verify_manifest`, then `config_snapshot(runner="retrieval", …)`;
  - the `relevant_ids` precompute;
  - the `top_k=5` loop, with 3 retries at 2 s;
  - `skipped_unanswerable`;
  - the JSON k5, `headline_k5` and `by_category` sections.
- **Depends on:** G-W1 (T1-3, T1-4, T1-5)
- **Req:** 2, 42, 43, 46, 48 (k5 parts), 50, 84
- **Tests:** 9 (k5 asserts), 11
- **Verify:** `python -m pytest tests/evals/test_run_retrieval.py -q` passes.
- **Commit:** `feat(evals): add retrieval eval runner (headline k=5)`
- `git add backend/evals/run_retrieval.py backend/tests/evals/test_run_retrieval.py` [~300]

### T1-7: diagnostic k=50 pass
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/tests/evals/test_run_retrieval.py`
- **Depends on:** T1-6, T4-1. Merged-stage coverage reads the A12 pool.
- **Req:** 44, 45, 48 (k50 and `diagnostic_k50`)
- **Tests:** 9 (complete: a spy asserts exactly one `top_k=5` call and one `top_k=50, return_trace=True` call per answerable question)
- **Verify:** `python -m pytest tests/evals/test_run_retrieval.py -q` passes.
- **Commit:** `feat(evals): add k=50 diagnostic retrieval pass with stage coverage`
- `git add backend/evals/run_retrieval.py backend/tests/evals/test_run_retrieval.py` [~150]

### T1-8: Markdown report and --smoke
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/tests/evals/test_run_retrieval.py`
- **Depends on:** T1-7
- **Req:** 49, 79d (retrieval)
- **Tests:** 10a
- **Verify:** `python -m pytest tests/evals/test_run_retrieval.py -q` passes.
- **Commit:** `feat(evals): add retrieval Markdown report and smoke mode`
- `git add backend/evals/run_retrieval.py backend/tests/evals/test_run_retrieval.py` [~180]

### T1-9: --replay
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/tests/evals/test_run_retrieval.py`
- **Depends on:** T1-8. It is written against the req 72 schema, not T3 code.
- **Req:** 47; edges "no `retrieval_queries` → exit 2" and `dropped_doc_ids`
- **Tests:** 10
- **Verify:** `python -m pytest tests/evals/test_run_retrieval.py -q` passes.
- **Commit:** `feat(evals): add replay of agent-captured retrieval queries`
- `git add backend/evals/run_retrieval.py backend/tests/evals/test_run_retrieval.py` [~200]

### T1-10: results checker (A6)
- **Files:** C `backend/evals/check_results.py`, C `backend/tests/evals/test_check_results.py`
  - Usage: `python -m evals.check_results --retrieval PATH --answers PATH [--smoke] [--no-langsmith]`. It calls `bootstrap()` first.
  - It checks:
    - `kind` per file;
    - `summary.complete` is true in both;
    - every key required by req 48 and req 72 is present;
    - every non-null rate or score is in [0, 1];
    - `langsmith.url` is non-null unless `--no-langsmith`;
    - `partial` is absent or false;
    - `config.smoke` equals `--smoke`.
  - Exit 0 on pass, 1 on any failed check (each one printed), 2 if a file is missing or unreadable.
- **Depends on:** T1-9 (req 48 shape final). It reads the req 72 schema only.
- **Req:** 79e (plus the A9 rule that a partial run is never a baseline run)
- **Tests:** X3 (a valid pair → 0; each of: missing key, `complete=false`, rate 1.2, null URL without `--no-langsmith`, `partial=true`, smoke mismatch → 1; missing file → 2)
- **Verify:** `python -m pytest tests/evals/test_check_results.py -q` passes.
- **Commit:** `feat(evals): add result-file checker for smoke and baseline runs`
- `git add backend/evals/check_results.py backend/tests/evals/test_check_results.py` [~180]

### T2-7: validator schema and count rules
- **Files:** C `backend/evals/golden/validate.py` (`GoldenQuestion`, CLI `--golden`, `--manifest`), C `backend/tests/evals/test_golden_validate.py`
- **Depends on:** G-W1 (T1-2)
- **Req:** 23, 24, 25, 26, 27, 28, 29, 32, 84 (`validator_failed`)
- **Tests:** 12
- **Verify:** `python -m pytest tests/evals/test_golden_validate.py -q` passes.
- **Commit:** `feat(evals): add golden-set schema validator`
- `git add backend/evals/golden/validate.py backend/tests/evals/test_golden_validate.py` [~280]

### T2-8: corpus match, labelling rule, cross_period mix and diagnostics
- **Files:** E `backend/evals/golden/validate.py`, E `backend/tests/evals/test_golden_validate.py`
  - **A10:** in full (non-smoke) validation, at least 4 of the 8 `cross_period` questions must have evidence from 2 distinct `document`s. Otherwise each such question id is listed and the validator exits 1.
- **Depends on:** T2-7
- **Req:** 27a, 30, 31, A10
- **Tests:** 13, 13a, X4 (3 of 8 two-document cross_period questions → exit 1; 4 of 8 → passes; the rule is not applied under `--smoke`)
- **Verify:** `python -m pytest tests/evals/test_golden_validate.py -q` passes.
- **Commit:** `feat(evals): validate evidence quotes against seeded corpus`
- `git add backend/evals/golden/validate.py backend/tests/evals/test_golden_validate.py` [~230]

### T2-9: validator --smoke
- **Files:** E `backend/evals/golden/validate.py`, E `backend/tests/evals/test_golden_validate.py`
- **Depends on:** T2-8
- **Req:** 79c
- **Tests:** 13b
- **Verify:** `python -m pytest tests/evals/test_golden_validate.py -q` passes.
- **Commit:** `feat(evals): add smoke-set validation`
- `git add backend/evals/golden/validate.py backend/tests/evals/test_golden_validate.py` [~120]

### T3-4: LLM judges and retrieval outcome
- **Files:** E `backend/evals/evaluators.py`, E `backend/tests/evals/test_evaluators.py`. They add:
  - `faithfulness` and `abstention`;
  - the prompt constants and their SHA;
  - one retry on bad JSON, then `null` plus `judge_error`;
  - `retrieval_outcome`.
- **Depends on:** G-W1 (T1-2 `is_relevant`, T3-2)
- **Req:** 63a (classifier), 66, 67, 68
- **Tests:** 23, 23a
- **Verify:** `python -m pytest tests/evals/test_evaluators.py -q` passes.
- **Commit:** `feat(evals): add faithfulness/abstention judges and retrieval outcome`
- `git add backend/evals/evaluators.py backend/tests/evals/test_evaluators.py` [~280]

### T3-5: target, per-example record and --no-langsmith loop
- **Files:** E `backend/evals/run_answers.py`, E `backend/tests/evals/test_run_answers.py`. They add:
  - `ainvoke` with `RunnableConfig(run_id)`;
  - the per-example fields;
  - the semaphore loop;
  - graph-error handling;
  - `config_snapshot(runner="answers", cli_args=…)`, where `cli_args` includes the derived `stubbed_tools` (O4);
  - CLI `--model`, `--judge-model`, `--concurrency`, `--no-trace`, `--ls-project` and `--limit`, with `--limit` setting a top-level `partial: true`.
- **Depends on:** T3-4, T3-3, T1-4, T1-5
- **Req:** 61, 63, 71; edge "final_state error or graph raises"
- **Tests:** 27 (record fields)
- **Verify:** `python -m pytest tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): run headless agent per question and record path`
- `git add backend/evals/run_answers.py backend/tests/evals/test_run_answers.py` [~280]

### T3-6: summary, rates and JSON/Markdown output
- **Files:** E `backend/evals/run_answers.py`, E `backend/tests/evals/test_run_answers.py`
- **Depends on:** T3-5, T1-3 (`aggregate`)
- **Req:** 2, 63a (rates), 72, 84
- **Tests:** 27 (JSON shape and rates)
- **Verify:** `python -m pytest tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): write answer-eval summary, JSON and Markdown`
- `git add backend/evals/run_answers.py backend/tests/evals/test_run_answers.py` [~250]

### T3-7: LangSmith dataset and experiment
- **Files:** E `backend/evals/run_answers.py`, E `backend/tests/evals/test_run_answers.py`
- **Depends on:** T3-6, 0a-2
- **Req:** 69, 70; edge "`LANGSMITH_API_KEY` empty → exit 2"
- **Tests:** 28, X5 (mocked-`Client` upsert idempotency; req 69 has no spec test)
- **Verify:** `python -m pytest tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): upsert LangSmith dataset and run aevaluate experiment`
- `git add backend/evals/run_answers.py backend/tests/evals/test_run_answers.py` [~220]

### T3-8: run_answers --smoke
- **Files:** E `backend/evals/run_answers.py`, E `backend/tests/evals/test_run_answers.py`
- **Depends on:** T3-7
- **Req:** 79d (answers)
- **Tests:** 26b
- **Verify:** `python -m pytest tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): add answer-eval smoke mode`
- `git add backend/evals/run_answers.py backend/tests/evals/test_run_answers.py` [~80]

### Gate G-W2
- Every W2 step is committed.
- `python -m pytest -q` gives a full pass.
- `git grep -nE "from evals|import evals" -- backend/app` prints nothing (req 8).
- `git grep -nE "EvalRun|eval_runs" -- backend/evals` prints nothing (req 6).

---

## Wave 3: smoke

### S1: smoke questions (T2)
- **Files:** C `backend/evals/golden/smoke.jsonl`, C `backend/evals/golden/v1.jsonl` (the same 5 lines; partial until G2)
- **Depends on:** G-W2, plus a live `python -m evals.seed_corpus seed --smoke`, which exits 0 with 1 document `ready` and caches the AAPL 10-K for authoring.
- **Req:** 79b
- **Verify:**
  - `python -m evals.golden.validate --smoke` exits 0.
  - Full `validate` is expected to fail on counts until G2.
- **Commit:** `feat(evals): add 5-question smoke set`
- `git add backend/evals/golden/smoke.jsonl backend/evals/golden/v1.jsonl` [~5]

### S2: smoke run (manual, no commit)
1. `python -m evals.run_retrieval --smoke` exits 0.
2. `python -m evals.run_answers --smoke` exits 0 and prints the experiment URL.
3. `python -m evals.check_results --smoke --retrieval <retrieval-smoke-*.json> --answers <answers-smoke-*.json>` exits 0 (79e).
4. Seed, validate and both runners take ≤ 15 min in total, from the seed `elapsed_s` and the runners' `duration_s` (79f).
5. LangSmith project `fincopilot-evals` shows `retrieval` with its 5 children and no content.
6. Manual test 41: with the worktree API and tracing on, send one chat message that triggers retrieval. The response is normal, and the `retrieval.*` spans sit under `executor_node` with no content.

### ⛔ STOP-2: review the smoke output (file names, SHA, check_results output) and the 5 smoke questions, which are frozen from here (A3).

---

## Wave 4: golden set

### G1: full seed and drafts (T2, no commit)
- `python -m evals.seed_corpus seed` exits 0, with 10/10 `ready` and the chunk table printed (manual 36). Record the seed time for req 83.
- Write all 60 draft lines (the 5 smoke lines verbatim plus 55 new) to `backend/evals/golden/cache/v1.drafts.jsonl`. `cache/` is gitignored.
- `python -m evals.golden.validate --golden evals/golden/cache/v1.drafts.jsonl` exits 0, so the A10 mix is met. Review the per-quote own-document and corpus match counts.

### ⛔ STOP-3: the user reviews the question drafts.

### G2: golden set v1 (T2)
- **Files:** E `backend/evals/golden/v1.jsonl` (approved drafts)
- **Depends on:** STOP-3
- **Req:** 24 (data), 79b (byte identity), A10 (data)
- **Tests:** manual 37
- **Verify:**
  - `python -m evals.golden.validate` exits 0 on 60 questions.
  - `python -m evals.golden.validate --smoke` exits 0.
- **Commit:** `feat(evals): add 60-question golden set v1`
- `git add backend/evals/golden/v1.jsonl` [~55]

### G3: router parity over the golden set (T3)
- **Files:** E `backend/tests/evals/test_run_answers.py`
- **Depends on:** G2
- **Tests:** 24 (complete)
- **Verify:** `python -m pytest tests/evals/test_run_answers.py -k router -q` passes with 80 parametrised cases.
- **Commit:** `test(evals): run router parity over golden v1 questions`
- `git add backend/tests/evals/test_run_answers.py` [~15]

---

## Wave 5: baseline

### B0: smoke on the baseline SHA (no commit)
- `git status --porcelain` is empty, so `git_dirty` is false.
- Re-run `validate --smoke` and S2 steps 1–4 on HEAD, including `check_results --smoke` exiting 0. Req 80 requires a passing smoke run on the baseline SHA.

### ⛔ STOP-4: before the full baseline (estimated $6–12 OpenAI spend for the two answer runs).

### B1: baseline runs (no commit)
- Run `python -m evals.run_retrieval` twice and `python -m evals.run_answers` twice. Never use `--limit`.
- Each pair passes `python -m evals.check_results --retrieval … --answers …` with exit 0. That check rejects `partial: true` and smoke files.
- All four configs show the same `git_sha`.
- Record `duration_s` against req 81 and 82.

### B2: baseline report (T1)
- **Files:** C `docs/evals/baseline.md`
- **Depends on:** B1
- **Req:** 79f (smoke excluded from the numbers), 80, 81–83 (recorded)
- **Tests:** manual 38, 39, 40
- **Verify:**
  - Every item in req 80 is present, and the numbers are spot-checked against the four JSON files.
  - The smoke file names and SHA are listed.
  - A scratchpad scan of `backend/evals/results/` finds no setting value for `DATABASE_URL`, the API keys or `SEC_EDGAR_CONTACT_EMAIL` (req 7).
- **Commit:** `docs(evals): record RAG Phase 0 baseline`
- `git add docs/evals/baseline.md`

---

## Traceability

### Requirements → step
| Req | Step | Req | Step | Req | Step |
|---|---|---|---|---|---|
| 1 | T1-1 (+ each CLI) | 33, 34, 35 | T1-2 | 63 | T3-2, T3-5 |
| 2 | T1-1, T1-6, T2-3, T3-6 | 36, 36a, 37–41 | T1-3 | 63a | T3-4, T3-6 |
| 3, 4, 5 | T1-1 | 42, 43 | T1-6 | 64 | T3-2 |
| 6 | G-W2 grep ⚑ | 44, 45 | T1-7 | 65 | T3-1 |
| 7 | T1-5, B2 scan | 46 | T1-6 | 66 | T3-2, T3-4 |
| 8 | G-W2 grep ⚑ | 47 | T1-9 | 67, 68 | T3-4 |
| 9, 10 | T2-1, T2-2 | 48 | T1-6, T1-7 | 69, 70 | T3-7 |
| 11 | T2-3 | 49 | T1-8 | 71 | T3-5 |
| 12 | T2-1, T2-3 | 50 | T1-1, T1-6 | 72 | T3-6 |
| 13 | T2-3 | 51, 52, 53 | T4-1 | 73 | 0a-1, 0a-2 (amended) |
| 14–19 | T2-4 | 54 | T4-1 (amended, A12) | 73a | 0a-2 |
| 20, 21 | T2-3 | 55–59 | T4-2 | 74–79 | T1-5 |
| 22 | T2-5 | 60 | T3-3 | 79a | T2-6 |
| 23–26, 27, 28, 29, 32 | T2-7 | 61 | T3-5 | 79b | S1, G2 |
| 27a, 30, 31 | T2-8 | 62, 62a | T3-3 | 79c | T2-9 |
| A10 (new rule) | T2-8, G2 | | | 79d | T1-8, T3-8 |
| | | | | 79e | T1-10, S2, B0 |
| | | | | 79f | S2, B2 |
| | | | | 80 | B2 |
| | | | | 81–83 | G1, B1, B2 (measured only) ⚑ |
| | | | | 84 | T1-6, T2-4, T2-7, T3-6 ⚑ |

⚑ means the requirement has a step but no automated test:
- 6 and 8 are grep only.
- 81–83 are measured, not gated (accepted, A11).
- 84 has no log-assertion test.

Requirements with no step: **none**.

### Tests → step
| Test | Step | Test | Step | Test | Step |
|---|---|---|---|---|---|
| 1, 2 | T1-2 | 14, 15 | T2-3 | 26, 26a | T3-3 |
| 3, 4, 5 | T1-3 | 16, 17, 18 | T2-4 | 26b | T3-8 |
| 6 | T1-1 | 19 | T2-5 | 27 | T3-5, T3-6 |
| 7 | T1-5 | 19a | T2-6 | 28 | T3-7 |
| 8 | T1-4 | 20 | T3-1 | 29, 30 | T4-1 |
| 9 | T1-6, T1-7 | 21, 22 | T3-2 | 31, 32, 33 | T4-2 |
| 10 | T1-9 | 23, 23a | T3-4 | 34 | 0a-2, 0b, G-W1, G-W2 |
| 10a | T1-8 | 24 | T3-2 (crafted), G3 (golden) | 35 | every DB-backed step (root conftest, A2) |
| 11 | T1-6 | 25 | T3-3 | 36 | G1 |
| 12 | T2-7 | | | 37 | G2 |
| 13, 13a | T2-8 | | | 37a | S2, B0 |
| 13b | T2-9 | | | 38, 39, 40 | B1, B2 |
| | | | | 41 | S2 |

Tests not in the spec's testing plan:

| Test | Step | What it covers |
|---|---|---|
| X1 | T1-3 | `doc_matched_hit` |
| X2 | T2-1 | resolve and retries |
| X3 | T1-10 | check_results |
| X4 | T2-8 | A10 rule |
| X5 | T3-7 | dataset upsert idempotency |

---

## Spec amendments adopted by this plan (the plan wins over the spec text here)
- **A1:**
  - Req 73 and the Files/ownership tables: `backend/requirements.txt` is deleted, not pinned, so only `pyproject.toml` carries the pins.
  - The pins move from T3 to pre-wave step 0a-2.
- **A2:** `backend/tests/evals/conftest.py` is not created. All eval tests use the root DB setup.
- **A4:** `config_snapshot(db, *, runner, cli_args, golden_path, manifest_path)`.
- **A6:** new T1-owned files `backend/evals/check_results.py` and `backend/tests/evals/test_check_results.py`.
- **A9:** `--limit` writes a top-level `partial: true`. `check_results` rejects partial runs, so one can never be a baseline run.
- **A10:** new validator rule. At least 4 of 8 `cross_period` questions need evidence from 2 distinct documents. This closes the spec's deferred decision.
- **A12:** req 54's "FTS empty → `merged == []`" is replaced. `merged` is always the actual pre-rerank pool, and equals the vector candidates when FTS is empty or raises.
- **0b:** a plain sync session fixture, instead of the `loop_scope="session"` form the spec's Risks section suggests.
- **Accepted as written:** A3 (the smoke questions are frozen before the draft review, and smoke runs again at B0), A5 (test 24 split), A11 (reqs 81–83 measured only), A13 (0b edits a conftest, not test assertions).
- **A14 (decided during the pre-wave, 2026-12-05):**
  - **Python 3.11.** The worktree venv is built with `py -3.11 -m venv venv`, as 0a-2 step 1 says. The main checkout's venv is 3.12 and is used only to classify failures that already existed. Both venvs fail the same 131 test node IDs on the baseline SHA.
  - **anyio pin.** The dev pin is `anyio==4.16.0`, without the `[asyncio]` extra, which anyio 4 does not have. This replaces `anyio[asyncio]==4.16.0` in 0a-2's Files.
  - **0a-2 step 4.** anyio 4.16 has no `__version__`, so the check reads package metadata: `python -c "import langsmith, anyio; from importlib.metadata import version as v; print(langsmith.__version__, v('anyio'))"` prints `0.16.8 4.16.0`.
  - **Full-suite rule = "no new failures vs baseline".** The baseline SHA had 36 failed and 105 errors (95 of them the `tests/agent` ScopeMismatch errors). The other 46 come from tests that no longer match the app code; they are out of Phase 0 scope.
    - After the 0a-2 install, the failing and erroring test node IDs from `python -m pytest -q` on the new venv are sorted into `backend/tests/known_failures.txt`, which is committed with 0a-2.
    - In 0b, the 95 `tests/agent` ScopeMismatch entries are removed from `known_failures.txt`. Any of them that still fail once the ScopeMismatch is fixed are added back under the comment `# unmasked by 0b`, and the file is committed with 0b. They are not fixed there.
    - From then on, every "full pass" or "0 errors and 0 failures" check in this plan (0b, T1-1, G-W1, G-W2, B0) means no failures or errors outside `known_failures.txt`.
  - **Retrieval tests.** Any known failure in `tests/test_retrieval_service.py` or `tests/tools/test_document_retrieval.py` is listed at STOP-1. T4-1/T4-2 fix those inside their own step and remove them from `known_failures.txt`.
- **A15 (decided at the 0a-2 manual check, 2026-12-07):**
  - **kombu pin.** `pyproject.toml` pins `kombu==5.6.2`, the version in the main checkout's venv.
    - Why: celery 5.4.0 leaves kombu unbounded below 6.0, so the fresh install resolved kombu 5.7.0. kombu 5.7.0 needs redis-py 6.1 or later, and we pin `redis==5.1.1`.
    - Celery dispatch failed with "Redis transport requires redis-py versions 6.1.0 or later". That broke `ingest_document` and memory extraction. Chat streaming and the LangSmith trace were not affected.
    - redis is not bumped in 0a-2.
  - **Follow-up: LangSmith `read_run()`.** `backend/app/api/v1/chat.py:364` calls `read_run()` to build the trace URL. LangSmith has deprecated it and will remove it after Jan 31, 2027. Migrate before then. This is not Phase 0 work.
  - **Follow-up: LangSmith `list_runs()` (added by A22).** `Client.list_runs()` is deprecated in the same way and will be removed after Jan 31, 2027 (langsmith 0.16.8 `client.py:4261`). No harness or app code calls it today, but langsmith's own `evaluation/_runner.py:1210-1216` does when it loads an existing experiment. Any run read-back added later (for example the S2 step 5 span check, scripted) must use the replacement API. Re-check `aevaluate` when langsmith is next bumped.
  - **Follow-up: lock file (Phase 5).** There is no lock file, so unbounded dependencies resolve to new major versions on a fresh install. This happened with openai 3.x, pandas 3 and kombu 5.7. Add a lock file in Phase 5.
- **A16 (decided at STOP-1, 2026-12-08):**
  - **O1 accepted.** When FTS returns no rows or raises, each `MergedCandidate` has `bm25_norm = None`, so the field is `float | None`. `vector_score` is the cosine, and `hybrid_score` is the cosine actually used for ranking.
  - **O2.** The repo-root `requirements.txt` is left untouched.
  - **O3.** Done: 0a-2's end-to-end chat ran through the main checkout's frontend against the worktree API on :8000.
  - **O4 accepted.** `run_answers`'s `cli_args` for `config_snapshot` carries the parsed args plus the derived `stubbed_tools` and `not_registered`.
  - **Seed guard.** `seed` refuses a database named `fincopilot_test` (req 20), with no override.
  - **Follow-up: production EDGAR contact.** When `SEC_EDGAR_CONTACT_EMAIL` is unset, production falls back to `fincopilot@example.com` in the EDGAR `User-Agent` (`backend/app/services/sec_edgar.py:18`), which SEC may block. Set it on Railway. This is not Phase 0 work.
- **A17 (decided at T2-2, 2026-12-08): T2-2's wrong-folder check.** T2-2's last verification becomes: from the worktree root, `$env:PYTHONPATH="backend"; python -m evals.seed_corpus resolve` exits 2 through `bootstrap()`'s wrong-folder check (req 1). Without `PYTHONPATH`, Python cannot find the `evals` package from the root and exits 1 with `No module named 'evals'` before any eval code runs, so the plan's original "exits 2" cannot hold.
- **A18 (decided at T2-2, 2026-12-08): corpus choice and follow-ups.**
  - **Corpus accepted as resolved.** The 10 filings `resolve` picked are pinned in `corpus.json`. NVDA's and XOM's newest 10-Qs are a quarter behind (NVDA filed an `NT 10-Q` on 2026-12-04), and we do not wait for newer ones.
  - **Follow-up: circular import.** `app.services.sec_edgar` imports `app.tools`, whose `document_finder` imports `app.services.sec_edgar` again (`sec_edgar` → `app.tools` → `document_finder` → `sec_edgar`). Importing `sec_edgar` first fails. The harness imports `app.tools` first as a workaround. The cycle is an app bug and is not fixed in Phase 0.
  - **T2-3 scope addition.** EDGAR retries also cover connection and DNS errors, with the same 2/4/8 s back-off and a test. T2-3 also adds a test that an empty `tickers` list (as for XOM) is accepted by `resolve`.
- **A19 (decided after G-W2, 2026-12-09; step F1, before S1):**
  - **Errored answer examples.**
    - `run_answers` writes `error_count` and `error_rate` (`error_count / n`, `null` when `n = 0`) in `summary` and in each `by_category` section. `n_errors` stays as the req 72 name for the same count.
    - The Markdown puts `errors: X of N examples (error_rate …)` first, above run_id, and when any example errored, lists the errored examples (id, category, error) in an `## Errored examples` section above `## Summary`. The console summary prints the same errors line first.
    - `check_results` requires `summary.error_count` and `summary.error_rate`, treats `error_rate` as a rate, and fails any answers file with `error_count > 0` or with an example whose `error` is set, whatever `complete` says. So no smoke or baseline run can contain an errored example.
  - **Replay questions with no captured queries.**
    - A question whose `retrieval_queries` is empty (the agent never called `document_retrieval`) gets `hit` and `any_hit` of `null` and `no_queries: true`. It is left out of the question-level `hit`/`any_hit` denominators, so it is neither a hit nor a miss there.
    - The replay summary reports `n_scored` (questions in the denominators), `no_queries` (count) and `no_queries_ids`. Each `by_category` section carries `no_queries`; a category with only such questions has `n = 0` and null rates. The Markdown and console show the count next to the error count.
    - It is not an error: `complete` and the exit code are unchanged.
- **A20 (decided at S1, 2026-12-09): EDGAR filing-index shape change, production hotfix.**
  - **Found during S1.** The first live `seed --smoke` exited 1 with "no primary document for accession 0000320193-26-000026". EDGAR's `{accession}-index.json` now returns `filingInfo` plus `filingDocs.format-files.files[]` (with `data-files` and `xbrl-button-href`) instead of `directory.item[]`. The documents seen carry `updated: 2026-12-06`. `app/services/sec_edgar.py::find_primary_document` read only `directory.item[]` and raised for every filing, so production SEC filing fetches (`app/tools/sec_filing.py`, `document_finder`'s SEC route) were broken too, not only the seed. The folder-level `index.json` still lists `directory.item[]`, but every `type` there is `text.gif`, so its fallback would pick an exhibit.
  - **Hotfix, commit `764d7e3`** (`fix(sec): support new EDGAR filing index JSON shape (filingDocs.format-files)`), a step of its own before S1, approved outside S1's file list. Files: E `backend/app/services/sec_edgar.py`, C `backend/tests/test_sec_edgar.py`.
    - It matches the `format-files` entry whose `type` equals `filingInfo.type` (10-K/10-Q when that is absent; entries may be wrapped as `{"file": {...}}`) and returns its `doc`. It falls back to the old `directory.item[]` logic unchanged. With no match it raises the same `ToolUpstreamError`, whose message now names both shapes tried.
    - Tests: trimmed copies of the real AAPL 10-K and 10-Q index JSON (new shape), the old shape for 10-K and 10-Q, and the no-match error. No live calls. `tests/tools/test_sec_filing.py` and `test_document_finder.py` show only their known failures.
    - Live check: for the AAPL 10-K the fixed function returns `aapl-20260926.htm`, which equals `corpus.json`'s `primary_document`.
  - **Must reach main on its own.** Cherry-pick `764d7e3` to `main` independently of the RAG branch merge, because production is broken until it lands. `sec_edgar.py` on `main` equals its pre-fix state on this branch, so the pick applies cleanly.
- **A21 (decided at S1, 2026-12-09): hash filings without EDGAR's bot-protection tag (amends req 13).**
  - **Found during S1.** After A20, `seed --smoke` exited 1 on a SHA-256 mismatch for the AAPL 10-K (served `e0bf8841…`, pinned `9e6a63ee…`). EDGAR's CDN (Akamai bot protection) appends one tag, `<script type="text/javascript"  src="/ak9-…/…"></script>` (110 bytes), before `</body>`, and its path token rotates. Two downloads seconds apart were identical, but the bytes differed from the T2-2 pin of 2026-12-08. With the tag removed, the 10-K is exactly the 1,650,003 bytes the filing index lists. The AAPL 10-Q pin was broken the same way. Filings themselves cannot contain `<script>`, because EDGAR rejects active content.
  - **Rule (commit `e7aad28`, `seed_corpus.py` and its tests).**
    - The seed and `resolve` remove only that tag. The pattern is that exact `type`, a root-relative `src` of at least 4 URL-safe path segments, no other attribute, and an empty body; any other `<script>` is left alone. 0 matches leaves the bytes unchanged and 1 is removed. More than 1 exits 1 without guessing.
    - The stripped size must equal the size the filing index lists for the primary document, in either index shape. A mismatch, or no listed size, exits 1.
    - SHA-256 (req 13) is computed on the stripped bytes. The stripped bytes are what is cached and ingested.
    - `resolve` now also fetches each filing index (one extra request per filing) and applies the same checks, including req 11's primary-document name check.
  - **Re-pin (commit `827b3d4`).** `resolve --write` picked the same 10 filings: accessions, documents and dates are unchanged, and only the 10 `sha256` values changed. The new AAPL 10-K value `bc6e7190…` equals an independent manual strip of an earlier download.
  - **Reproducibility check.** Before the re-pin commit, a second `resolve` without `--write` (fresh downloads; `resolve` never reads the cache) reproduced all 10 entries exactly, every field and the full SHA-256. Limit: Akamai's token was the same in both runs, so the check shows the stripped hashes are deterministic but has not yet seen a token rotation. Rotation is covered by design, because the tag is removed whatever its token, and the size check catches any other drift.
  - **Production is unaffected.** `app/tasks/ingestion.py::_parse_html` already decomposes every `<script>` and `<style>` before extracting text (line 136). The injected tag also has no text content. So production chunks of a filing are the same with or without the tag, and eval and production content stay identical.
- **A22 (decided at STOP-2, 2026-12-09; step F2, before G1):**
  - **Smoke cleared.** The 5 smoke questions are approved and frozen (A3).
  - **Faithfulness on unanswerable questions (amends req 66; commit `14985f1`).**
    - Found at S2. The judge counted q005's abstention sentence ("The document chunks provided do not contain specific information about the number of iPhone units sold…") as an unsupported claim. q005 scored 0.0 and the smoke `faithfulness_mean` was 0.8, although q001–q004 all scored 1.0.
    - Rule. An abstention statement ("X is not reported / not in the documents / cannot be determined") is not a factual claim. The judge prompt counts it as neither supported nor unsupported and judges every other claim. This changes the faithfulness prompt SHA.
    - Unanswerable questions are scored only by the abstention judge. `faithfulness()` takes `answerable` and makes no judge call when it is false (`score`, `raw` and `judge_error` are `null`). `summarise` averages faithfulness over answerable, non-errored examples only, so the `unanswerable` category's `faithfulness_mean` is `null`. Answerable questions are still judged on all their claims.
    - Tests: the verbatim q005 smoke answer (no judge call when unanswerable; still judged when answerable), the prompt rule, `summarise` over the S2 scores (1.0 ×4 plus 0.0 for q005 gives 1.0), and the run-level check that the unanswerable example gets no faithfulness call.
    - Re-run. `run_answers --smoke` (`answers-smoke-20261209T144538Z-00692fa.json`) exits 0 with 0 errors. q001–q004 faithfulness is unchanged at 1.0, q005 is `null`, the mean is 1.0, and `check_results --smoke` passes against the S2 retrieval file. Three earlier attempts that session exited 1 on OpenAI connect timeouts (`APITimeoutError` in the router, embedding and synthesizer calls; curl showed the same intermittent connect failures). They were network failures, not harness errors, and A19's error gate kept them from passing.
  - **Whole-run seed time (req 83; commit `c0c0269`).** A completed seed logs `seed_completed` with `documents`, `total_chunks` and the whole-run `elapsed_s` (schema check, download, ingestion, manifest), and prints `seed elapsed_s: …` after the chunk table. An already-seeded no-op logs nothing.
  - **Manual test 41 waived.** S2 step 5 (the `retrieval` span with its 5 children and no content in `fincopilot-evals`) plus the earlier manual chat against the worktree API cover it, so S2 step 6 is not run separately.
  - **Findings recorded as inputs to later phases (not fixed in Phase 0):**
    - **Phase 1, FTS recall.** In the S2 diagnostic pass FTS returned 0 candidates for 3 of the 4 answerable smoke questions (q001, q002 and q004; q003 got 4), so the merged pool was the vector pool alone. Cause: `websearch_to_tsquery` ANDs every term of a natural-language question, so one term absent from a chunk empties the match. Phase 1 should evaluate OR semantics or term selection against this baseline.
    - **Phase 3, router.** The router classified all 5 smoke questions `complex` (no keyword override), so every simple lookup goes through the planner. Phase 3 should review the router prompt against the golden-set classifications.
    - **Phase 2, parser duplication (audit F5).** `_parse_html`'s `find_all` over nested `div`/`p`/`table` emits the same text several times, which inflates the matching-chunk counts and pushes multi-relevant recall down. Phase 2 owns the parser fix.
    - **LangSmith `list_runs()`** is added to the A15 follow-ups.
- **A23 (decided at B1, 2026-12-10): network tool failures make an example errored (amends reqs 63 and 63a; commit `a1c2095`).**
  - **Found at B1.** In `answers-20261209T194854Z-409b11b.json`, `document_retrieval` timed out (`APITimeoutError`, "Request timed out.") inside the agent for q009, q010, q012 and q013. The executor turns any tool exception into an error envelope, so the example was not marked errored. For q012 and q013 every retrieval step failed, and the two counted as `routed_away`, as if the agent had chosen not to retrieve. `check_results` passed the file because `error_count` was 0.
  - **Rule.** `build_record` checks the final `tool_results`. If any tool envelope has `status: error` with a network or timeout message ("timed out", "timeout", "Connection error.", connection refused/reset/aborted), the example is errored: `error` becomes `tool network error: <tool>@<step>: <message>; …`, unless the graph already set an error. This holds even when another retrieval step succeeded (q009, q010), because the agent did not get the evidence it asked for. An errored example has `retrieval_outcome: null` and is excluded from the outcome rates (req 41), so it never counts as `routed_away`. The run exits 1 (A19).
  - **Limits.** The executor keeps only `str(exc)`, so the check matches on message text. A timeout whose message is empty (a bare `asyncio.TimeoutError`) is not caught. A 429 or 5xx response from OpenAI is not treated as a network failure. Stub errors ("… unavailable in eval harness") never match, so a question that only reached a stubbed tool is still `routed_away`.
  - **Tests.** Message matching (5 network messages match; stub, validation and 400 errors do not). `build_record` for the q012/q013 shape (all steps timed out) and the q009/q010 shape (one of two). A stub-only error is still `routed_away`. A graph error keeps its message. `summarise` excludes the errored example from `routed_away_rate`. A run-level test with a mocked `openai.APITimeoutError` in `document_retrieval` (no OpenAI call) gives 3 errored examples, `routed_away_rate: null`, no judge calls and exit 1.
  - **Baseline effect.** The B2 answers baseline (`answers-20261209T194854Z`) predates this rule and is recorded as provisional (see `docs/evals/baseline.md`).
  - **Follow-up: detection is message-based.** The executor's error envelope keeps only `str(exc)`, so A23 matches on message text. Three cases are not caught: a timeout with an empty message (a bare `asyncio.TimeoutError`), an OpenAI 429 (rate limit or exhausted credit, as seen at B1) and a 5xx. Each still counts as `routed_away` when every retrieval step fails that way. Revisit when the executor keeps the exception type in the envelope (for example an `error_type` field), and classify on the type instead of the message.
- **A24 (decided at STOP-3, 2026-12-09; recorded 2026-12-10): implicit scales for `count` figures (amends req 65; commit `8c1a318`).**
  - **Found at G1.** q045 and q050 store barrels per day in base units as `count` (for example 1,653,000), and the XOM filings print them in thousands-of-barrels tables without a scale word next to the number. Under req 65 only `usd` and `shares` tried implicit scales, so an answer that copies the table value "1,653" failed figure match.
  - **Rule.** A number written without a scale word, not a percentage and not a year-like integer (`YEAR_RANGE`, no decimals) also tries implicit scales: `usd` and `shares` ×1e3, ×1e6 and ×1e9 (unchanged); `count` ×1e3 and ×1e6 (new; no ×1e9). `usd_per_share`, `ratio` and `pct` get none. The tolerance is unchanged: `max(0.005·|v|, 0.5·10^-d·s)`, where `s` is the candidate's scale.
  - **Tests.** "1,653" matches 1,653,000, written either as "thousand" or "(thousands of barrels daily)". "4.7" in a millions table matches 4,700,000. A plain "223,000" still matches 223,000. Non-matches: the prior-year "1,494" against 1,653,000; "1,653" against a `count` of 1,653 × 1e9 (a `usd` figure of that size does match); the year "2025" against 2,025,000. One earlier test asserted the old rule ("15,550 employees" must not match 15,550,000). It now expects a match and also checks that `usd_per_share` and `ratio` get no implicit scale.
  - **Follow-up (superseded by A25):** low-precision guard. Because the tolerance scales with the candidate's implicit scale, a number with few significant digits matches loosely. A bare "4" under ×1e6 accepts anything within 3.5–4.5 million, and a stray small integer in an answer can match a large `count` or `usd` figure by accident. Proposed guard: apply implicit scales only to numbers with ≥3 significant digits, and never to numbers written with `%` or `$`, since those signs fix the unit and scale. Not implemented. Decide before Phase 1 compares figure match against this baseline, because it changes figure-match scores.

- **A25 (decided at Phase 1 plan review, 2026-12-11; recorded 2026-12-12): precision guard for implicit scales (amends A24 and req 65; Phase 1 plan step E0).**
  - **Rule.** Implicit scales apply to an extracted number only when it has **≥3 significant digits** or a **`$` sign**. Significant digits are counted from the first non-zero digit, separators and the point ignored ("1,653" has 4, "4.7" has 2, "4,000" has 4). A number with a scale word keeps its explicit scale; a percentage is never scaled and matches only `pct`; year-like integers are unchanged. Any other number matches only at its stated scale, with the A24 tolerance. `$` makes a number eligible rather than blocking it (Phase 1 plan A19), so "$4.7" in a billions table matches.
  - **Scale-word detection widened (Phase 1 plan A20).** "4.7 (millions of oil-equivalent barrels daily)" has 2 significant digits and matched only through the ×1e6 implicit scale, because the `(` hid "millions" from the scale-word group. A parenthetical that directly follows the number and opens with a full scale word, singular or plural, optionally after "in" ("(millions of …)", "(in thousands)"), now counts as a scale word. Abbreviations in parentheses ("(m)") do not, and a percentage is never scaled by one. The A24 test is unchanged and still matches, now through the explicit scale.
  - **Tests (X9).** "4" no longer matches a `count` or `usd` of 4,000,000, and matches a `count` of 4; "4 million" matches 4,000,000; "$4.7" and "$4" match `usd` 4.7e9 and 4e9; "4%" matches `pct` 4.0 and not a `count` of 4,000. The A24 strings (q045/q050 thousands tables, "15,550 employees", "4.7 (millions of …)") still match. Plus significant-digit and parenthetical-extraction tests.
  - **Baseline effect.** Re-scored offline from the Phase 0 answers file (`answers-20261209T194854Z-409b11b.json`) with `golden/v1.jsonl` (SHA-256 `836d2c5e…`, equal to the run's `golden_sha256`). The pre-change recompute reproduced all 40 recorded `figure_match` scores and the 0.700 rate; after the change figure_match is 0.700 with no per-question flips. `figure_recall` was not re-scored.

## Remaining open points (resolved at STOP-1; see A16)
- **O1. `MergedCandidate` values for the FTS-empty pool (A12).** The plan sets `bm25_norm=None`, so that field becomes `float | None`. `vector_score` is the cosine, and `hybrid_score` is the cosine actually used for ranking. Is that the shape you want?
- **O2. The repo-root `requirements.txt`** (19 lines, pins `anyio[asyncio]==4.6.2`, no langsmith; the root `Dockerfile` installs with `pip install .`) is left untouched. It is out of scope unless you say otherwise.
- **O3. 0a-2's end-to-end chat needs a frontend.** The worktree has no `frontend/.env.local` or `node_modules`, so the plan runs the main checkout's frontend against the worktree API on :8000.
- **O4. A4's `cli_args` for `run_answers`** carries the parsed args plus the derived `stubbed_tools` and `not_registered`, because `stubbed_tools` is not itself a CLI flag.
