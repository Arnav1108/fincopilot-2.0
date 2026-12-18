# Implementation plan: Ingestion v2 (RAG v2 Phase 2)

- **Status:** approved 2026-12-18 with the review answers folded in (see "Ambiguities", all resolved). Implementation runs in a new session.

- **Spec:** `docs/specs/ingestion-v2.md` (draft, plus the "Decisions 2026-12-18" section this plan adds first; Appendix A). **Audit:** `docs/audits/rag-p2-ingestion.md`. **Format and standing rules:** `docs/specs/retrieval-v2-plan.md`. **Phase 1 exit:** `docs/evals/phase1-exit.md`. **Baseline:** `docs/evals/baseline.md`.
- **Context.** Phase 2 adds a structure-aware chunker (sections, whole tables, PDF pages, a context header), fiscal columns, a chunker version per chunk, replace-on-rerun ingestion, a re-ingestion CLI, and the harness support to compare v1 and v2 in one final session. Under D12 nothing calls OpenAI, EDGAR, Voyage or GitHub Models, nothing seeds, and the app is not run. Every behaviour change sits behind a setting whose default reproduces today, except two decided, unflagged fixes (Q6 F8 handling, Q14 replace-on-rerun). All quality evidence is deferred to the final session.
- **Scope of this plan.** Spec requirements 1–65. Requirements 66–71 (G-GROW) are **not** in this plan (Q7). `v1.jsonl`, `smoke.jsonl` and `corpus.json` stay byte-identical.
- **How the 16 decisions change the spec.** The spec is not rewritten. Appendix A is the text added to it; "Spec amendments" (below) lists, per requirement, what the plan does instead. Where a decision does not fully determine a behaviour, "Ambiguities" lists it with the plan's default. Nothing is guessed silently.

## Spec amendments (decision → requirement)

| Decision | Requirements touched | What the plan does |
|---|---|---|
| Q1 retain uploads | new; 57, 60; Out of scope "Retention" | New setting `RETAIN_UPLOADS` (default `true`) and `RETAIN_UPLOADS_MAX_BYTES`. New table `document_sources` in `0013`. Written in the same transaction as the chunks, only for documents with no `source_url`, only when the file is within the cap. Re-ingestion reads `document_sources` first, then a `sec.gov` `source_url`. Existing uploads stay v1 and are reported `skipped_no_source`; nothing asks a user to re-upload. |
| Q2 fiscal facts | 18, 30, Q2 | Unchanged: inline-XBRL `dei` facts, NULL when absent. Hand-confirmed values for the 10 `corpus.json` filings go in a **new** file `evals/golden/fiscal_confirmed.json` (A8), compared by `check_chunker`. |
| Q3 sizes | 7, 26, Risks | `TEXT_TARGET`, `CHUNK_MAX`, `TABLE_MAX` and the per-input limit become **settings** with the spec's values as defaults, passed to the pure chunker as a `ChunkerConfig`. Recorded in the manifest at seed time. New query-time `RERANK_DOC_MAX_TOKENS` (default 1500, 0 = off); truncation is logged and traced. |
| Q4 header | 29, 65, Out of scope "Agent" | Placement as specified. New `SYNTH_CHUNK_LABEL=filename\|header` (default `filename`). It is the only change under `backend/app/agent/` (`synthesizer.py`). No third seed. |
| Q5 PDF tables | Out of scope | Unchanged: text only. |
| Q6 F8 | 55, J | Replaces "logging only": every failure path ends with the document `failed`, an error message and a log line; only retryable errors (429, 5xx, timeouts, connection errors) are re-raised; 400/401/404 and other 4xx fail at once (A4). One test per path. |
| Q7 G-GROW | 66–71, G-GROW | Not in this plan. `v1.jsonl` is authoritative. |
| Q8 re-ingestion | 56–62, Files | **No Celery task.** `app/maintenance/reingest.py` is a standalone CLI that runs outside the worker. `app/tasks/reingest.py` is not created. Production re-ingestion happens only after the final session shows v2 winning. `CHUNKER` stays `v1` by default; the production flip is a post-session runbook step (A7). |
| Q9 q001 | Background, Q9 | Closed. Reference is rank 38 of 50 on the full corpus (`baseline.md:108`). |
| Q10 fiscal filter | 42, 43 | `lenient` is the semantics when the flag is on; the default stays `off`. The planner and tool-selector prompts are not changed (Phase 3). |
| Q11 pages | 27 | Unchanged: 0-based `page_numbers`, 1-based `page`. |
| Q12 version default | 30 | Unchanged: `documents.chunker_version` default 1. |
| Q13 endpoint limits | 6, 26, 38 | `EMBEDDING_BATCH_MAX_TOKENS` (0 → 60,000 in v2) and a new `EMBEDDING_INPUT_MAX_TOKENS` (default 8,000) are settings. They are confirmed at the final session's budget step. |
| Q14 replace-on-rerun | 4, 41, `test_ingest_twice_v1_unchanged` | The locked delete-and-insert write applies to **v1 as well**. v1 chunk content, count and embedding inputs stay byte-identical (parity fixture). The test becomes `test_ingest_twice_replaces_v1`. |
| Q15 labelling rule | 52, 53 | Labelling-rule hits on a v2 corpus are warnings, never an exit 1; `validate --manifest` exempts the rule for a manifest with `chunker_version=2`. |
| Q16 adoption rule | Deferred measurements, decision rule | Replaced: mean nDCG@10 Δ ≥ +0.02, per-question wins ≥ losses, no category mean nDCG@10 down by more than 0.05, the category clause applying only to categories with at least 12 questions (figure_text, figure_table, narrative); cross_period, cross_company and unanswerable are reported per question as information only. 3 runs per arm only where a hosted reranker adds variance, otherwise 1. A new offline tool `evals/compare_chunkers.py` computes it (S7-6). |

## Conventions
- **Location.** Worktree `C:\Users\KIIT0001\Desktop\fincopilot-p2`, branch `rag/p2-ingestion`, one sequential session, no terminal lanes. Python runs from `backend\` with `venv\Scripts\activate` (Python 3.11). Git runs from the worktree root; paths are relative to it.
- **Scratchpad.** `$S = "C:\Users\KIIT0001\AppData\Local\Temp\claude\s\897676451030\scratchpad"`. It holds gate logs and `$S\netblock\`. Nothing in it is committed. If a reboot clears it, recreate it from this section.
- **Test database.** `$env:TEST_DATABASE_NAME="fincopilot_test_p2"` in every pytest run. `tests/_db.py` accepts only `^fincopilot_test(_[a-z0-9]+)?$`, and `conftest.py` drops and recreates `public` in that database each session. Never run the suite against `fincopilot_test`, which other worktrees use.
- **One pytest process at a time.** The machine is memory-constrained. Never start a second pytest, a CLI run or the e2e file while another Python process of this plan is running; wait for it. No `pytest -n`, no background pytest. Phase 1's full suite took about 22 minutes; the GATE is run only where the plan says so, and step-own tests otherwise.
- **Network block.**
  - Pytest: `tests/conftest.py`'s guard (Phase 1 req 91e) is active in every run.
  - CLI runs: `$S\netblock\` holds `netblock.py` (an `install()` that allows only `127.0.0.0/8`, `::1`, `localhost` and AF_UNIX, and raises `RuntimeError("network access blocked (D12): <host>")` for anything else; it wraps `socket.connect`/`connect_ex`, `getaddrinfo`, asyncio `create_connection` and `sock_connect`, and the Windows Proactor `ConnectEx` path) and `sitecustomize.py` (imports it and calls `install()`). Recreate both from the description in `retrieval-v2-plan.md` "Network block" if absent.
  - Usage: `$env:PYTHONPATH="$S\netblock"`; remove it after each run.
- **Dummy keys for every pytest and CLI run:** `$env:OPENAI_API_KEY="sk-dummy-offline"; $env:VOYAGE_API_KEY="dummy-voyage"; $env:COHERE_API_KEY="dummy-cohere"; $env:LANGSMITH_API_KEY="lsv2-dummy-offline"; $env:LANGCHAIN_TRACING_V2="false"`. Env vars beat `.env` (which is never edited).
- **Step-own tests.** A step's verification runs its own test files. "Pass" means exit 0, `N passed`, 0 failed, 0 errors, no collection error.
- **GATE procedure** (from `backend\`; `<id>` names the gate; the only place the full suite runs besides PRE-0):
  ```
  $env:TEST_DATABASE_NAME="fincopilot_test_p2"
  python -m pytest -q -rfE -p no:cacheprovider | Tee-Object -FilePath $S\gate-<id>.txt
  $got   = Select-String -CaseSensitive -Path $S\gate-<id>.txt -Pattern '^(FAILED|ERROR) (\S+)' | % { $_.Matches[0].Groups[2].Value } | Sort-Object -Unique
  $known = Get-Content tests\known_failures.txt | ? { $_ -and $_ -notmatch '^\s*#' }
  Compare-Object @($known) @($got) | ? SideIndicator -eq '=>'
  ```
  Pass: the last command prints nothing and the log has no collection error. `-CaseSensitive` is required: `Select-String` ignores case by default, and the pattern must match only pytest's upper-case summary lines, not captured log text.
- **known_failures.txt rule (A14 of the harness plan).** The file has 14 entries today. A step never adds a line. A new failure is fixed in the step that caused it. A line is removed only in the step that makes its test pass, and the commit body says so.
- **Step-end check** (after every step from S1-2 on; not a STOP):
  1. The step's own tests, plus `python -m pytest tests/test_ingestion_task.py -q` (carries the v1 parity test).
  2. `python -m pytest tests/evals/test_e2e_mocked.py -q` (the offline smoke on the synthetic corpus).
  3. The GATE only at S2-2, S6-5, S7-6 and G-END (four full runs after PRE-0's baseline, each alone on the machine).
  4. After S1-3: CLI SMOKE.
- **CLI SMOKE** (after S1-3; always against the copy, never `fincopilot` or `fincopilot_p1_eval`):
  ```
  $env:PYTHONPATH="$S\netblock"
  $env:DATABASE_URL = ((Get-Content .env | Select-String '^DATABASE_URL=').Line.Split('=',2)[1]) -replace '/fincopilot$','/fincopilot_p2_eval'
  if (-not $env:DATABASE_URL.EndsWith('/fincopilot_p2_eval')) { throw 'wrong DB' }
  python -m evals.run_retrieval --smoke --offline --no-trace
  python -m evals.check_results --retrieval-only --smoke --retrieval <written retrieval-smoke-*.json>
  ```
  Pass: `run_retrieval` exits 0 and the file has `config.offline = true`; `check_results --retrieval-only` exits 1 and prints exactly one failure, the offline rejection. After each run: `Remove-Item Env:DATABASE_URL, Env:PYTHONPATH`.
- **Scope-check base.** Computed when the check runs, never ahead of time:
  ```
  git fetch origin main
  $BASE = git merge-base HEAD origin/main
  git diff $BASE -- <paths>
  git log --oneline $BASE..HEAD -- <paths>
  ```
  `$BASE` is `da80202` today. `git fetch` is a git call, not an API call.
- **Alembic safety.** `alembic/env.py` reads only `os.getenv("DATABASE_URL")` and otherwise falls back to the dev DB `fincopilot`. Every manual alembic command is preceded by the `DATABASE_URL` line and its `EndsWith` check. No alembic command ever runs against `fincopilot`, `fincopilot_p1_eval` or the Phase 0 database. The scratch round trip in `test_migrations.py` runs Alembic only on `^fincopilot_migtest_[0-9a-f]{8}$`.
- **Commits.** `git add <paths>`, then:
  ```
  git commit -m "<subject>" -m "<body: tests: N passed, K known failures (unchanged); result files>" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" -- <same paths>
  ```
  Scoped add and commit only. Never `git add -A` or `.`, never push, merge, rebase, stash, checkout or reset, never edit `.env`.
- **Sizes.** `[~N]` is estimated changed lines (insertions plus deletions), excluding generated fixtures, which are listed separately. If `git diff --stat` shows more than 300, the step splits at its named split point before it is committed.
- **File marks.** C = create, E = edit, D = delete.
- **Schema versions.** `run_retrieval.SCHEMA_VERSION` goes 5 → 6 in S7-4b only; exactly one commit changes required output keys. `run_answers.SCHEMA_VERSION` (2) changes only if its snapshot changes, and the plan does not change it.
- **Zero live calls.** No step makes an OpenAI, EDGAR, Voyage, GitHub Models or LangSmith call. The cached filings (`..\fincopilot-rag\backend\evals\golden\cache\`) are read as local files only.

---

## Setup (on approval)
1. Add the Appendix A text to `docs/specs/ingestion-v2.md` as a "Decisions 2026-12-18" section after "Open questions". **Commit:** `docs(spec): record Phase 2 decisions of 2026-12-18` — `docs/specs/ingestion-v2.md` [~45]. The spec's earlier text is not edited.
2. Save this plan as `docs/specs/ingestion-v2-plan.md`. **Commit:** `docs(plan): RAG Phase 2 ingestion v2 implementation plan` — `docs/specs/ingestion-v2-plan.md`.

## Pre-flight (no commit)
1. `git status --porcelain` is empty; `git branch --show-current` is `rag/p2-ingestion`; HEAD is `8d86ec7` or the setup commits.
2. `Test-Path "$env:LOCALAPPDATA\Temp\data-gym-cache\9b5ad71b2ce5302211f9c61530b329a4922fc6a4"` is `True` (tiktoken `cl100k_base`, needed offline by the ingestion tests; the guard blocks the download).
3. Create `$S\netblock\` and self-check it as in Phase 1 pre-flight step 3 (three blocked cases, two allowed loopback cases).
4. `docker ps` shows `fincopilot-20-postgres-1` up. `docker exec fincopilot-20-postgres-1 psql -U <db user> -lqt` lists no leftover `fincopilot_migtest_*` and confirms `fincopilot_p1_eval` exists at Alembic `0012` (confirmed at review; Docker must be running; if it is missing at run time, S1-3 and CLI SMOKE are not improvised and the e2e file is the only smoke). The role has `CREATEDB` (else `test_migrations.py` skips and the S1-1 manual round trip is recorded).
5. Locate the eval inputs without copying yet: `..\fincopilot-rag\backend\evals\golden\cache\` (filings) and `..\fincopilot-rag-p1\backend\evals\golden\manifest*.json` (both exist today). Copying happens at S1-3 (manifests) and S3-4 (cache; read-only, gitignored).
6. **PRE-0 baseline gate:** the GATE procedure on the untouched tree, id `base`. Expect 14 known failures. This is the number every later gate is held to. Nothing else runs during it.

---

## S0: v1 parity fixture (reqs 3, 103; tests only)

### S0-1: record the v1 fixture and its test
- **Files:** C `backend/tests/fixtures/ingestion_v1_parity.json` (generated), C `backend/tests/fixtures/_record_ingestion_v1.py` (the one-off recorder, kept so the fixture can be audited), E `backend/tests/test_ingestion_task.py` (adds `test_v1_output_unchanged`).
  - Synthetic HTML in the test (nested `div`/`p`, two tables, about 2,500 tokens) and a mocked 3-page PDF (`pypdf` reader patched).
  - The recorder runs the **unmodified** `_parse_html`, `_build_chunks`, `_parse_pdf` and records the ordered `content` and `page_numbers` of every chunk.
  - The test asserts equality, and also that v1 still duplicates nested text (F5 preserved), so the fixture proves what it pins.
  - The existing v1 chunker tests at `:33-57` are untouched.
- **Depends on:** Pre-flight. **Req:** 3, 4, F-P2-19.
- **Verify:** record first, then `python -m pytest tests/test_ingestion_task.py -q` passes; `git diff --stat` shows the recorder was run before any `app/` edit (`git diff --stat -- backend/app` is empty).
- **Commit:** `test(ingestion): pin v1 parser and chunker output (parity fixture)` [~120 + fixture]. Split point: PDF fixture into S0-1b.

---

## S1: migration, ORM, eval copy

### S1-1: migration 0013 and the scratch round trip
- **Files:** C `backend/alembic/versions/0013_chunker_v2_columns.py`, E `backend/tests/test_migrations.py`.
  - Upgrade, in order: the ten columns of req 30; `CREATE TABLE document_sources` (`document_id uuid PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE`, `content bytea NOT NULL`, `size_bytes integer NOT NULL`, `sha256 text NOT NULL`, `created_at timestamptz NOT NULL DEFAULT now()`); then `CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_document_chunks_conv_fiscal` in `autocommit_block` (the 0012 pattern). `down_revision = "0012"`. No CHECK constraints, no backfill (reqs 31–33).
  - Downgrade: refuses, with the counts in the message, if any `chunker_version = 2` row exists on either table or any `document_sources` row exists (A3); otherwise drops the table, the index, the document columns, then the chunk columns (req 34).
  - Test: the name guard and `DATABASE_URL` handling of the 0012 test are reused as they are (`_checked_name`, `_alembic`, drop in `finally`). Cases: (1) `upgrade 0012`, insert 2 documents and 4 chunks; (2) record `relfilenode` of `document_chunks` and `documents`, `upgrade head`, assert columns, types, nullability, defaults, `document_sources`, the index, existing rows read `chunker_version=1`/`chunk_type='text'`/NULLs, and `relfilenode` unchanged; (3) `downgrade 0012` leaves row counts equal and removes everything, `upgrade head` again; (4) refusal: a chunk set to `chunker_version=2` makes `downgrade 0012` fail with the message, the columns are still there; reset, then a `document_sources` row does the same; reset, then downgrade succeeds; (5) `alembic heads` prints one head, `0013`.
- **Depends on:** PRE-0. **Req:** 30–34, 31, A3 (new table).
- **Verify:**
  - `python -m pytest tests/test_migrations.py -q -rs` passes, or is skipped with the CREATEDB reason; if skipped, run the same five steps by hand on a scratch database with `docker exec` and put the commands and output in the commit body.
  - `$env:DATABASE_URL=<scratch>; alembic heads` prints `0013` alone.
  - `psql -lqt` shows no leftover `fincopilot_migtest_*`.
  - The test never touches a database whose name does not match the scratch pattern (the guard's own test from 0012 still passes).
- **Commit:** `feat(db): add 0013 chunker version, section, fiscal columns and document_sources` [~280]. Split point: cases 4–5 (refusal, heads) into S1-1b.

### S1-2: ORM, v1 writes the defaults, seed schema check
- **Files:** E `backend/app/models/document.py` (the columns on `Document` and `DocumentChunk`; new `DocumentSource` with the bytes column deferred; the new index in `__table_args__`), E `backend/app/tasks/ingestion.py` (v1 sets `chunker_version=1`, `chunk_type="text"` explicitly; nothing else), E `backend/evals/seed_corpus.py` (`schema_problems` also requires the `0013` columns, the index and the table; exits 2 with "run `alembic upgrade head`"), E `backend/tests/test_ingestion_task.py`, E `backend/tests/evals/test_seed_corpus.py`.
- **Depends on:** S1-1. **Req:** 35, 49 (D2: a seed-schema change travels with the schema step), 4.
- **Tests:** `test_ingest_v1_default_writes_defaults` (integration, `create_all`): chunks read `chunker_version=1`, `chunk_type='text'`, NULL elsewhere; content and count equal the parity fixture; `schema_problems` returns a problem for each missing 0013 element.
- **Verify:** step-end check items 1–2.
- **Commit:** `feat(ingestion): ORM for 0013; v1 writes version and type defaults; seed schema check` [~200]

### ⛔ STOP-MIG: before applying 0013 to any non-scratch database
Review `0013_chunker_v2_columns.py` and the round-trip test (it has already run on a scratch database only). Confirm that the only database `alembic upgrade head` will touch next is the new copy `fincopilot_p2_eval`, made from `fincopilot_p1_eval`; that `fincopilot`, `fincopilot_p1_eval` and the Phase 0 database are never migrated; and that the `DATABASE_URL`/`EndsWith('/fincopilot_p2_eval')` guard is in place. Wait for approval.

### S1-3: Phase 2 eval DB copy (manual, no commit)
1. `docker exec fincopilot-20-postgres-1 createdb -U <db user> fincopilot_p2_eval`.
2. `docker exec fincopilot-20-postgres-1 sh -c "pg_dump -U <db user> -Fc fincopilot_p1_eval | pg_restore -U <db user> -d fincopilot_p2_eval --no-owner"`. The source is read only.
3. Set the `DATABASE_URL` line and its `EndsWith` check (CLI SMOKE), `alembic current` shows `0012`, `alembic upgrade head`, `alembic current` shows `0013`.
4. Manual verification 1: `\d document_chunks` shows the six columns and `ix_document_chunks_conv_fiscal`; `\d documents` shows the four; `\d document_sources` exists; `SELECT count(*) FROM document_chunks WHERE chunker_version <> 1 OR chunk_type <> 'text'` is 0; the chunk count equals the source copy's.
5. Under the netblock: `python -m evals.seed_corpus seed` reports already seeded and the manifest verifies (a netblock `RuntimeError` means it tried to download: stop and report; never retry without the guard).
6. Copy the gitignored `manifest.json` and `manifest.smoke.json` from `..\fincopilot-rag-p1\backend\evals\golden\` into `backend\evals\golden\`; run CLI SMOKE once.
7. Record the commands and outputs in the S2-1 commit body.

---

## S2: settings and dispatcher

### S2-1: settings and `.env.example`
- **Files:** E `backend/app/config.py`, E `.env.example` (root; there is no `backend/.env.example`, same finding as Phase 1 A7), C `backend/tests/test_ingestion_settings.py`.
  - Ingestion-time: `CHUNKER: Literal["v1","v2"]="v1"`, `CHUNK_TEXT_TARGET_TOKENS=600`, `CHUNK_MAX_TOKENS=800`, `TABLE_MAX_TOKENS=3000`, `EMBEDDING_BATCH_MAX_TOKENS=0` (0 → 60,000 in v2), `EMBEDDING_INPUT_MAX_TOKENS=8000`, `RETAIN_UPLOADS=True`, `RETAIN_UPLOADS_MAX_BYTES=50_000_000` (A3).
  - Query-time: `RERANK_WITH_HEADER=False`, `FISCAL_FILTER: Literal["off","lenient","strict"]="off"`, `RERANK_DOC_MAX_TOKENS=1500` (0 = off), `SYNTH_CHUNK_LABEL: Literal["filename","header"]="filename"`.
  - Validation: `CHUNK_TEXT_TARGET_TOKENS ≤ CHUNK_MAX_TOKENS`, `CHUNK_MAX_TOKENS ≥ 100`, `TABLE_MAX_TOKENS ≥ CHUNK_MAX_TOKENS`, `EMBEDDING_INPUT_MAX_TOKENS ≥ TABLE_MAX_TOKENS` (a table chunk plus header must always embed), all `≥ 0` where 0 is allowed. An invalid value fails at settings load, like Phase 1's reranker config.
- **Depends on:** S1-3. **Req:** 4, 5, 6, 7 (amended Q3, Q13), `.env.example`.
- **Tests:** defaults equal the table of Spec amendments; every invalid combination is rejected; `RERANK_DOC_MAX_TOKENS=0` and `RETAIN_UPLOADS=false` are accepted.
- **Commit:** `feat(config): ingestion v2, fiscal filter, rerank header and retention settings (defaults reproduce today)` [~140]

### S2-2: constants, ChunkerConfig and the dispatcher
- **Files:** C `backend/app/ingestion/__init__.py`, C `backend/app/ingestion/v2/__init__.py`, C `backend/app/ingestion/v2/constants.py` (`HEADER_FORMAT_VERSION = 1`, default sizes, the 20-token merge floor, the 200-character header cap), C `backend/app/ingestion/v2/config.py` (`ChunkerConfig` dataclass and `from_settings()`), E `backend/app/tasks/ingestion.py` (optional fifth parameter `chunker_version: int | None = None`, validated as 1 or 2; `select_chunker(file_type, version)` returns 2 only for `html`/`pdf` with version 2, else 1). v2 is **not** wired yet: asking for it raises `NotImplementedError` until S6-3. E `backend/tests/test_ingestion_task.py`.
- **Depends on:** S2-1. **Req:** 8, 9, D-P2-6.
- **Tests:** table of `(file_type, requested)` → chosen version, DOCX/CSV/TXT always 1; invalid value rejected; default call signature unchanged for existing callers (four call sites, checked by `git grep -n "ingest_document" -- backend/app`).
- **Verify:** step-end check; then **the GATE** (id `S2`): the first full run after PRE-0, expect exactly the 14 known failures.
- **Commit:** `feat(ingestion): chunker version parameter, ChunkerConfig and dispatcher (v2 not wired)` [~130]

---

## S3: v2 HTML parser (pure; `backend/app/ingestion/v2/`)

### S3-1: fixtures and the block walk
- **Files:** C `backend/tests/fixtures/sec_like_10k.html`, `sec_like_10q.html` (synthetic, generated; they model nested divs, a table of contents as a table and as paragraphs, Part/Item headings, a `display:none` block, an `ix:header`, a cover page with `ix:nonNumeric` dei facts, split `$`/`%`/`)` cells, two layout tables, an oversize table), C `backend/app/ingestion/v2/html_blocks.py` (`parse_html(raw: bytes) -> ParsedDocument` with `Block`, `blocks`, `facts` and `warnings` fields; the walk only), C `backend/tests/test_ingestion_v2_html.py`.
  - Leaf-only traversal: a table is one block and is not descended into; a block-level element with a block child is not itself a block; hidden content (`display:none`, `ix:header`, `script`, `style`) is dropped; the file is decoded once, UTF-8 with replacement fallback (reqs 10–13). No settings, no database, no network are imported (checked by a test that imports the module with the guard on).
- **Depends on:** S2-2. **Req:** 10, 11, 12, 13.
- **Tests:** `no text emitted twice` (no block's normalised text occurs inside another's), hidden content dropped, one table is one block, decode of `’` and `\xa0` leaves `normalise` output unchanged against v1's decode.
- **Commit:** `feat(ingestion-v2): leaf-only HTML block walk` [~260 + fixtures]. Split point: fixtures alone first.

### S3-2: tables
- **Files:** E `backend/app/ingestion/v2/html_blocks.py` (table serialisation, header rows, caption, layout tables), E `backend/tests/test_ingestion_v2_html.py`.
  - Serialisation exactly as req 14: one line per row, cells joined by `" | "`, cell text from `get_text(" ", strip=True)`, empty cells dropped, `$ % ( ) —` fragments merged into the neighbouring numeric cell; nothing added or reordered.
  - Header rows from `<thead>`, `<th>` rows and the numeric-row heuristic (req 15); `table_title` from the nearest preceding short block, kept out of `content` (req 16); layout tables become text blocks (req 17).
- **Depends on:** S3-1. **Req:** 14, 15, 16, 17.
- **Tests:** the **table invariant** `normalise(v2 table) == normalise(v1 flatten)` on every table of both fixtures; row-major order; fragments merged; title not in `content`; layout cases.
- **Commit:** `feat(ingestion-v2): table serialisation keeps the v1 normalised text` [~250]

### S3-3: fiscal facts
- **Files:** C `backend/app/ingestion/v2/facts.py`, E `backend/app/ingestion/v2/html_blocks.py` (calls it), C `backend/tests/test_ingestion_v2_facts.py`.
  - Facts are read only from `ix:nonNumeric` elements with the dei names (document type, period end, fiscal year focus, fiscal period focus, trading symbol); anything else is NULL. A caller-supplied `ticker` or `doc_type` is never overwritten; a ticker mismatch is returned as a warning (logged in S6-3). Names and markup remain **unverified** until S3-4 runs on a cached filing.
- **Depends on:** S3-1. **Req:** 18, Q2.
- **Tests:** facts from the synthetic cover; absent facts give NULLs and no failure; mismatch warning; `FY`, `Q1`–`Q4` only.
- **Commit:** `feat(ingestion-v2): inline-XBRL fiscal facts from the cover page` [~200]

### S3-4: `check_chunker`, version 0 (offline; read-only)
- **Files:** C `backend/evals/check_chunker.py` (this step: `--cache`, per-filing table invariant and the facts it found, compared with `evals/golden/fiscal_confirmed.json` when present; exit 0/1/2 as req 52), C `backend/tests/evals/test_check_chunker.py`.
  - Moved earlier than the spec's S7 (A1): the spec's "earliest real evidence" for reqs 12, 14, 18 and 21 needs it at S3–S5. S4-3 and S5-4 extend it.
  - `fiscal_confirmed.json` is a separate file (A8). Absent file or absent entry reports "unconfirmed" and is not a failure.
- **Depends on:** S3-3. **Req:** 52 (first part), 14 (offline half), Q2.
- **Tests:** invariant failure exits 1; missing cache exits 2; per-table report; confirmed-versus-extracted mismatch is reported.
- **Manual verification 2 (no commit):** copy the gitignored cache (`robocopy ..\fincopilot-rag\backend\evals\golden\cache backend\evals\golden\cache /E`), run `python -m evals.check_chunker --chunker v2 --cache evals/golden/cache --golden evals/golden/v1.jsonl` under the netblock; paste the table-invariant result and the facts found for the 10 filings into the commit body. Anything unverified in reqs 12 and 18 (hidden blocks, dei names) is recorded here as confirmed or refuted; a refutation is reported to you before S4 proceeds.
- **Commit:** `feat(evals): check_chunker offline table-invariant and fiscal-facts report` [~230]

---

## S4: sections

### S4-1: heading rule and keys
- **Files:** C `backend/app/ingestion/v2/sections.py` (`detect_sections(blocks) -> list[Section]`, keys `part{N}_item{ID}` with part-qualified 10-Q reuse, the anchored short-block heading rule; not inside a table cell), C `backend/tests/test_ingestion_v2_sections.py`.
- **Depends on:** S3-1. **Req:** 19, 20.
- **Tests:** `"Item 1A."` with a non-breaking space; an inline "see Item 7" is not a heading; 10-Q `part1_item2` versus `part2_item2`; a missing Item (1B, 1C absent); blocks before the first heading have `section=NULL`.
- **Commit:** `feat(ingestion-v2): Part/Item heading detection` [~200]

### S4-2: table of contents, duplicates, fallback
- **Files:** E `backend/app/ingestion/v2/sections.py`, E `backend/tests/test_ingestion_v2_sections.py`.
  - A cluster of at least 5 Item/Part lines within 60 blocks (inside a table or as paragraphs) before the first substantive section is skipped; a repeated key picks the later one with at least 100 following tokens (WARNING `section_heading_duplicate`); fewer than 3 sections returns one unsectioned run (WARNING `section_detection_failed`).
- **Depends on:** S4-1. **Req:** 21, 22.
- **Tests:** every case of req 22 plus the duplicate and fallback paths.
- **Commit:** `feat(ingestion-v2): table-of-contents skip, duplicate headings, unsectioned fallback` [~230]

### S4-3: check_chunker reports sections
- **Files:** E `backend/evals/check_chunker.py`, E `backend/tests/evals/test_check_chunker.py`.
  - Per filing: section count against the proposed sanity range (10-K 8–25, 10-Q 4–12; **unverified**, reported not enforced), the keys found, duplicate warnings.
- **Manual verification 2b (no commit):** run it on the cache; paste the 10 section counts into the commit body. A filing with `section_detection_failed` is reported to you with its first 5 heading candidates (no text beyond them); the heading rule is not adjusted without a decision.
- **Depends on:** S4-2, S3-4. **Req:** 21, 52.
- **Commit:** `feat(evals): check_chunker section report` [~110]

---

## S5: chunker, header, PDF

### S5-1: text packing
- **Files:** C `backend/app/ingestion/v2/chunker.py` (`chunk_v2(parsed, doc_meta, *, count_tokens, config) -> list[ChunkDraft]`; this step: text only; `ChunkDraft` per req 23), C `backend/tests/test_ingestion_v2_chunker.py`.
  - Pack within a section up to `config.text_target`; headings attach to the following text; a block above `config.chunk_max` splits at sentence boundaries, no overlap; never crosses a section; chunks under 20 tokens merge into the previous chunk of the same section; no embed input above `config.embed_input_max` (split, never truncated).
- **Depends on:** S4-2, S2-2. **Req:** 23, 25, 26.
- **Tests:** never crosses sections; a paragraph is never cut except an oversize one at a sentence; tiny chunks merge; size counts the header (header length is a parameter until S5-2).
- **Commit:** `feat(ingestion-v2): section-bound text packing` [~230]

### S5-2: tables and the header
- **Files:** E `backend/app/ingestion/v2/chunker.py`, E `backend/tests/test_ingestion_v2_chunker.py`.
  - One table is one chunk up to `config.table_max`; above it, row-boundary parts, header rows repeated, `table_part` `i/n` (INFO `table_split`); a row above the cap splits at cells (logged). `format_header` with `HEADER_FORMAT_VERSION = 1`, 200-character cap, `Table: {title}` only for tables, absent parts omitted; its SHA-256 over fixed example inputs is exposed for the snapshot.
- **Depends on:** S5-1, S3-2. **Req:** 24, 26, 28, 29 (the content and embedding rows).
- **Tests:** under-cap table is one chunk; oversize splits only at rows, repeats header rows, each part under the cap; oversize row splits at cells; header format cases (fiscal known and unknown, table title, cap) and the SHA; header counted in text-chunk size.
- **Commit:** `feat(ingestion-v2): whole-table chunks, oversize split, context header` [~270]

### S5-3: PDF
- **Files:** C `backend/app/ingestion/v2/pdf_blocks.py` (text to blocks with 0-based page tags; blank pages skipped, numbering kept), E `backend/app/ingestion/v2/chunker.py` (`page_numbers` 0-based set, `page` 1-based first page, HTML `[0]`/null), E `backend/tests/test_ingestion_v2_chunker.py`.
- **Depends on:** S5-2. **Req:** 27, Q5 (text only), Q11.
- **Tests:** a chunk spanning two pages lists both; an empty page is skipped and later page numbers hold; PDF has no table chunks.
- **Commit:** `feat(ingestion-v2): PDF blocks with page tags` [~180]

### S5-4: check_chunker quote validity
- **Files:** E `backend/evals/check_chunker.py`, E `backend/tests/evals/test_check_chunker.py`.
  - Runs the pure parser and chunker on the cached filings and applies **both** rules of `golden.validate.check_corpus` to the chunk texts: relevance (every evidence item matches a chunk of its own document) and the labelling rule 27a. Per question and item: v1 and v2 relevant-chunk counts, zero-match items, labelling hits, in separate lists. Exit 1 on any zero-match or invariant failure, 2 when the cache is missing. **Labelling hits are warnings and never exit 1 (Q15, A9).**
- **Depends on:** S5-3, S4-3. **Req:** 52, Q15.
- **Tests:** zero-match item exits 1; a labelling hit exits 0 with a warning; a quote spanning two table rows stays matchable under v2; per-item counts printed.
- **Manual verification 3 (no commit):** run on the cache. **This is CH-0 run early on the developer machine, at $0.** Paste the result into the commit body. Any zero-match item is reported to you before S6; the chunker is not tuned to fit the golden set.
- **Commit:** `feat(evals): check_chunker quote validity (relevance and labelling rules)` [~250]

---

## S6: ingestion integration

### S6-1: F8 failure handling (Q6)
- **Files:** E `backend/app/tasks/ingestion.py`, E `backend/tests/test_ingestion_task.py`.
  - Behaviour, every path:
    | Path | Result |
    |---|---|
    | `no extractable text` | document `failed`, message, WARNING; return (as today) |
    | retryable error (429, 5xx, timeout, connection), retries left | document stays `processing`, WARNING, `self.retry` re-raises |
    | retryable error, retries exhausted | document `failed`, message, ERROR; return |
    | non-retryable API error (400, 401, 404 and other 4xx) | rollback, document `failed` at once with the message, ERROR; no retry; return |
    | any other exception | rollback, document `failed`, message, ERROR `task_failed`; return |
    | document row missing | ERROR `document_row_missing`; return (nothing to record) |
    | recording the failure fails | ERROR `failure_not_recorded` with the exception text, in place of `except Exception: pass`; return |
  - "Retryable" (A4, decided): `openai.RateLimitError` (429), `openai.InternalServerError` and any `APIStatusError` with status ≥ 500, `openai.APITimeoutError`, `openai.APIConnectionError`. Every other `openai.APIError` (400, 401, 404 and other 4xx) is non-retryable and fails the document immediately. One function `_is_retryable(exc)` decides, and a test pins each class and status.
- **Depends on:** S2-2. **Req:** 55 (amended Q6), Observability.
- **Tests:** one test per row (and per status class: 400, 401, 404, 429, 500, 503, timeout, connection), each asserting document status, `error_message`, the log event and whether the task raised.
- **Commit:** `fix(ingestion): record and log every failure path; re-raise only retryable errors` [~200]

### S6-2: replace-on-rerun write, shared by v1 and v2 (Q14)
- **Files:** E `backend/app/tasks/ingestion.py` (`_replace_chunks(db, document_id, chunks, doc_fields)`: `SELECT … FOR UPDATE` on the document, delete its chunks, insert the new ones, update the document, commit; v1 calls it; `conv_uuid` and `user_id` still from the task argument for ingestion, from the row for re-ingestion in S8), E `backend/tests/test_ingestion_task.py`.
- **Depends on:** S6-1. **Req:** 41 (amended Q14), 4, F-P2-10.
- **Tests:** `test_ingest_twice_replaces_v1` (replaces `test_ingest_twice_v1_unchanged`): two runs leave one set, `chunk_count` correct; parity: content, count and embedding inputs of a first run still equal the fixture; a forced failure between delete and insert rolls back to the old chunks.
- **Commit:** `fix(ingestion): replace a document's chunks in one locked transaction (v1 content unchanged)` [~170]

### S6-3: v2 wiring
- **Files:** E `backend/app/tasks/ingestion.py` (v2 branch: `parse_html`/PDF blocks → `detect_sections` → `chunk_v2` with `ChunkerConfig.from_settings()`; writes `chunker_version=2`, `chunk_type`, `section`, `fiscal_year`, `fiscal_period`, `context_header` on chunks; JSONB keys of req 36; document `fiscal_year`, `fiscal_period`, `period_end`, `chunker_version`; embedding input `header + "\n" + content`; `chunking_complete` gains `chunker_version`, `section_count`, `table_chunk_count`, `max_chunk_tokens`; WARNING/INFO events of Observability), E `backend/tests/test_ingestion_task.py`.
  - `chunk_count` is the stored count (req 39). DOCX/CSV/TXT under `CHUNKER=v2` use the v1 chunker and write version 1.
- **Depends on:** S6-2, S5-3, S3-3. **Req:** 36, 37, 39, 40, 29 (embedding row), D-P2-7.
- **Tests:** `test_ingest_v2_writes_columns`, `test_embedding_input_is_header_plus_content` (and `content_tsv` equals `to_tsvector('english', content)`), `test_ingest_twice_replaces_v2`, DOCX under v2 writes version 1, fiscal NULLs do not fail.
- **Commit:** `feat(ingestion): CHUNKER=v2 path writes sections, tables, fiscal data and header` [~280]. Split point: the document-row fiscal fields into S6-3b.

### S6-4: token-aware embedding batches
- **Files:** E `backend/app/tasks/ingestion.py` (`_embedding_batches(inputs, max_tokens, max_count)` for v2 only; `cl100k_base` as the proxy; an input above `EMBEDDING_INPUT_MAX_TOKENS` is split, never truncated; v1 batching unchanged), E `backend/tests/test_ingestion_task.py`.
- **Depends on:** S6-3. **Req:** 26, 38, Q13.
- **Tests:** `test_batches_respect_token_cap`; one oversize input splits; the batch count under `EMBEDDING_BATCH_MAX_TOKENS=0` uses 60,000; v1 batch boundaries equal the fixture's.
- **Commit:** `feat(ingestion): token-capped embedding batches for v2` [~150]

### S6-5: retained uploads (Q1)
- **Files:** E `backend/app/tasks/ingestion.py` (after a successful parse and inside the final write transaction: when `RETAIN_UPLOADS`, `doc.source_url` is empty and the file is within `RETAIN_UPLOADS_MAX_BYTES`, insert a `document_sources` row; over the cap: WARNING `upload_not_retained`, ingestion proceeds; the row is replaced on a rerun), E `backend/tests/test_ingestion_task.py`.
- **Depends on:** S6-2, S1-2. **Req:** Q1 (new).
- **Tests:** retained for an upload; not retained when `source_url` is set, when `RETAIN_UPLOADS=false`, or above the cap; deleting the document deletes its source row (FK cascade); a failed ingestion leaves no source row; the log carries the size and hash, never bytes.
- **Verify:** step-end check; then **the GATE** (id `S6`).
- **Commit:** `feat(ingestion): retain raw upload bytes (RETAIN_UPLOADS, size cap) for later re-ingestion` [~150]

---

## S7: retrieval and harness

### S7-1: fiscal filter
- **Files:** E `backend/app/services/retrieval.py` (`retrieve(..., fiscal_year=None)` keyword-only; both legs add the `lenient`/`strict` predicate; `off` logs `document_retrieval_filter_ignored` with `reason="flag_off"`), E `backend/app/tools/document_retrieval.py` (pass-through when the flag is not `off`; reason code `deferred_phase2` → `flag_off`), E `backend/evals/run_retrieval.py` (replay passes captured `fiscal_year`, records `filters_applied`), E `backend/tests/test_retrieval_service.py`, E `backend/tests/evals/test_run_retrieval.py`. The planner and tool-selector prompts are not touched (Q10).
- **Depends on:** S6-3. **Req:** 42, 43, 46 (D2: replay in the same commit).
- **Tests:** `test_fiscal_filter_modes` (off ignores and logs; lenient returns matching plus NULL; strict matching only; both legs filtered); tool pass-through.
- **Commit:** `feat(retrieval): fiscal_year filter behind FISCAL_FILTER` [~230]

### S7-2: rerank header, rerank truncation, result metadata
- **Files:** E `backend/app/services/retrieval.py` (with `RERANK_WITH_HEADER`, rerank text is `header + "\n" + content` for a non-NULL header; with `RERANK_DOC_MAX_TOKENS` > 0, rerank text is cut to that many `cl100k_base` tokens, head kept, INFO `rerank_doc_truncated` with the count, never the text; `RetrievalTrace` gains `rerank_header_sent: bool` and `rerank_docs_truncated: int`; `_build_chunk_result` adds the metadata keys of req 45; the chunk returned to the agent and the scorer is always the full `content`), E `backend/tests/test_retrieval_service.py`, E `backend/tests/test_retrieval_tracing.py`.
- **Depends on:** S7-1. **Req:** 44, 45, Q3 (new).
- **Check before editing:** `git grep -n "rerank_docs_sent" -- backend/evals` must show no required key; if a result file requires a trace field, the schema bump moves here (D2) and the plan says so in the commit body.
- **Tests:** `test_rerank_with_header` (true sends header + content to the fake transport, false sends content; trace flag); truncation cuts at the limit and counts; limit 0 sends full text; v1 chunks (at most 800 tokens) are never truncated at the default; `test_result_metadata_keys` (new keys present, old keys unchanged); trace holds no text.
- **Commit:** `feat(retrieval): optional header in rerank text, rerank doc cap, v2 metadata keys` [~280]. Split point: truncation into S7-2b.

### S7-3: synthesizer label flag (Q4; the only agent change)
- **Files:** E `backend/app/agent/synthesizer.py` (`_doc_label` returns `metadata["context_header"]` when `SYNTH_CHUNK_LABEL=header` and it is non-empty, else the filename as today; the prompt text at `:19` is not edited), E `backend/tests/agent/test_synthesizer.py` (or the file that covers `_doc_label`; found with `git grep -n "_doc_label" -- backend/tests`).
- **Depends on:** S7-2. **Req:** Q4, 65 (amended).
- **Tests:** default output byte-equal to today for chunks with and without a header; `header` mode labels a v2 chunk with its header and a v1 chunk (NULL header) with its filename; the label reaches the synthesizer prompt through the executor's metadata spread (one test through `executor.py:216-220`'s path).
- **Verify:** `git diff $BASE -- backend/app/agent` lists only `synthesizer.py`; `git diff --stat` for this step is that file plus its test.
- **Commit:** `feat(agent): SYNTH_CHUNK_LABEL=header shows the chunk header in the synthesizer prompt (default off)` [~90]

### S7-4a: seed per chunker
- **Files:** E `backend/evals/seed_corpus.py` (`--chunker {v1,v2}`, default `v1`; v2 uses the constant clerk id `eval:rag-golden-v1-chunker-v2`, its own conversation, writes `manifest.v2.json` / `manifest.smoke.v2.json`; passes `chunker_version` and the `ChunkerConfig` explicitly; `--reset` deletes only the chosen chunker's user; the manifest gains `chunker_version` and the `chunker_config` actually used), E `backend/evals/common.py` (`verify_manifest` additionally checks every chunk of the conversation has the manifest's version and returns one message per violation), E `backend/tests/evals/test_seed_corpus.py`, E `backend/tests/evals/test_common.py`.
- **Depends on:** S6-3. **Req:** 48, 50.
- **Tests:** a v2 seed never touches the v1 user, conversation or `manifest.json`; `verify_manifest` flags a chunk of the wrong version; the DB-name guards (`FORBIDDEN_DB_NAMES`, `TEST_DB_NAME_RE`) still apply; no network (fake embeddings).
- **Commit:** `feat(evals): seed_corpus --chunker with its own user and manifest` [~270]

### S7-4b: snapshot keys, schema 6, check_results
- **Files:** E `backend/evals/common.py` (`config_snapshot` records `CHUNKER`, `chunker_versions_in_scope`, `RERANK_WITH_HEADER`, `FISCAL_FILTER`, `RERANK_DOC_MAX_TOKENS`, `SYNTH_CHUNK_LABEL`, `EMBEDDING_BATCH_MAX_TOKENS`, `EMBEDDING_INPUT_MAX_TOKENS`, the chunker config **read from the manifest**, `header_format_sha256`, corpus stats `chunks`, `tokens_mean`, `tokens_p95`, `tokens_max`, `table_chunk_share`), E `backend/evals/run_retrieval.py` (`SCHEMA_VERSION` 5 → 6), E `backend/evals/check_results.py` (one key set per version; requires the new keys in 6; **rejects** a file whose `chunker_versions_in_scope` has more than one key; accepts a schema-5 file), E `backend/tests/evals/test_common.py`, E `backend/tests/evals/test_check_results.py`, E `backend/tests/evals/test_run_retrieval.py`.
- **Depends on:** S7-4a, S7-2. **Req:** 47, 51, 54, 89-style one-bump rule.
- **Tests:** snapshot keys present and secret-free; a mixed-version file is rejected; a Phase 1 (5) file is still accepted; the chunker config in a snapshot equals the manifest's even when the environment differs.
- **Commit:** `feat(evals): record chunker settings; schema 6; reject mixed chunker versions` [~270]

### S7-4c: validate with a manifest
- **Files:** E `backend/evals/golden/validate.py` (`--manifest <path>`; the labelling rule is exempt for a manifest with `chunker_version=2`, reported as a warning; golden v1 and smoke bytes unchanged), E `backend/tests/evals/test_golden_validate.py`.
- **Depends on:** S7-4a. **Req:** 53, Q15.
- **Verify:** `git diff $BASE -- backend/evals/golden/v1.jsonl backend/evals/golden/smoke.jsonl backend/evals/golden/corpus.json` is empty.
- **Commit:** `feat(evals): golden.validate --manifest; labelling rule is a warning on v2 corpora` [~110]

### S7-5: e2e mocked, both chunkers
- **Files:** E `backend/tests/evals/test_e2e_mocked.py`.
  - A synthetic two-filing corpus seeded under each chunker through `seed_corpus` with fake embeddings; `run_retrieval --smoke --offline` exits 0 for both manifests; the v2 file records `chunker_versions_in_scope={2: n}`; the existing 15 cases still pass.
- **Depends on:** S7-4b. **Req:** 54, `test_e2e_mocked` (extended).
- **Commit:** `test(evals): e2e smoke over a v1 and a v2 synthetic corpus` [~180]

### S7-6: compare tool (Q16)
- **Files:** C `backend/evals/compare_chunkers.py` (inputs: the result files of arm A and arm B, one or three each; reads `questions[].k10.ndcg` and `by_category`; averages a question over an arm's runs; prints the table and a verdict; exit 0 when the rule holds, 1 when not, 2 on a bad input), C `backend/tests/evals/test_compare_chunkers.py`.
  - Rule, fixed here before any run: (a) mean nDCG@10 of B minus A ≥ +0.02 over answerable questions; (b) questions B wins ≥ questions B loses (equal to 4 decimals is a tie); (c) no category's mean nDCG@10 lower by more than 0.05, checked only for categories with at least 12 answerable questions (figure_text, figure_table, narrative); cross_period, cross_company and unanswerable get a per-question table marked informational and are not part of the verdict. It refuses files whose `chunker_versions_in_scope` or flags (other than the corpus) differ, and files with `n_errors > 0`. It prints the retrieval-plus-rerank p95 when `k10.timings_ms` is present; it is information only and not part of the verdict (A6).
- **Depends on:** S7-4b. **Req:** Q16, Deferred measurements decision rule.
- **Tests:** synthetic result files cover pass, each failing clause alone, a tie, mismatched flags, 1-run and 3-run arms.
- **Verify:** step-end check; then **the GATE** (id `S7`).
- **Commit:** `feat(evals): compare_chunkers implements the v2 adoption rule (offline)` [~230]

---

## S8: re-ingestion (standalone CLI, Q8)

### S8-1: the unit of work
- **Files:** C `backend/app/maintenance/__init__.py`, C `backend/app/maintenance/reingest.py` (`reingest_document(document_id, target_chunker) -> ReingestResult` with status `replaced | skipped_current | skipped_no_source | skipped_unsupported_source | failed` and a reason; source order: `document_sources`, else a `sec.gov` `source_url` fetched with `edgar_user_agent()`; fetch to a temp file deleted in `finally`; parse, chunk, embed with no database write; then `_replace_chunks` (S6-2) which re-checks `documents.chunker_version != target` under the row lock; scope read **from the document row**), C `backend/tests/test_reingest.py`.
- **Depends on:** S6-5, S7-4a. **Req:** 56–59, 62, F-P2-12.
- **Tests (integration, fake embed, patched fetch):** `test_reingest_swap_atomic` (forced failure at the embed step and inside the transaction leave chunks, count, status and version unchanged); `test_reingest_idempotent`; `test_reingest_concurrent_skips` (two sessions, the second waits and reports `skipped_current`); `test_reingest_scope_from_document`; no source → `skipped_no_source` with the reason "upload predates retention; left at v1"; non-`sec.gov` URL → `skipped_unsupported_source`; a retained upload re-ingests from its stored bytes.
- **Commit:** `feat(reingest): atomic per-document re-ingestion from retained bytes or sec.gov` [~280]. Split point: the fetch into S8-1b.

### S8-2: the CLI
- **Files:** E `backend/app/maintenance/reingest.py` (`python -m app.maintenance.reingest --conversation <uuid> --to {v1,v2} [--apply] [--limit N]`; dry run by default prints filename, current version, source present, estimated tokens (`chunk_count × 800`, labelled an estimate) and no document text; exit 0 only when no document `failed`), C `backend/app/maintenance/__main__.py` if needed, E `backend/tests/test_reingest.py`.
  - A standalone process: it is not a Celery task and does not use the queue, so the single-worker constraint is not involved (A2). It still refuses to run when `DATABASE_URL` ends in `/fincopilot` unless `--i-know-this-is-production` is passed (a guard added because the tool is destructive; A10).
- **Depends on:** S8-1. **Req:** 60, 61, Q8.
- **Tests:** dry run writes nothing and prints no text; `--limit`; exit codes; `--to v1` rebuilds with the v1 chunker; the production guard.
- **Commit:** `feat(reingest): operator CLI with dry run (no Celery)` [~200]

---

## S9: documents and code exit gate

### S9-1: documentation
- **Files:** E `README.md`, E `docs/ARCHITECTURE.md` (ingestion v2, the settings and their defaults, the CLI, retention), E `docs/privacy/data-processors.md` (retained uploads: where, how long, how deleted, no new processor), E `docs/evals/phase1-exit.md` (a one-line pointer to `phase2-exit.md`).
- **Depends on:** S8-2. **Req:** Documentation, privacy.
- **Verify:** `git diff --stat` shows docs only; `Select-String README.md,docs\ARCHITECTURE.md -Pattern '800.token|100.token overlap'` finds no description that is now wrong for v2.
- **Commit:** `docs: describe ingestion v2, retention and the re-ingestion CLI` [~200]

### ⛔ STOP G-END: code exit gate
1. **Gate 1:** the GATE procedure (id `END`): exactly the 14 known failures, no collection error, no network block.
2. **Gate 2:** `python -m pytest tests/evals/test_e2e_mocked.py -q` passes; CLI SMOKE for `v1` and for `v2` (`manifest.v2.json` seeded **only** by the e2e test's synthetic corpus, so the CLI v2 smoke is replaced by that test and recorded as such: no seeding is allowed); every result file has `offline = true` and `check_results --retrieval-only --smoke` prints only the offline rejection.
3. **Gate 3:** the parity test (`test_v1_output_unchanged`) and every F8 path test pass.
4. **Migration check:** `alembic heads` on the scratch DB prints `0013`; the round trip test passes.
5. **Scope checks** (`$BASE` computed now):
   - `git diff $BASE -- backend/app/agent` lists only `backend/app/agent/synthesizer.py` (Q4);
   - `git diff $BASE -- frontend backend/Dockerfile Dockerfile backend/pyproject.toml` is empty (no new dependency, req 63–64);
   - `git diff $BASE -- backend/evals/golden/v1.jsonl backend/evals/golden/smoke.jsonl backend/evals/golden/corpus.json` is empty;
   - every `git log --oneline $BASE..HEAD -- <paths>` cross-check lists no commit for the empty ones;
   - `git grep -n "OpenAI(\|requests\.\|httpx\." -- backend/app/ingestion` shows no network import in the pure modules.
6. **Manual verification 4:** record every command, count and result file. Wait for approval.

### S9-2: phase2-exit.md
- **Files:** C `docs/evals/phase2-exit.md`: gate commands and counts; the deferred measurements checklist (below); the Q16 rule in words; the production runbook (A7): after the final session, if the rule passes, set `CHUNKER=v2` for new documents, then optionally run `python -m app.maintenance.reingest` dry run and `--apply` per conversation, on the machine that holds the database, outside the worker; rollback is `CHUNKER=v1` and `--to v1`.
- **Depends on:** G-END. **Verify:** every Gate number in the file matches `$S\gate-END.txt` and the result files.
- **Commit:** `docs(evals): record Phase 2 code exit gate and deferred measurements` [~150]

---

## Deferred measurements checklist (final session; none run in Phase 2)

**Session rules (Phase 1's):** one SHA with a clean tree; one process per run; flags by environment variables only; no `--offline`; `check_results` on every file; a written budget approved before any live call; a per-item "go". Prices and limits below are **unverified** (from the spec and memory) and are re-read at step B.

**Arnav's tasks before the session**
| ID | Task | Cost |
|---|---|---|
| HC | Hand-confirm `fiscal_year` and `fiscal_period` for the 10 `corpus.json` filings and write them to `evals/golden/fiscal_confirmed.json` (the golden set implies MSFT 10-Q ended 2026-09-30 is fiscal 2027 and NVDA 10-Q ended 2026-07-26 is fiscal 2027). `check_chunker` compares them with the extracted facts. | 20–30 min, $0 |

**Budget gate additions (B):** read the embedding endpoint's per-input and per-request token limits and set `EMBEDDING_INPUT_MAX_TOKENS` and `EMBEDDING_BATCH_MAX_TOKENS` below them (Q13); decide whether the reranker is hosted (3 runs per arm) or local/passthrough (1 run per arm); add the CH items to the written total.

| # | What runs | Configuration | Output | Rule | Cost (unverified) |
|---|---|---|---|---|---|
| PRE | Full suite and offline gates on the final SHA | none | gate log | 14 known failures only | $0 |
| CH-0 | `check_chunker` on the cached filings (already run at S3-4 and S5-4; re-run on the final SHA) | none | `docs/evals/chunker-v2-quotes.md` | exit 0 before any seed | $0 |
| CH-1 | Seed the v2 corpus: `seed_corpus seed --chunker v2`, token-aware batches, then `golden.validate --manifest manifest.v2.json` | embedding limits from B | manifest v2 | validate exits 0 | about 1.5–2.5M tokens (v1 was about 2.2–2.5M); at $0.02 per 1M ≈ $0.03–0.05, or free and request-limited (about 150 a day) on GitHub Models |
| CH-2 | v1 arm: M11's flags, `RERANK_FLOOR` unset, v1 manifest, **after CH-1**, back to back with CH-3 | 1 run (passthrough or local) or 3 runs (hosted reranker) | `docs/evals/chunker-compare.md` | comparison baseline | hosted: about 19M rerank tokens per 3 runs; otherwise $0 |
| CH-3 | v2 arm: identical flags, v2 manifest, same number of runs | same | same | `compare_chunkers` (Q16) | hosted: 156 calls × 50 chunks × average v2 chunk tokens (at 500 about 3.9M a run) |
| CH-4 | Both arms at `linear`/`and`/`passthrough`, 1 run each | cache | same | informational: the chunker alone | $0 |
| CH-5 | Per-arm floor (optional): `calibrate_floor` on each corpus separately | one extra `--include-unanswerable` run per arm | same | informational | $0 within allowance |
| CH-6 | Corpus stats and EXPLAIN from the CH-2 and CH-3 snapshots | — | counts, tokens, table share, `uses_hnsw`, `ann_truncated_count` | **`uses_hnsw` must be equal in the two arms or the pair is invalid** and re-run after a note | $0 |
| CH-7 | Header ablation (optional): `RERANK_WITH_HEADER` true vs false on the v2 manifest | CH-3 flags | same | informational | as CH-3 |
| CH-8 | Fiscal filter (optional, replay): `lenient` and `strict` on both corpora | replay file, cache | same | informational: `strict` on v1 returns nothing | $0 |
| CH-9 | `SYNTH_CHUNK_LABEL=header` vs `filename` answers (optional): `run_answers --judge external`, `gpt-6-luna`, one run per label on the v2 corpus | CH-3 flags | answers file | informational | about $0.15–0.30 a run (Phase 1's estimate); external judge free |
| ANS-3 | Answers on each arm (optional) | CH-2 / CH-3 flags | answers file | informational | as CH-9 |

**Adoption rule (Q16), computed by `evals/compare_chunkers.py`:** mean nDCG@10 +0.02 or more; per-question wins ≥ losses; no category mean (figure_text, figure_table, narrative only) down by more than 0.05. If it fails, `CHUNKER` stays `v1` and the v2 results are published as they are. v1.jsonl is the authoritative set. cross_company, cross_period and unanswerable are reported per question as information only (A6); the p95 latency is printed, not gated.

**After the session, only if the rule passes (not part of the session; runbook in `phase2-exit.md`):** flip `CHUNKER=v2` for new documents; production re-ingestion by the CLI, dry run first, conversation by conversation, then on your "go" `--apply`. Uploads from before retention stay v1.

---

## Traceability

### Decisions → step
| Q | Step | Q | Step |
|---|---|---|---|
| Q1 | S1-1 (table), S2-1 (settings), S6-5, S8-1, S9-1 | Q9 | Setup commit (Appendix A) |
| Q2 | S3-3, S3-4, HC | Q10 | S7-1 |
| Q3 | S2-1, S2-2, S5-1/2, S7-2, S7-4b | Q11 | S5-3 |
| Q4 | S7-2 (metadata), S7-3, G-END scope check | Q12 | S1-1 |
| Q5 | S5-3 | Q13 | S2-1, S6-4, B |
| Q6 | S6-1 | Q14 | S6-2 |
| Q7 | excluded; G-END golden-file diff | Q15 | S5-4, S7-4c |
| Q8 | S8-1, S8-2, S9-2 runbook | Q16 | S7-6, deferred rule |

### Requirements → step
| Req | Step | Req | Step | Req | Step |
|---|---|---|---|---|---|
| 1 | whole plan order | 23 | S5-1 | 45 | S7-2 |
| 2 | step-end checks | 24 | S5-2 | 46 | S7-1 |
| 3 | S0-1 | 25 | S5-1 | 47 | S7-4b |
| 4 | S0-1, S1-2, S2-1, S6-2 | 26 | S5-1, S5-2, S6-4 | 48 | S7-4a |
| 5 | S2-1 | 27 | S5-3 | 49 | S1-2 |
| 6 | S2-1 | 28 | S5-2 | 50 | S7-4a |
| 7 | S2-1, S2-2 | 29 | S5-2, S6-3, S7-2, S7-3 | 51 | S7-4b |
| 8, 9 | S2-2, S6-3 | 30–34 | S1-1 | 52 | S3-4, S4-3, S5-4 |
| 10–13 | S3-1 | 35 | S1-2 | 53 | S7-4c |
| 14–17 | S3-2 | 36, 37 | S6-3 | 54 | S7-4a/b, S7-5 |
| 18 | S3-3 | 38 | S6-4 | 55 | S6-1 |
| 19, 20 | S4-1 | 39, 40 | S6-3 | 56–59, 62 | S8-1 |
| 21, 22 | S4-2 | 41 | S6-2 | 60, 61 | S8-2 |
| 42, 43 | S7-1 | 44 | S7-2 | 63–65 | G-END scope checks |

- **66–71 (G-GROW):** excluded by Q7; no step. Requirements with no step and no exclusion: **none**.

### Spec tests → step
| Test | Step |
|---|---|
| `test_ingestion_v1_parity` / `test_v1_output_unchanged` | S0-1 |
| `test_ingestion_v2_html.py` | S3-1, S3-2 |
| `test_ingestion_v2_facts.py` | S3-3 |
| `test_ingestion_v2_sections.py` | S4-1, S4-2 |
| `test_ingestion_v2_chunker.py` | S5-1, S5-2, S5-3 |
| `test_reingest.py` | S8-1, S8-2 |
| `test_check_chunker.py` | S3-4, S4-3, S5-4 |
| harness tests (seed per chunker, `verify_manifest`, `check_results`, snapshot keys, `schema_problems`) | S1-2, S7-4a, S7-4b |
| `test_ingest_v1_default_writes_defaults` | S1-2 |
| `test_ingest_v2_writes_columns`, `test_embedding_input_is_header_plus_content`, `test_ingest_twice_replaces_v2` | S6-3 |
| `test_ingest_twice_v1_unchanged` → `test_ingest_twice_replaces_v1` (Q14) | S6-2 |
| `test_reingest_swap_atomic`, `_idempotent`, `_concurrent_skips`, `_scope_from_document` | S8-1 |
| `test_fiscal_filter_modes` | S7-1 |
| `test_rerank_with_header`, `test_result_metadata_keys` | S7-2 |
| `test_batches_respect_token_cap` | S6-4 |
| `test_e2e_mocked` (extended) | S7-5 |
| Alembic round trip | S1-1 |

Tests not in the spec's testing plan:
| Test | Step | Covers |
|---|---|---|
| Settings defaults and validation | S2-1 | Q3, Q13, req 6 |
| F8 path table (6 tests) | S6-1 | Q6 |
| Retention (5 tests) | S6-5 | Q1 |
| Rerank truncation tests | S7-2 | Q3 |
| Synthesizer label tests | S7-3 | Q4 |
| `compare_chunkers` tests | S7-6 | Q16 |
| Reingest CLI production guard | S8-2 | A10 |
| Pure-module import test (no db, network, settings) | S3-1 | req 10, D-P2-7 |

---

## Ambiguities (all resolved at review, 2026-12-18)
- **A1. `check_chunker` order.** Accepted: created at S3-4, extended at S4-3 and S5-4; no `check_chunker` work in S7.
- **A2. Re-ingestion is a CLI, not a task (Q8).** Accepted: a standalone process outside the worker; no `app/tasks/reingest.py`.
- **A3. Retention details.** Accepted: bytea in a new `document_sources` table inside `0013` (object storage is a later hosting decision); `RETAIN_UPLOADS_MAX_BYTES` defaults to `MAX_UPLOAD_BYTES` (50,000,000); only documents with no `source_url` are retained; the `0013` downgrade refuses while the table has rows.
- **A4. Retryable errors (Q6).** Decided: 429, 5xx, timeouts and connection errors are retried; 400, 401, 404 and other 4xx fail the document immediately. Implemented in S6-1.
- **A5. Synthesizer label (Q4).** In `header` mode the label is the header alone; the prompt sentence at `synthesizer.py:19` is not edited. (Not objected to at review.)
- **A6. Q16 details.** Decided: the category clause uses per-category nDCG@10 and applies only to categories with at least 12 questions (figure_text, figure_table, narrative); cross_period, cross_company and unanswerable are per-question information only; p95 latency is printed only. Equal to 4 decimals is a tie.
- **A7. When `CHUNKER=v2` goes live.** Accepted: after the final session if the rule passes; the plan changes no deployed setting.
- **A8. Hand-confirmed fiscal values.** Accepted: new file `evals/golden/fiscal_confirmed.json`; `corpus.json` is not edited.
- **A9. Q15 scope.** Labelling-rule hits on a v2 corpus are warnings everywhere. (Not objected to at review.)
- **A10. CLI production guard.** Accepted.
- **A11. Sizes as settings.** Accepted as planned; the chunker config used is recorded in the manifest at seed time.
- **A12. Full-suite count.** Gates at PRE-0, S2-2, S6-5, S7-6 and G-END; S2-2 and S7-6 are the first to drop if the machine cannot take it.
- **A13. Spec req 52 "labelling hits exit 1 for golden v1"** is superseded by Q15.
- **A14. `fincopilot_p1_eval`.** Confirmed to exist at `0012`; Docker must be running for S1-3, CLI SMOKE and the migration round trip.

---

## Amendments 2026-12-19 (decision after S4-3)
S4-3 on the cached filings found XOM 10-K `section_detection_failed`, MSFT running page headers defeating req 21's duplicate rule, JPM 10-K page-header Parts and an "Item 7A of the registrant's…" fragment (commit `c8991ef`). Arnav chose option B plus two fixes. New step **S4-2b** before S5 (`sections.py`, new `app/ingestion/v2/sec_items.py`, `check_chunker.py`, tests); **split point:** fixes 5–6 and the S4-3 re-run into **S4-2c**.
- **A15 (req 20 amended).** Headings are rejected only inside data tables; a layout-table text block (`in_table`) may be a heading.
- **A16 (req 21 amended).** Of an Item key found more than once after the table of contents, the **first** occurrence with at least 100 following tokens wins, else the first occurrence. A table-of-contents line followed by at least 100 tokens ends the cluster **inclusively** (so a table of contents built from layout tables whose last line precedes cover text yields no false heading).
- **A17 (S4-1 interpretation revised).** A Part line attaches to the next Item only when at most 20 tokens lie between them; otherwise it opens nothing and stays in the run before it.
- **A18 (req 20 pattern amended).** An Item match is rejected when the Item id is followed by a lower-case word ("Item 7A of the registrant's…").
- **A19 (10-K keys).** For 10-K only, the part comes from the item number (Items 1–4 Part I, 5–9C Part II, 10–14 Part III, 15–16 Part IV), overriding detected Part lines. 10-Q keeps detected parts.
- **A20 (req 28, 36 amended).** For standard 10-K and 10-Q items, `section_title` (and so the context header) is the official SEC item title from a lookup keyed by form and item (`Item 1A. Risk Factors`); the raw extracted heading is kept as `raw_section_title` in chunk metadata (S6-3 writes it). Unknown items keep the raw title. The titles are written from the Form 10-K and 10-Q item lists without a live check (D12) and are recorded as unverified.
- **Known limits (accepted, not fixed):** JPM 10-Q is almost wholly unsectioned (its body has no Item 1/2 headings); JPM 10-K Item 15 and XOM 10-K Item 16 absorb the financial section that follows the Items in those filings' layouts.
- **Check after S4-2c.** `check_chunker` reports the unsectioned token share per filing; the S4-3 report is re-run and the before/after table goes in the S4-2c commit body. Work stops only if a filing still has more than 20 % unsectioned tokens for a reason other than the known limits.

---

## Appendix A: text of the "Decisions 2026-12-18" section (added to `docs/specs/ingestion-v2.md` at Setup)

> ## Decisions 2026-12-18
> Answers to the open questions. Where a decision changes an earlier requirement, the decision wins and `ingestion-v2-plan.md` "Spec amendments" lists the change.
> - **Q1.** Existing uploads stay at v1. Raw bytes of new uploads are retained from now on (`RETAIN_UPLOADS`, default on, with a size cap), stored as bytea in Postgres for now; object storage is a later hosting decision. Users are never asked to re-upload.
> - **Q2.** Fiscal facts come from inline XBRL only; NULL when absent. Arnav hand-confirms fiscal year and period for the 10 `corpus.json` filings as a deferred task before the final session.
> - **Q3.** The sizes are configurable starting values, not tuned before measurement. `RERANK_DOC_MAX_TOKENS` (default 1500) is added; truncation is logged.
> - **Q4.** Header placement as specified. `SYNTH_CHUNK_LABEL=filename|header` (default `filename`) is added; it is the only agent-side change and sits behind the flag. No third seed by default.
> - **Q5.** PDF tables are text only.
> - **Q6.** On any exception the document is set to `failed` with an error message and the failure is logged. Only retryable errors (429, 5xx, timeouts, connection errors) are re-raised for Celery retry; 400, 401 and 404 fail the document at once. Each path has a test.
> - **Q7.** G-GROW is a separate later step, not in this plan. `v1.jsonl` stays authoritative for adoption.
> - **Q8.** v2 applies to new documents first. Production re-ingestion happens only after the final session shows v2 winning, as a one-off CLI job outside the worker.
> - **Q9.** Closed. The reference is q001 at rank 38 of 50 on the full corpus (`baseline.md`).
> - **Q10.** `lenient`. The planner advertising `fiscal_year` is Phase 3.
> - **Q11.** Keep 0-based `page_numbers`, add 1-based `page`.
> - **Q12.** The default `chunker_version` is 1.
> - **Q13.** Endpoint limits are confirmed at the final session's budget step. Defaults are conservative and configurable.
> - **Q14.** Replace-on-rerun applies to v1 as well, as an unflagged bug fix. v1 chunk content stays byte-identical (parity fixture).
> - **Q15.** Two evidence items in one chunk are acceptable for non-v1 manifests.
> - **Q16.** Adopt v2 if mean nDCG@10 improves by 0.02 or more, per-question wins are at least losses, and no category falls by more than 0.05. The category clause applies only to categories with at least 12 questions (figure_text, figure_table, narrative); the others are reported per question as information only, and p95 latency is printed only. Three runs per arm only where a hosted reranker adds variance; otherwise one.
