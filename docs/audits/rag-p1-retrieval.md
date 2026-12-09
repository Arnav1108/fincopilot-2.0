# Audit: RAG v2 Phase 1 — retrieval core and reranker

Report-only. No source files were changed, and nothing was run: no tests, database, seed or network calls. Line numbers are from `rag/p1-retrieval` at `409b11b` as read on 2026-12-10.

**Scope.** The Phase 1 items as given for this audit: a reranker provider package; a migration that promotes filter columns; retrieval v2 (dense and FTS run in parallel, top 100 each, then RRF with k=60 down to the top 50); new score fields on `ChunkResult`; filters passed through from the tool; `sentence-transformers` moved to an optional extra; a reranker vendor bake-off; and score-floor calibration. Inputs: `docs/specs/rag-eval-harness-plan.md` amendments A15–A22 (mainly A22's Phase 1 FTS finding) and `docs/audits/rag-p0-eval.md` F3, F4, F6, F7, F14 and F22.

**Not available.** The separate build-phases plan is not in this worktree (`docs/` or `docs/specs/`) or under `~/.claude/plans`. This audit uses the Phase 1 item list above. Where the plan may already settle something, the finding is phrased as a question (see "Open questions").

---

## Summary

- **The eval harness reads Phase 0 retrieval internals directly. Phase 1 will break three of them unless it keeps them or updates them in the same commit:**
  - `_RERANK_CANDIDATE_MULTIPLIER`, imported by `evals/common.py:301` and pinned to 15/150 by `tests/evals/test_common.py:417-420`.
  - `settings.HYBRID_SEARCH_ALPHA`, read by `getattr` in `common.py:374` and required by `check_results.py:29`.
  - `RetrievalTrace.candidate_k`, which drives `ann_truncated` (`run_retrieval.py:201`).
  The `return_trace` keyword, the `vector`/`fts`/`merged` lists and their `chunk_id`s must also stay.
- **"Parallel" dense and FTS cannot share one `AsyncSession`.** `retrieve` gets a single `db` from every caller (`retrieval.py:244-254`). An asyncpg connection runs one statement at a time, so `asyncio.gather` on two `db.execute` calls fails. Opening a second session inside `retrieve` would go through `AsyncSessionFactory`, which points at `DATABASE_URL`, not at the test database the tests inject (`test_retrieval_service.py:23-35`). The safe design is one SQL statement: a dense CTE plus an FTS CTE, with RRF done in SQL or in Python.
- **RRF produces exact ties, and nothing breaks them today.** A chunk found only by the dense list at rank *r* and a chunk found only by FTS at rank *r* both score `1/(60+r)`. The current code orders by distance with no tie-breaker (`retrieval.py:348`, `586`) and merges by iterating over a `set` (`:456`). Without a fixed tie-break such as `chunk_id`, top-5 membership can change between runs, and eval deltas become noise.
- **What `similarity_score` means reaches the UI.**
  - `chat.py:61-71` averages it as "cosine in [0, 1]" into `messages.relevance_score`.
  - `MessageBubble.tsx:44-46` shows that average as a percentage.
  - If it becomes an RRF score (at most ≈ 0.033), the badge reads "RAG · 3%". If it becomes raw cross-encoder logits, the badge can go negative or above 100%.
  The new score fields should be additive and optional. `similarity_score` needs one written definition.
- **A22: FTS returns nothing for most natural-language questions.** `websearch_to_tsquery` ANDs every term (`retrieval.py:570`). Moving to OR is not enough on its own, because `ts_rank_cd` has no IDF. An OR over generic 10-K words ("company", "fiscal", "year") ranks chunks by how often those words occur, and a top-100 FTS list then adds noise to RRF. Phase 1 needs term selection (or weighting) and should measure it with the existing `fts_stage_coverage` diagnostic.
- **Dense top 100 outgrows the HNSW default (F4).** `hnsw.ef_search` defaults to 40, and the `user_id`/`conversation_id` filters are applied after the index scan. If the planner picks HNSW, a `LIMIT 100` dense stage returns at most about 40 rows. Phase 1 must either `SET LOCAL hnsw.ef_search` (≥ 100) or use iterative scans. `config_snapshot` reads `SHOW hnsw.ef_search` in its own session (`common.py:394`), so it will not see a `SET LOCAL` made inside `retrieve`.
- **Score-floor calibration has no input path in the harness yet.** `run_retrieval` never sends unanswerable questions to `retrieve` (`run_retrieval.py:360-361`, asserted by `test_unanswerable_never_sent_to_retrieve`), and it records only the final `similarity_score` per returned chunk. Calibrating a floor needs per-chunk scores for both answerable and unanswerable questions, by provider.
- **Filter passthrough fixes F6, but only if fiscal year has a real source.** Promoting `ticker` and `doc_type` from `documents` to `document_chunks` is a plain backfill. `fiscal_year` has no column anywhere: `Document` has only `filing_date` (`models/document.py:53`). The calendar year of `filing_date` is not the fiscal year for off-calendar 10-Qs (for example NVDA, whose fiscal year ends in late January). Where it does match, as for AAPL's 10-K filed in November, that is a coincidence of the calendar, not a rule.
- **Moving `sentence-transformers` to an extra turns `RERANK_ENABLED=True` with the local provider into a silent fallback.** The image installs `pip install .` (`backend/Dockerfile:6`). The lazy import fails, the failure is latched (`retrieval.py:174-181`), and every call returns `rerank_mode="fallback"`. Nothing at startup says so.
- **A hosted reranker sends user document text to a third party.** The bake-off needs an explicit data-egress decision, an API key added to `SECRET_SETTINGS` (`common.py:189-200`) so it is redacted, and provider and model recorded in the config snapshot (`common.py:179-186` records only `RERANK_ENABLED`).

---

## A. Files Phase 1 touches: current behaviour and what changes

### A1. `backend/app/services/retrieval.py`

| Lines | Current behaviour | Phase 1 change | Risk |
|---|---|---|---|
| `23` | `RerankMode = Literal["disabled", "applied", "fallback", "skipped_empty"]` | A provider package may need a mode such as "timeout" or "skipped_floor" | Widening the Literal is safe. Renaming a value breaks `test_retrieval_tracing.py:342-361` and any saved trace readers |
| `33-45` | `MergedCandidate{chunk_id, vector_score, bm25_norm: float\|None, hybrid_score}` (plan A16 O1) | RRF needs `dense_rank`, `fts_rank` and `rrf_score`; `hybrid_score`/`bm25_norm` no longer mean anything | `score_k50` reads only `merged[*].chunk_id` (`run_retrieval.py:195`), so adding fields is harmless there. Removing fields breaks `test_retrieval_tracing.py:276-281`. Record the decision (keep as None, or bump `SCHEMA_VERSION`) |
| `48-65` | `RetrievalTrace{top_k, candidate_k, vector, fts, fts_error, merged, merged_pre_truncation_count, hybrid_search_applied, rerank_mode, final, timings_ms}` | Needs a per-stage limit (100), an RRF pool size (50), reranker provider and model, and per-chunk rerank scores | `candidate_k` is the `ann_truncated` denominator (`run_retrieval.py:201`). If it stays `top_k*3` while the dense limit becomes 100, `ann_truncated` is wrong in both directions (see F-P1-04) |
| `76`, `319` | Embedding model held in a constant, and the string is repeated literally at `319` | — | Cleanup: use `_EMBEDDING_MODEL` at `319`. `common.py:175` keeps a third copy |
| `164-196` | Local cross-encoder `ms-marco-MiniLM-L-6-v2`; lazy import; load failure latched for the life of the process; `_rerank_sync` returns `ChunkResult`s and throws away the scores | Moves into the provider package (local, plus hosted vendors) | (a) The latch means a provider that fails once at startup stays down until restart. (b) The scores are thrown away at `195-196`, so a floor cannot be applied or calibrated. (c) ms-marco cross-encoder output is unbounded logits, not [0, 1] |
| `199-214` | `_build_chunk_result` writes `doc_ticker`, `doc_type` and `doc_filing_date` into `metadata` | Filter keys move into SQL (promoted columns). The metadata keys should stay for attribution | Executor and synthesizer read these keys through `ChunkDict.metadata` (`executor.py:216-223`). Do not rename them |
| `218-254` | Overloads: `return_trace: Literal[False]` returns a list; `Literal[True]` returns `(list, RetrievalTrace)`. Keyword-only | Must stay exactly as is | `run_retrieval.py:135-139` sends `return_trace` only when it is True. `test_run_retrieval.py:243,271-272,508` assert that the k=5 call does not pass it |
| `272-288` | Parent span opened before `_retrieve`; `abort` on any exception | New sub-stages (`retrieval.rrf`, a reranker provider span) should follow the same metadata-only rule | `test_spans_parent_and_five_children_metadata_only` (`test_retrieval_tracing.py:412`) asserts **five** children. Adding a child span fails that test unless it is updated. A hosted-reranker span must not log the document text sent to the vendor |
| `315-327` | Embedding: builds a new `AsyncOpenAI` client on every call | Unchanged | Note only |
| `330` | `candidate_k = top_k * 3` | Replaced by fixed limits: dense 100, FTS 100, RRF 50 | **This removes audit F3** (the pool no longer depends on `top_k`). It also means `top_k > 50` cannot be served. `DIAGNOSTIC_K = 50` (`run_retrieval.py:40`) is right at the limit. The tool's filter over-fetch `top_k*4` (up to 80) goes past it (A2) |
| `334-352` | Dense: `ORDER BY cosine_distance LIMIT candidate_k`, scoped by user, conversation, `embedding IS NOT NULL` and optional `doc_ids` | `LIMIT 100`, plus SQL filters on promoted columns, plus an `ef_search` setting | No tie-breaker at `348`. HNSW post-filtering with extra filter columns makes F4 worse |
| `363-397` | An empty dense result returns early, so **FTS is never run** | Under RRF, FTS should still run when dense is empty (for example rows not yet embedded). Today both stages require `embedding IS NOT NULL` (`339`, `576`), so this cannot happen yet | If Phase 1 lifts the `embedding IS NOT NULL` filter on FTS, the early return has to move |
| `406-423` | FTS runs after dense, sequentially, on the same session; any exception is caught and recorded as `fts_error`, and the vector pool is used | Run in parallel with dense | See F-P1-01. If both stages share one SQL statement, an FTS failure also fails the dense part, and the current "FTS raises → vector only" fallback (`test_fts_raises_sets_fts_error_and_keeps_results`, `test_retrieval_tracing.py:316`) can only be kept by retrying without the FTS CTE |
| `425-486` | Min-max normalisation; `alpha*cos + (1-alpha)*bm25`; missing side counts as 0; iterates over a `set`; sort; truncate to `candidate_k` | RRF: `Σ 1/(60 + rank)`; truncate to 50 | Ties (F-P1-03). `HYBRID_SEARCH_ALPHA` (`453`) stops being used, but the eval harness still needs it to exist (F-P1-02) |
| `488-500`, `592-618` | `_rerank`: empty → `skipped_empty`; flag off → `candidates[:top_k]` `disabled`; otherwise `to_thread` the cross-encoder; any exception → `fallback` | Provider dispatch; hosted calls are async I/O, not `to_thread`; floor applied after rerank | A hosted call needs a timeout. Without one, a slow vendor blocks the whole tool call (neither `executor.py` nor `tools/base.py` sets a timeout). `reranker_applied` logs `query_preview=query[:50]` (`611`), which is user text in logs |
| `560-590` | `_fts_query`: `websearch_to_tsquery('english', q)`, `@@`, `ts_rank_cd`, `LIMIT candidate_k` | OR semantics or term selection; `LIMIT 100` | A22: 0 FTS rows on 3 of the 4 answerable smoke questions. `websearch_to_tsquery` also reads a literal `or` as an operator and ` -word` as NOT. Questions written by the LLM can trigger both |

### A2. `backend/app/tools/document_retrieval.py` and `backend/app/schemas/tools/document_retrieval.py`

| Lines | Current behaviour | Phase 1 change | Risk |
|---|---|---|---|
| tool `19-22` | `has_filters` → `fetch_k = top_k * 4` | Filters go to `retrieve()` as SQL predicates; the over-fetch goes away | With RRF capped at 50, `fetch_k` of up to 80 (`top_k` ≤ 20 × 4) would be silently cut |
| tool `24-32` | Calls `retrieve(db, user_id, conversation_id, query, top_k, doc_ids)`, all by keyword | Add `ticker`, `doc_type`, `fiscal_year` (or a filters object) | `retrieve`'s positional order (`db, user_id, conversation_id, query, top_k, doc_ids`) is used positionally by `documents.py:242` and the eval runner (`run_retrieval.py:146`). Add the new parameters as keyword-only after `doc_ids` |
| tool `53-65` | `_apply_filters` reads `meta["ticker"]`, `meta["doc_type"]`, `meta["fiscal_year"]`. Only `doc_type` is ever written (F6) | Delete `_apply_filters`, or keep it as a no-op behind SQL filtering | Normalisation: `ticker` should be compared in upper case. `doc_type` input is free text from the LLM ("10k", "annual") and must be mapped to the `DocumentType` enum or rejected. A bad cast to the Postgres enum raises `DataError`, which today would surface as a tool error |
| schema `14-18` | `top_k` 1–20, `ticker: str\|None`, `doc_type: str\|None`, `fiscal_year: int\|None`, `doc_ids` ≤ 10 | `doc_type` should become `DocumentType \| None` (or a `Literal`) so a bad value fails validation, not SQL | Changing the type changes the tool's JSON schema. The tool-selector and planner prompts do not mention these fields (`tool_selector.py:33`, `planner.py:20`); decide whether Phase 1 advertises them |

### A3. `backend/app/models/document.py` and the Alembic chain

| Lines | Current | Phase 1 change | Risk |
|---|---|---|---|
| `30-66` | `Document.ticker` (`52`), `doc_type` enum (`48-51`, `create_type=False`), `filing_date` (`53`). No fiscal year | Source for the promoted columns | `fiscal_year` has no source (F-P1-08). Uploads through `documents.py:66-77` usually carry no `ticker`; `document_finder.py:287-288` and `seed_corpus.py:527-533` do |
| `69-102` | `DocumentChunk`: `conversation_id` indexed (`83-88`); `content_tsv` Computed, persisted, deferred (`91-96`); `embedding Vector(1536)` (`97`); JSONB `metadata` (`98`) | New nullable columns `ticker`, `doc_type` (same enum, `create_type=False`) and the fiscal-year field, plus indexes | Tests build the schema with `create_all` (`tests/conftest.py:36-58`), so they will **never exercise the migration or its backfill** (F22 extended) |
| `alembic/versions` | Chain: `0001 → 0002 → 0003 → 0004 → 1cfb79155de6 → 0006 → 0007 → 0008 → 0009 → 0010 → 0011` (head). There is no `0005`. `0011` adds `content_tsv` and its GIN index; `0007` adds HNSW `m=16, ef_construction=64` with `CONCURRENTLY` in an `autocommit_block` | New `0012` with `down_revision = "0011"`: add columns, backfill with `UPDATE document_chunks c SET … FROM documents d WHERE d.id = c.document_id`, add indexes | (a) The backfill is one large `UPDATE`; on production chunk counts, batch it or accept the lock time. (b) Building indexes `CONCURRENTLY` needs the `autocommit_block` pattern from `0007:64-70`. (c) Ingestion (`app/tasks/ingestion.py:303-317`) must write the new columns, or every new chunk has NULL filter columns and filtered retrieval returns nothing for new uploads (the same failure as F6). `ingestion.py` is not on the Phase 1 file list but has to change. (d) Editing `Document.ticker` later (if any path does) leaves the chunk copies stale |
| `evals/seed_corpus.py:258-293` | `schema_problems` checks only `content_tsv` and the HNSW index | Must also check the new columns | If the eval database is not migrated, the new ORM columns make every `select(DocumentChunk)` fail with `UndefinedColumn`. `run_retrieval` then retries three times per question and records an error for every question instead of exiting 2 with "run `alembic upgrade head`" (F-P1-10) |

### A4. `backend/app/schemas/document.py`

| Lines | Current | Phase 1 change | Risk |
|---|---|---|---|
| `39-46` | `ChunkResult{chunk_id, document_id, similarity_score: float, content, metadata, document_filename=None, document_type=None}` | Add score fields (for example `dense_score`, `fts_score`, `rrf_score`, `rerank_score`) | They must have defaults. `ChunkResult(...)` is built with only `similarity_score` in `tests/tools/test_document_retrieval.py:21-27`, `tests/evals/test_run_answers.py:433` and `tests/evals/test_check_results.py:28`. `ChunkResult` is also the `/api/documents/retrieve-debug` response model (`:49-50`, `documents.py:236-243`), so new fields reach the API |
| `33-36` | `RetrieveDebugRequest.top_k` 1–20 | — | Fine under the 50 cap |
| — | Downstream readers of `similarity_score`: `executor.py:223` (becomes `ChunkDict.score`), `chat.py:61-71` (mean of scores, documented as cosine in [0, 1]), stored in `messages.relevance_score`, shown by `MessageBubble.tsx:44-46,61-62` | Decide what `similarity_score` holds after Phase 1 | See F-P1-05 |

### A5. `backend/app/config.py`

| Lines | Current | Phase 1 change | Risk |
|---|---|---|---|
| `31` | `HYBRID_SEARCH_ALPHA: float = 0.7` | Not used by RRF | Do **not** delete it until `common.py:179-186`, `check_results.py:27-33` and `tests/evals/test_common.py:338,383` are updated in the same commit. `getattr(settings, "HYBRID_SEARCH_ALPHA")` would raise and crash every eval run at `config_snapshot` |
| `32-35` | `RERANK_ENABLED: bool = False`, with a comment about the 1 GB container OOM | New settings: provider, model, API key(s), timeout, `RRF_K` (60), stage limits (100/100/50), `ef_search`, score floor | Every new setting that changes ranking belongs in `RECORDED_SETTINGS` and `check_results.CONFIG_KEYS`. Every new secret belongs in `SECRET_SETTINGS` |
| `44` | `.env` resolved relative to the working directory | — | Note only (audit F24) |

### A6. `backend/pyproject.toml` and images

| Lines | Current | Phase 1 change | Risk |
|---|---|---|---|
| `39` | `"sentence-transformers>=2.7.0"`, unbounded, in the main dependencies (pulls in torch) | Move to `[project.optional-dependencies]` (for example a `rerank-local` extra next to `dev` at `42-47`) | (a) `backend/Dockerfile:6` and the root `Dockerfile:6` both run `pip install .`, so production loses the local reranker; correct for the 1 GB container, but `RERANK_ENABLED=True` with the local provider then falls back silently (F-P1-09). (b) Any dev or eval venv that wants the bake-off's local candidate needs `pip install .[rerank-local]`. Record that in the plan's 0a-2-style setup step. (c) Hosted provider SDKs (if any) should be pinned exactly; A15 already lists unbounded dependencies as a source of breakage. (d) The repo-root `requirements.txt` does not list `sentence-transformers` (A16 O2 left it untouched), so nothing to change there |

---

## B. Eval-harness compatibility contract (what Phase 1 must keep)

| Contract | Where it is read | What breaks if Phase 1 changes it |
|---|---|---|
| `retrieve(db, user_id, conversation_id, query, *, top_k, doc_ids, return_trace)`; returns a list, or `(list, RetrievalTrace)` when `return_trace=True` | `run_retrieval.py:122-149` | Positional order or the tuple shape. The tests at `test_run_retrieval.py:169-175,243,271-272` wrap `retrieve` and inspect its kwargs |
| `RetrievalTrace.vector`, `.fts`, `.merged` (each item has `.chunk_id`), `.candidate_k` | `run_retrieval.py:192-202` | Renamed lists break `stage_coverage`. A changed meaning of `candidate_k` breaks `ann_truncated` |
| `ChunkResult.chunk_id`, `.document_id`, `.similarity_score` | `run_retrieval.py:158-171` (`returned[*].score`); `run_answers.py:267-272` (via `ChunkDict.score`) | `check_results` does not range-check `returned[*].score` (`check_results.py:149-150` checks only the keys), so an RRF or logit score passes validation silently and the baseline-vs-P1 `score` columns are not comparable |
| `_RERANK_CANDIDATE_MULTIPLIER` | `common.py:301`; `tests/evals/test_common.py:417-420` (asserts `LIMIT` 15 and 150) | `ImportError` at the EXPLAIN step of every run. Even if the constant is kept, the EXPLAIN statement no longer matches the v2 dense query (`LIMIT 100` plus new filters) — the drift risk the spec flagged at `rag-eval-harness.md:811` |
| `settings.HYBRID_SEARCH_ALPHA`, `settings.RERANK_ENABLED` | `common.py:179-186,374`; `check_results.py:29`; `test_common.py:338,383-384` | `AttributeError` in `config_snapshot`; `check_results` rejects a file without the keys |
| EXPLAIN keys `top_k_5`, `top_k_50`, `uses_hnsw` | `common.py:205-206,387-393`; `check_results.py:35` | Under v2 the dense `LIMIT` no longer depends on `top_k`, so the two plans become identical. Keep the keys (check_results needs them), but the v2 statement should use `LIMIT 100` and the new filters |
| `hnsw_ef_search` from `SHOW` in the snapshot session | `common.py:394` | A `SET LOCAL` inside `retrieve` is not visible there. Record the value `retrieve` actually uses (from settings) as well |
| Unanswerable questions are skipped | `run_retrieval.py:360-361`; test `test_unanswerable_never_sent_to_retrieve` (`test_run_retrieval.py:236`) | Floor calibration needs them (F-P1-07). Add a separate mode or script; do not change the golden-mode contract or that test |
| Replay mode re-runs captured queries with `doc_ids` only and does **not** re-apply `ticker`/`doc_type`/`fiscal_year` | `run_retrieval.py:459-491` (docstring cites F6) | Once filters work (Phase 1), replay under-represents filtered production calls. `run_answers` already captures `filters` per query (`run_answers.py:49,242-255`), so replay can pass them through once `retrieve` takes them |
| No CLI flag selects the retrieval variant | `run_retrieval.py:594-603` | Bake-off runs can only be switched through `.env`/environment. That works, because settings are snapshotted, but each run must be a separate process, and the result file name (`results_path`, keyed by kind, time and SHA) does not show the variant |
| Golden quotes match chunk text | `run_retrieval.py:100-107` | Phase 1 does not change chunk text, so no reseed is needed for content. If the migration backfills the new columns, `verify_manifest` (`common.py:111-170`) still passes, because it checks counts only |
| One call per k: `top_k=5` for headline, `top_k=50` for diagnostics | `run_retrieval.py:372-381` | Still correct under v2, and with a fixed pool, `top_k=50[:5]` equals `top_k=5` when the reranker is disabled. With a reranker the two calls cost 2× vendor requests per question; keep both, as hosted rerankers are not guaranteed to be deterministic |

---

## C. Test coverage gaps

| Area | Existing tests | Gap for Phase 1 |
|---|---|---|
| Filter keys (F6/F7) | `tests/tools/test_document_retrieval.py:15-27,55-64` builds chunks with a `"ticker"` metadata key, so it passes although production never matches | Needs a DB-backed test: a real `Document` with `ticker`/`doc_type`/`filing_date` → ingestion-shaped chunks → `retrieve(..., ticker=…)` returns them. Delete or rewrite the mock-only ticker test |
| Migration and backfill | None; tests use `create_all` (`tests/conftest.py:36-58`) | An `alembic upgrade head` / `downgrade -1` check against a scratch database, and a backfill check on a chunk inserted before the migration. At minimum, a manual verification step in the plan |
| Ingestion writes the new columns | `tests/test_ingestion_task.py` does not assert `chunk_metadata` or any per-chunk column | Assert the promoted columns on new chunks |
| RRF arithmetic and ties | `test_trace_fts_match` asserts the **alpha** formula (`test_retrieval_tracing.py:279-281`) | Replace with an RRF assertion; add a deterministic-tie test (one dense-only and one FTS-only chunk at the same rank, stable order across repeated calls) |
| FTS OR semantics | `test_parity_fts_match` / `_no_match` use one-word queries ("revenue", "zzqx") | Add a multi-term question where only some terms appear in the chunk (the A22 failure). AND returns 0 rows; v2 must return the chunk |
| Parallel stages | — | A test that the injected `db` is the only session used (no `AsyncSessionFactory` inside `retrieve`), so tests cannot hit the dev database |
| HNSW / `ef_search` | No index exists in the test schema (audit F22); the EXPLAIN check runs only in eval runs | Needs a seeded-DB check: `config.explain.uses_hnsw`, plus a `trace.vector` length of 100 on the golden corpus (`ann_truncated_count == 0`) |
| Reranker providers | `test_rerank_modes` monkeypatches `_rerank_sync` (`test_retrieval_tracing.py:342-361`); no test imports `sentence_transformers` | Per-provider contract tests with the HTTP layer mocked: timeout → `fallback`, bad key → `fallback` and redacted error, scores kept on `ChunkResult`, no document text in span outputs. A test that `RERANK_ENABLED=True` without the extra installed logs a clear warning |
| Span shape | Five children asserted (`test_retrieval_tracing.py:412`) | Update deliberately if an `rrf` or provider span is added |
| Eval contract | `test_vector_statement_mirrors_retrieval_limit` (`test_common.py:417-420`) | Update to the v2 statement; add a test that every new ranking setting appears in `RECORDED_SETTINGS` and `CONFIG_KEYS` |
| `relevance_score` | None found for `chat.py:61-71` | A unit test that fixes its range under the chosen `similarity_score` definition |
| Known failures | `tests/known_failures.txt` has no entries in the retrieval test files | Good starting point: retrieval tests are green at baseline, so any failure after Phase 1 is a regression |

---

## Findings

| ID | Severity | Location | Finding | Consequence / recommendation |
|---|---|---|---|---|
| F-P1-01 | blocker | `retrieval.py:244-254,351,411`; `tools/document_retrieval.py:24`; `test_retrieval_service.py:23-35` | `retrieve` gets one `AsyncSession`. Two concurrent `execute` calls on it fail; a second session made inside would bypass the session the tests inject | Run dense and FTS as one statement (two CTEs, plus RRF in SQL or in Python on the joined rows). Decide how to keep the "FTS fails → dense only" fallback (retry without the FTS CTE) |
| F-P1-02 | blocker | `evals/common.py:179-186,301,374`; `check_results.py:27-35`; `tests/evals/test_common.py:338,383-384,417-420` | The harness imports `_RERANK_CANDIDATE_MULTIPLIER` and reads `HYBRID_SEARCH_ALPHA` by name, and the EXPLAIN copy mirrors the v1 dense query | Removing either name crashes every eval run before any question. Update `vector_statement`, `RECORDED_SETTINGS`, `CONFIG_KEYS` and the tests in the same commit as retrieval v2, or keep the names as deprecated |
| F-P1-03 | blocker (eval validity) | `retrieval.py:348,456,465,586` | No tie-breaker in either `ORDER BY`; merge iterates over a `set`. RRF creates exact ties by construction | Non-reproducible top-k membership turns baseline-vs-P1 deltas into noise. Break ties on (score desc, then a stable key such as `chunk_id`) in both SQL stages and in the fusion step |
| F-P1-04 | design input | `run_retrieval.py:201`; `retrieval.py:56,330` | `ann_truncated = len(vector) < candidate_k and conversation_chunks >= candidate_k`, with `candidate_k = top_k*3` | Under v2, `RetrievalTrace` needs the dense stage limit (100) under a field `ann_truncated` can use. Keep `candidate_k` meaning "dense limit", or add `dense_limit` and update `score_k50` |
| F-P1-05 | design input | `schemas/document.py:42`; `executor.py:223`; `api/v1/chat.py:61-71`; `frontend/components/chat/MessageBubble.tsx:44-46` | `similarity_score` is shown to users as a percentage and stored as `messages.relevance_score` | Pick one meaning: keep the cosine in `similarity_score` and add `rrf_score`/`rerank_score` as optional fields, or change `relevance_score` and the badge in the same phase. RRF values (≤ 0.033) show as "3%"; cross-encoder logits can be negative |
| F-P1-06 | design input | `retrieval.py:570-571`; plan A22 | AND semantics empty FTS for 3 of 4 smoke questions; `ts_rank_cd` has no IDF, so plain OR ranks chunks by common words | Evaluate (a) OR with stop-word and domain-stop-word removal, (b) a minimum-should-match approach, (c) OR with `ts_rank_cd` normalisation. Gate on `fts_stage_coverage` and `merged_stage_coverage` against the Phase 0 baseline |
| F-P1-07 | design input | `run_retrieval.py:154-172,360-361`; `retrieval.py:195-196` | The harness skips unanswerable questions and keeps only the final score; `_rerank_sync` throws away reranker scores | Floor calibration needs per-chunk rerank scores for both answerable and unanswerable questions, per provider and model. Add a calibration mode or script; keep the golden-mode contract |
| F-P1-08 | design input | `models/document.py:52-53`; `schemas/tools/document_retrieval.py:17` | There is no fiscal-year source. `filing_date.year` is not the fiscal year for off-calendar filers or for 10-Qs | Either store `fiscal_year` on `Document` (from EDGAR `fy`/report period, set by `document_finder` and the seed) or drop the `fiscal_year` filter in Phase 1. Do not derive it from `filing_date` |
| F-P1-09 | design input | `pyproject.toml:39`; `backend/Dockerfile:6`; `retrieval.py:174-181` | After the extra move, the local reranker import fails in the image; the latched failure makes every call `fallback` with a single warning | Log a clear startup warning (or refuse to start) when `RERANK_ENABLED` names a provider that cannot load. The bake-off venv must install the extra |
| F-P1-10 | design input | `evals/seed_corpus.py:258-293`; `common.py:111-170` | `schema_problems` checks only `content_tsv` and HNSW | Add the new columns to the at-head check so an unmigrated eval database exits 2 with "run `alembic upgrade head`" instead of producing an all-errors run |
| F-P1-11 | design input | `alembic/versions/0011_hybrid_search_tsvector.py:11-12`; `app/tasks/ingestion.py:303-317`; `tests/conftest.py:36-58` | `0012` must chain on `0011`; ingestion must write the promoted columns; tests never run migrations | Without the ingestion change every new upload has NULL filter columns (F6 again, for new data only). Add a migration check step to the plan |
| F-P1-12 | design input | `alembic/versions/0007_hnsw_index.py:64-70`; `common.py:394` | `ef_search` default 40 < dense limit 100; filters are applied after the index scan | Set `hnsw.ef_search` per transaction (≥ the dense limit) or use pgvector iterative scans, and record the value used in the config snapshot |
| F-P1-13 | design input | `common.py:179-200`; `retrieval.py:611,617` | A hosted reranker needs a key, a timeout and an egress decision; the snapshot records only `RERANK_ENABLED`; `reranker_applied` logs a query preview | Add provider, model and timeout to `RECORDED_SETTINGS`/`CONFIG_KEYS` and the key to `SECRET_SETTINGS`. Get sign-off on sending user document text to the vendor. Drop or redact `query_preview` |
| F-P1-14 | design input | `tools/document_retrieval.py:19-22,53-65`; `schemas/tools/document_retrieval.py:16` | `fetch_k = top_k*4` can reach 80 > RRF pool 50; `doc_type` is a free string | Remove the over-fetch when filters move to SQL. Type `doc_type` as `DocumentType` and upper-case `ticker` |
| F-P1-15 | note | `run_retrieval.py:459-491`; `run_answers.py:242-255` | Replay mode does not re-apply `ticker`/`doc_type`/`fiscal_year` (correct while F6 stands) | Once filters work, pass captured `filters` through in replay so replay matches production |
| F-P1-16 | note | `tests/tools/test_document_retrieval.py:15-27,55-64` | F7: the ticker test fakes the metadata key | Replace with a DB-backed filter test (section C) |
| F-P1-17 | note | `retrieval.py:76,319`; `common.py:175` | The embedding model name is in three places | Use one constant |
| F-P1-18 | note | `test_retrieval_tracing.py:279-281,412` | Tests pin the alpha formula and exactly five child spans | Planned test updates, not regressions; list them in the Phase 1 plan so they are not mistaken for breakage |
| F-P1-19 | note | `docs/specs/hybrid-search.md`; `README.md:377`; `docs/ARCHITECTURE.md:25,311,386` | The docs describe the alpha hybrid formula, a 3× pool and the local cross-encoder | Update them with Phase 1, or mark them superseded |
| F-P1-20 | note | `retrieval.py:570` | `websearch_to_tsquery` reads a literal `or` and ` -term` as operators | LLM-written queries can trigger them by accident. Whatever Phase 1 uses to build the tsquery should handle these words as plain text |

---

## Open questions

1. **Build-phases plan.** It was not found in this worktree. Do the Phase 1 sections there already settle what `similarity_score` holds (F-P1-05), the fiscal-year source (F-P1-08), or SQL-side vs Python-side RRF (F-P1-01)?
2. **Baseline first.** Phase 1's acceptance depends on the Wave 5 golden baseline from the other session. Is the gate "no regression in hit@5/MRR@5 and an increase in `fts_stage_coverage`", or something else?
3. **`RetrievalTrace` schema.** Add RRF fields and keep `MergedCandidate`'s v1 fields as `None`, or bump `run_retrieval.SCHEMA_VERSION` and update `check_results` together?
4. **Bake-off candidates and egress.** Which hosted vendors are in scope, and has sending user-uploaded document text to them been approved? Is the local cross-encoder still a candidate, given the 1 GB container?
5. **Floor calibration output.** What does the floor drive: an empty `chunks` list (feeding abstention, audit F14), a flag on the tool output, or only a metric?
