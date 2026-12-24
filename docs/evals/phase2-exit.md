# Phase 2 exit: ingestion v2 code gate and deferred measurements

Phase 2 (`docs/specs/ingestion-v2.md`, plan `docs/specs/ingestion-v2-plan.md`) ships the v2
chunker behind `CHUNKER`, whose default `v1` keeps Phase 1 ingestion. Each chunk records its
`chunker_version`, and `python -m app.maintenance.reingest` rebuilds a document's chunks in
place. Under D12, Phase 2 made no live OpenAI, EDGAR, Voyage or GitHub Models call and seeded
nothing. Every quality, cost and latency number is a deferred measurement (below). Phase 1's
exit record is `docs/evals/phase1-exit.md`; the final session below covers both phases.
Phase 3 (agent v2) has its own exit record: `docs/evals/phase3-exit.md`.

## Code exit gate (G-END)

Run on `7e730f2` (branch `rag/p2-ingestion`, clean tree), 2026-12-20, from `backend/`, with
dummy keys and `TEST_DATABASE_NAME=fincopilot_test_p2`. The suite's conftest blocks every
non-loopback connection; CLI runs add the same netblock via `PYTHONPATH`. The DB for CLI runs
is the eval copy `fincopilot_p2_eval` (Alembic 0013), and the run checks that `DATABASE_URL`
ends in `/fincopilot_p2_eval` before it starts.

On this machine the full suite runs as three consecutive foreground pytest processes (never in
parallel), each `python -m pytest -q -rfE -p no:cacheprovider` over one part; the combined log
is compared case-sensitively with `known_failures.txt`.

| Gate | Command | Result |
|---|---|---|
| 1a | `… tests/evals` | 672 passed (4 min 16 s) |
| 1b | `… tests/agent tests/tools` | 179 passed, 7 failed (2 min 10 s) |
| 1c | `… tests --ignore=tests/evals --ignore=tests/agent --ignore=tests/tools` | 641 passed, 7 failed (5 min 8 s) |
| 1 | the three combined | 1492 passed, 14 failed = `known_failures.txt` exactly; no collection errors, no network blocks |
| 2a | `python -m pytest tests/evals/test_e2e_mocked.py -q` | 16 passed |
| 2b | CLI SMOKE, v1 corpus (below) | run exit 0, `offline = true`; `check_results` prints only the offline rejection |
| 2c | v2 smoke: `test_offline_smoke_over_a_v1_and_a_v2_seeded_corpus` (in 2a) | passed; it replaces a CLI v2 smoke, which would need a seed |
| 3 | v1 parity (`TestV1Parity`, html, pdf, nested) + every F8 failure path (`TestFailurePaths`) + `test_failed_rerun_keeps_the_old_chunks` | 29 passed |
| Migrations | `alembic heads`; `alembic current` on `fincopilot_p2_eval`; `tests/test_migrations.py -rs` | `0013 (head)` twice; 3 passed, none skipped; no leftover `migtest` database |

`known_failures.txt` has 14 entries, unchanged in Phase 2 (7 in `tests/tools/test_document_finder.py`
and `test_sec_filing.py`, 5 in `test_agent_stream.py`, 2 in `test_memories_api.py`). Gate 1 fails
exactly those. Between GATE S7 (1468 passed) and G-END, the 24 new tests are `test_reingest.py`.

**CLI SMOKE** (`python -m evals.run_retrieval --smoke --offline --no-trace`, then
`python -m evals.check_results --retrieval-only --smoke --retrieval <file>`):

| CHUNKER | run exit | check exit | result file | snapshot |
|---|---|---|---|---|
| v1 | 0 | 1 (offline only) | `retrieval-smoke-20261219T213143Z-7e730f2.json` | schema 6, `chunker_versions_in_scope {"1": 103}`, 103 chunks, mean 799.9 / p95 800 / max 800 tokens, table share 0.0 |

The check prints exactly `FAIL retrieval: config.offline is true: an offline run is never a
smoke or baseline run (spec req 91d)`.

**Scope checks** against `$BASE = da80202` (the plan's merge base, from the local `origin/main`
ref; `git fetch` was skipped because it contacts GitHub; `7f96d8e` gives the same results):
- `git diff $BASE -- backend/app/agent` touches only `backend/app/agent/synthesizer.py` (Q4).
- `frontend`, both Dockerfiles and `backend/pyproject.toml`: empty diff, no commit in `git log`.
- `evals/golden/v1.jsonl`, `smoke.jsonl` and `corpus.json`: empty diff, no commit (Q7).
- `git grep -n "OpenAI(\|requests\.\|httpx\." -- backend/app/ingestion`: no match.
- `backend/app/tasks/reingest.py` does not exist (Q8: the CLI is not a Celery task).

**Offline chunker check (CH-0 dry run, S5-4):** `check_chunker` on the 10 cached filings found
1669 tables, 0 invariant failures, 0 zero-match quotes and 0 labelling-rule hits.

## Known limits (accepted, not fixed)

- **JPM 10-Q is almost wholly unsectioned.** Its body has no Item 1/2 headings, so its chunks
  carry no section title.
- **JPM 10-K Item 15 and XOM 10-K Item 16 absorb the financial statements.** In those filings
  the financial section follows the last Item, so the last section runs to the end of the
  document (about 245k tokens for JPM, 82k for XOM).

## To verify before the final session

- [ ] **A20 item titles.** Check the official SEC item titles in the v2 lookup (form type + item
  number → title, used as `section_title` and in the chunk header) against the SEC's Form 10-K
  and Form 10-Q item lists. They were written without a live check (D12). Fix any title that
  differs before CH-1, because the header is part of the embedding input and a later fix
  means reseeding.

## Final measurement session — combined order (Phase 1 + Phase 2)

One session at the end runs both phases' deferred measurements. Session rules (Phase 1's): one
SHA with a clean tree; one process per run; flags by environment variables only; no `--offline`;
`check_results` on every file; a written budget approved before any live call; Arnav's "go"
before each item. Prices and limits are unverified and are re-read at B. Items marked
*(optional)* can be dropped without affecting any decision.

1. [ ] **B — budget gate.** Read the free tiers, prices and the embedding endpoint's per-input
   and per-request token limits; set `EMBEDDING_INPUT_MAX_TOKENS` and
   `EMBEDDING_BATCH_MAX_TOKENS` below them (Q13). Decide whether the reranker is hosted (3 runs
   per arm) or local/passthrough (1 run per arm). Write one total for every item below,
   Phase 1 and Phase 2; nothing live runs until Arnav approves it. The embedding requests
   (EMB, replay, CH-1) can exceed GitHub Models' daily limit (about 150), so plan a second day
   or the OpenAI fallback (A26).
2. [ ] **HC — fiscal facts (Arnav, before the session).** Hand-confirm `fiscal_year` and
   `fiscal_period` for the 10 `corpus.json` filings into `evals/golden/fiscal_confirmed.json`
   (20–30 min, $0). CH-0 compares them with the extracted facts.
3. [ ] **PRE.** Full suite and offline gates on the final SHA: the 14 known failures only.
4. [ ] **EMB-1 — embedding parity.** `evals.embed_parity --n 5` against the pre-reseed golden
   DB; all cosines ≥ 0.999, otherwise the OpenAI fallback for every embedding below.
5. [ ] **EMB-2 — v1 corpus re-embed.** `seed_corpus seed --reset`, then `golden.validate`.
6. [ ] **EMB-3 — query cache.** Fill `evals/results/embed-cache.json` with M1 run 1
   (`--embed-cache`). Query embeddings do not depend on the chunker, so the same cache serves
   every run on both corpora.
7. [ ] **Phase 1 ladder on the v1 corpus**, as in `phase1-exit.md`: M1 baseline
   (`linear`/`and`/`passthrough` ×3), M2 RRF, M3 FTS OR keep/revert, M4 reranker bake-off
   (watch q001), M5 floor calibration, M6 quality gate. M7 latency and M9 EXPLAIN read the
   M1/M3/M6 files; M8 live forced timeout follows M6.
8. [ ] **CH-0.** `check_chunker` on the final SHA: exit 0 before any seed; output
   `docs/evals/chunker-v2-quotes.md`.
9. [ ] **CH-1 — seed v2.** `seed_corpus seed --chunker v2` with token-aware batches (limits from
   B), then `golden.validate --manifest manifest.v2.json`: exit 0.
10. [ ] **CH-2 / CH-3 — compare.** Both arms at the M6 retrieval config (the ladder's winning
    flags), `RERANK_FLOOR` unset, back to back after CH-1, same number of runs: CH-2 on the v1
    manifest, CH-3 on the v2 manifest. `evals/compare_chunkers.py` applies the Q16 rule
    (below) and writes `docs/evals/chunker-compare.md`. CH-6: `uses_hnsw` must be equal in the
    two arms (`compare_chunkers` refuses the pair otherwise); record corpus stats and
    `ann_truncated_count` from both snapshots.
11. [ ] *(optional)* CH-4 both arms at `linear`/`and`/`passthrough`; CH-5 per-arm floor;
    CH-7 `RERANK_WITH_HEADER` on/off on v2; CH-8 `FISCAL_FILTER` `lenient`/`strict` replay.
12. [ ] **Choose the production chunker and flags (M11).** The adopted chunker is v2 only if
    the Q16 rule passes, otherwise v1. M10 (one UI chat) runs on the adopted corpus.
13. [ ] **Answers, judged externally, on the adopted chunker's corpus.** ANS-1:
    `run_answers --judge external` on `gpt-6-luna` with the M1 config (the new answers
    baseline, A30.3). ANS-2: the same with the final config, so the difference is the gain
    from retrieval alone. Each run goes through `judge_external export`, the external judge
    (`rubrics/v1.json`) and `judge_external ingest --label <label>`. Then Phase 0's items:
    judging (step J), judge parity, replay, A25 re-score if deferred.
    13a. [ ] **CH-9 — chunk label (required; Phase 3 Q8).** `SYNTH_CHUNK_LABEL=header` vs
    `filename`: `run_answers --judge external` on `gpt-6-luna`, one run per label on the v2
    corpus (CH-1), at the M6 retrieval config, each through `judge_external export`, the
    external judge and `ingest`. About $0.15–0.30 a run (estimate). The adopted label is the
    one the Phase 3 arms use (`filename` if the adopted corpus is v1, whose chunks have no
    header).
14. [ ] *(optional)* ANS-3 answers on each arm.

Phase 3 items follow in `phase3-exit.md`.

**Change to the Phase 2 plan:** its checklist ran CH-2/CH-3 at "M11's flags". They now run at
the M6 retrieval config, and M11 follows the comparison so it can choose `CHUNKER` with the
other flags.

## Adoption rule (Q16)

`evals/compare_chunkers.py` adopts v2 only if all three hold, comparing the v2 arm with the v1
arm on `v1.jsonl` (the authoritative set):
- the mean nDCG@10 rises by 0.02 or more;
- per question, v2 wins at least as often as it loses;
- no category mean among figure_text, figure_table and narrative drops by more than 0.05.

cross_company, cross_period and unanswerable are reported per question as information only
(A6); the p95 latency is printed, not gated. The tool refuses (exit 2) runs with errors, partial
files, different question sets, flags that differ between runs, an arm that mixes corpora or
chunker versions, and a pair whose `uses_hnsw` differs. If the rule fails, `CHUNKER` stays
`v1` and the v2 results are published as they are.

## Production runbook (A7; after the final session, only if Q16 passes)

1. Set `CHUNKER=v2` on the production host. New documents are chunked by v2; existing chunks
   are untouched.
2. Optionally re-ingest existing documents with the CLI, on the machine that holds the
   database, outside the Celery worker, one conversation at a time:
   - `python -m app.maintenance.reingest --conversation <uuid> --to v2` (dry run: lists each
     document, its version, its source and an estimated token count; writes nothing);
   - on Arnav's "go", the same with `--apply`.
   Against the production database (`fincopilot`) the CLI also needs
   `--i-know-this-is-production`. Uploads from before retention have no stored bytes and stay
   v1 (`skipped_no_source`); SEC filings are fetched again from sec.gov.
3. **Rollback:** set `CHUNKER=v1`, and re-ingest with `--to v1` the conversations that were moved
   to v2. No code or schema change is needed.

## Backlog

- **Import cycle between `app.services.sec_edgar` and `app.tools`.** Running
  `python -m app.maintenance.reingest` imported `sec_edgar` first and failed on the cycle. S8-2
  works around it with a lazy import of `edgar_user_agent` inside `_fetch_sec`, and
  `test_the_module_runs_as_a_cli_in_a_fresh_interpreter` guards the workaround. Breaking the
  cycle itself is outside Phase 2's scope.
