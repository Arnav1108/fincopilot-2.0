# Spec: Retrieval v2 (RAG v2 Phase 1)

- **Status:** reviewed 2026-12-10; the review answers R1–R11 are applied below and no questions remain open. Amended 2026-12-10 for the no-live-calls policy (D12): config flags for every behaviour change, a code exit gate, and a Deferred measurements section. Branch `rag/p1-retrieval`.
- **Inputs:** `docs/audits/rag-p1-retrieval.md` (findings F-P1-01 to F-P1-20), the Phase 1 decisions recorded below (D1–D11), `docs/specs/rag-eval-harness.md` and plan amendments A15–A22, `docs/audits/rag-p0-eval.md`.
- **Baseline numbers:** measured in the final measurement session as rung M1 (`FUSION=linear`, `FTS_MODE=and`, `RERANK_PROVIDER=passthrough`; see Deferred measurements). Phase 0's `docs/evals/baseline.md`, if filled in, is a cross-check only.
  - Phase 0 cross-check values (from `docs/evals/baseline.md` at commit `9fa94fd`; runs on SHA `409b11bd5a0540a08997fbc54c3ed11bdd9b3f77`; golden v1, 52 answerable):
    - Hit@5 0.558, MRR@5 0.485, nDCG@5 0.504, evidence_coverage@5 0.625;
    - pool Recall@50 0.875, vector coverage@50 0.962, FTS coverage@50 0.279, merged coverage@50 0.962;
    - run-to-run |Δ| 0.000;
    - `hnsw_ef_search` 40, `explain.uses_hnsw` false, pgvector 0.8.2, `ann_truncated_count` 0;
    - **nDCG@10: not measured in Phase 0.**

## Goal
Give users of the document Q&A agent better-grounded answers. One fused dense + full-text candidate pool feeds a hosted reranker. Filters run in SQL. Every behaviour change ships behind a config flag, so one final measurement session, held after all phases' code is complete, can measure each change on the golden set against the Phase 0 behaviour and choose production settings (D12).

## Background
`RetrievalService.retrieve()` (`backend/app/services/retrieval.py`) runs a dense pgvector query and then a separate FTS query on the same session. Each fetches `3 × top_k` candidates. The two sets are mixed with `alpha·cosine + (1-alpha)·minmax(ts_rank_cd)`, and the result optionally goes to a local cross-encoder that is disabled in production (`RERANK_ENABLED=False`, because torch OOMs the 1 GB container). Phase 0 built an eval harness (`backend/evals/`) that measures this pipeline and reads its internals through `return_trace=True` / `RetrievalTrace`.

Limitations that motivate Phase 1 (audit IDs in brackets):
- **The candidate pool depends on `top_k`.** Min-max normalisation and missing-side zeros make `top_k=50`[:5] differ from `top_k=5` (P0 F3).
- **FTS finds nothing for natural-language questions.** `websearch_to_tsquery` ANDs every term, so FTS returned 0 rows for 3 of 4 answerable smoke questions (plan A22) [F-P1-06].
- **Filters never match.** `_apply_filters` reads `ticker`/`fiscal_year` metadata keys that no code writes. A ticker or fiscal-year filter returns zero chunks, and a mock-only test hides this (P0 F6/F7) [F-P1-14, F-P1-16].
- **Ranking is not reproducible.** There are no tie-breakers, and the merge iterates over a `set` [F-P1-03].
- **There is no production reranker.** `sentence-transformers` → torch is an unconditional dependency for a disabled feature [F-P1-09].
- **There is no score floor or calibration path.** Reranker scores are thrown away, and the harness never retrieves for unanswerable questions [F-P1-07].
- **HNSW returns at most about 40 rows.** `ef_search` defaults to 40 and filters apply after the index scan, so larger dense pools are truncated (P0 F4) [F-P1-12].

Prior decisions that constrain this design:
- **D1.** Dense, FTS and RRF run in **one SQL statement** (CTEs, a rank per leg, fused in SQL) on the **injected session**. No second session, no `asyncio.gather` [F-P1-01].
- **D2.** Any step that changes retrieval updates `backend/evals/` and its tests **in the same commit**. `python -m evals.run_retrieval --smoke` must pass after every step [F-P1-02]. Under D12 it runs offline, with fake embedding and rerank clients (requirement 2).
- **D3.** `chunk_id` is the final tie-breaker in every ranking ORDER BY and every Python sort [F-P1-03]. R2 records the one place SQL cannot do this.
- **D4.** `similarity_score` stays the cosine similarity, because it feeds the user-facing relevance badge (`chat.py:61-71`, `MessageBubble.tsx:44-46`). New optional fields: `rrf_rank`, `rrf_score`, `rerank_score` [F-P1-05].
- **D5.** FTS uses an OR query over content terms, after a domain stoplist (company names/tickers, "fiscal", "company", years, form names). It is judged by `fts_stage_coverage` and Hit@5. A BM25 extension is a stretch goal only [F-P1-06].
- **D6.** HNSW: `SET LOCAL hnsw.ef_search` ≥ the dense candidate count, with iterative scan on. Both are recorded in the config snapshot [F-P1-12].
- **D7.** Only `ticker` and `form_type` are promoted to `document_chunks` (migration, backfill, and ingestion writes them). The `fiscal_year` filter is dropped from SQL in Phase 1 (logged) and deferred to Phase 2. This fixes F6/F7, including the mock-only test. Phase 1 adds an Alembic upgrade/downgrade round-trip test on a scratch database [F-P1-08, F-P1-10, F-P1-11].
- **D8.** `run_retrieval --include-unanswerable` is a diagnostic mode. Rerank scores are kept in `RetrievalTrace` for floor calibration [F-P1-07].
- **D9.** Hosted vendors are allowed if their terms exclude training on our data. Provider and model go in the config snapshot, the vendor key goes in the redaction list, and a privacy-policy note is added [F-P1-13].
- **D10.** `RERANK_PROVIDER=local` without the package installed makes startup fail with a clear error [F-P1-09].
- **D11.** Phase 1 step 0 pays down test debt: stale tests (listed in `known_failures.txt`) in files Phase 1 touches.
- **D12 (policy, 2026-12-10).** No live OpenAI or rerank-vendor call is made until the code of all RAG v2 phases is complete. One final measurement session then runs every measurement. Consequences:
  - Every behaviour change ships behind a config flag (`FUSION=rrf|linear`, `FTS_MODE=and|or`, `RERANK_PROVIDER` including `passthrough`), so the final session can run the ablation ladder by flags alone.
  - The defaults reproduce Phase 0 ranking (requirement 5).
  - The Phase 1 exit gate is a code gate (requirements 105–108).
  - All eval runs, the S4 keep/revert decision, the bake-off, floor calibration, and the quality and latency gates move to Deferred measurements (M1–M11).

Answers to the audit's open questions:

| Audit question | Resolution |
|---|---|
| 1. Build-phases plan not found | This spec is the source of truth for Phase 1. D4 settles what `similarity_score` holds; D7 settles fiscal year (deferred); D1 settles SQL-side fusion |
| 2. Baseline first, and the gate | S1 adds nDCG@10 to the harness. The baseline is the flag rung `FUSION=linear`, `FTS_MODE=and`, `RERANK_PROVIDER=passthrough`, measured in the final session (M1, D12). Phase 1's exit gate is the code gate (requirements 105–108); the quality gate is M6 |
| 3. `RetrievalTrace` schema | Redefined for v2 (requirements 75–77). The harness bumps `SCHEMA_VERSION` whenever its required keys change, and `check_results` validates each version against its own key set (requirement 89) |
| 4. Vendors and data egress | D9: hosted vendors with no-training terms are allowed. The candidates are listed in Deferred measurements M4 |
| 5. What the floor drives | D8 plus requirements 30–33: the floor trims the reranked list down to no fewer than `RERANK_MIN` chunks. It does not empty the result. Abstention is Phase 3 (R5) |

Spec review answers (2026-12-10). These close every open question of the draft:

| # | Question | Decision |
|---|---|---|
| R1 | Company-name stopping | Accepted: the conversation's tickers plus the generic stoplist only. No company-name source is added in Phase 1 |
| R2 | Tie-break at the HNSW index scan | Accepted: ties exactly at dense rank 100 may vary. The eval corpus is small enough that the dense search is an exact scan (`uses_hnsw=false`), so eval runs are not affected |
| R3 | Quality gate | Confirmed: the worst of 3 v2 golden runs beats the best of 3 baseline runs on `ndcg@10`. The baseline @10 values come from rung M1. Both run in the final measurement session (M6, D12) |
| R4 | Rerank timeout | 1.5 s is a **total** deadline for the rerank step. A retry happens only if time remains (requirements 19–21) |
| R5 | Floor and abstention | The floor only trims the reranked list. Abstention is Phase 3 |
| R6 | Latency measurement | The latency gate is p95 of retrieval+rerank (excluding embedding) in the eval environment, measured in the final session (M7, D12). Production latency is confirmed from LangSmith after the switch-over (R10) |
| R7 | Bake-off candidates | Cohere Rerank 5 Fast; Voyage rerank-3 and rerank-3-lite; Voyage rerank-2.5-lite as the cheap fallback; passthrough as the control; the local cross-encoder as an offline comparison point. Exact model ids are verified against vendor docs at implementation (requirement 16); the bake-off runs in the final session (M4, D12) |
| R8 | `CREATEDB` for the migration test | Assumed available on the local test server. If it is not, a recorded manual run is the S2 gate |
| R9 | pgvector version | Detected at startup. `hnsw.iterative_scan` is set only on pgvector ≥ 0.8.0; otherwise a warning is logged. Railway's version is checked before the switch-over |
| R10 | Production switch-over | After the final measurement session (D12), Arnav sets the chosen flags on Railway. A one-day canary watches the LangSmith fallback rate and latency. Rollback is `RERANK_PROVIDER=passthrough` (requirements 115–117) |
| R11 | Tool `top_k` above `RERANK_MAX` | The tool clamps `top_k` to 10 and logs a warning, instead of rejecting it (requirement 60a; amended 2026-12-10) |

---

## Scope

### In scope
- **Step 0, test debt (D11).** The 12 `known_failures.txt` entries in `tests/test_ingestion_task.py` (4) and `tests/test_documents_api.py` (8). Phase 1 changes ingestion and the retrieve-debug response model, so both files are touched.
- **Harness nDCG@10.** A `top_k=10` call per question. The baseline runs are deferred (M1).
- **Offline mode and network guard (D12).** `run_retrieval --offline` with a fake embedder and fake rerank transport (`evals/fakes.py`), and a test-suite guard that refuses outbound connections.
- **Migration `0012`.** Adds `document_chunks.ticker` and `document_chunks.form_type`, a backfill from `documents`, and a composite index. The ORM model and ingestion write both columns.
- **Alembic round-trip test** on a scratch database.
- **Retrieval v2.** A prelude statement (HNSW settings, conversation tickers), then one search statement: dense top 100 and FTS top 100, RRF k=60, top 50 (`RERANK_CANDIDATES`), cosine for every candidate, `chunk_id` tie-breaks, filters (`doc_ids`, `ticker`, `form_type`) in both legs. Fusion is a flag: `FUSION=rrf` (as above) or `FUSION=linear` (Phase 0's alpha fusion and pool sizes, in the same statement; the default).
- **FTS v2.** OR over content terms after a domain stoplist, built from sanitised terms in Python and passed as a bind parameter. Behind `FTS_MODE=or`; `FTS_MODE=and` keeps Phase 0's `websearch_to_tsquery` (the default).
- **Reranker package `app/services/rerankers/`.** A base protocol; `passthrough`, `voyage` and `cohere` providers; a `local` cross-encoder that is test-only and needs the optional extra. Each rerank step has a 1.5 s total deadline, at most one retry with jitter if time remains, and a per-process circuit breaker (5 failures in 60 s opens it for 60 s).
- **Settings.** `RERANK_PROVIDER`, `RERANK_MODEL`, `RERANK_CANDIDATES=50`, `RERANK_MAX=10`, `RERANK_MIN=3`, `RERANK_FLOOR`, `RERANK_TIMEOUT_S=1.5`, `VOYAGE_API_KEY`, `COHERE_API_KEY`, `FUSION`, `FTS_MODE`. `HYBRID_SEARCH_ALPHA` stays (used by `FUSION=linear`). `RERANK_ENABLED` is removed; `RERANK_PROVIDER=local` replaces it.
- **Startup validation** of the reranker configuration, in the FastAPI lifespan and the eval runners.
- **`ChunkResult`** gains `rrf_rank`, `rrf_score` and `rerank_score`. `RetrievalTrace` v2 carries per-leg ranks, rerank scores, the rerank mode and error, and floor effects.
- **Tool filter passthrough.** `document_retrieval` passes `ticker` and `doc_type` to `retrieve()`. `fiscal_year` is ignored and logged. `_apply_filters` and the over-fetch are removed. A tool `top_k` above 10 is clamped to 10 with a warning (R11).
- **`sentence-transformers`** moves to the optional extra `rerank-local`.
- **Eval harness updates in the same commits:** EXPLAIN statement, config snapshot keys, secret list, `check_results` per schema version, seed schema check, replay filter passthrough, `--include-unanswerable`, `evals/calibrate_floor.py`.
- **Bake-off and calibration tooling** (`--include-unanswerable`, `evals/calibrate_floor.py`), tested on fixture files. The bake-off and calibration runs are deferred (M4, M5).
- **Mocked end-to-end test** of dense + FTS + fusion + rerank + fallback through `run_retrieval`, with fake embedding and vendor clients (requirement 108a).
- **Code exit gate** (requirements 105–108), recorded in `docs/evals/phase1-exit.md` together with the Deferred measurements still to run.
- **Production switch-over runbook** (R10), in `docs/evals/phase1-exit.md`: the pre-switch pgvector check, the one-day LangSmith canary and the rollback. It runs after the final measurement session.
- **Documentation:** `docs/specs/hybrid-search.md` marked superseded; README and `docs/ARCHITECTURE.md` retrieval sections updated; privacy note `docs/privacy/data-processors.md`.

### Out of scope
- **Any live OpenAI or rerank-vendor call during Phase 1** (D12). Golden and smoke runs with real embeddings, the FTS keep/revert decision, the bake-off, floor calibration, the quality and latency gates and the UI chat check all move to the final measurement session (Deferred measurements).
- **Seeding any database with live embeddings during Phase 1** (D12).
- **`fiscal_year` filtering**, and any fiscal-year column. The field stays on the tool input; it is ignored and logged. Deferred to Phase 2.
- **Company-name stopping from document metadata.** No company-name column exists; Phase 1 uses tickers plus the generic stoplist (R1).
- **BM25 or other ranking extensions** (`pg_search`, `pg_bm25`, ParadeDB). Stretch only; not part of any Phase 1 gate.
- **Abstention driven by the score floor.** Phase 1 never returns fewer than `RERANK_MIN` chunks when at least that many candidates exist. Abstention behaviour belongs to Phase 3 (R5, P0 F14).
- **Parser and HTML duplication fixes** (P0 F5, Phase 2) and the router prompt (Phase 3). Phase 1 does not change chunk text, so golden quotes and the seeded corpus stay valid without a reseed.
- **Switching production over as part of the Phase 1 gate.** Phase 1 ships with `RERANK_PROVIDER=passthrough` as the default. Turning on the chosen vendor in Railway is a separate, manual step after the final measurement session, following the runbook in requirements 115–117 (R10).
- **Agent changes.** No changes to the planner, tool-selector prompts, executor, synthesizer or `reranked_chunks` stub. The planner and tool-selector prompts do not start advertising `ticker`/`doc_type`.
- **Frontend changes.** The relevance badge keeps its cosine meaning (D4).
- **The `known_failures.txt` entries in other files** (`test_agent_stream.py`, `test_document_status_stream.py`, `test_memories_api.py`, `tests/tools/test_document_finder.py`, `tests/tools/test_sec_filing.py`).
- **A lock file** (A15, Phase 5) and the LangSmith `read_run`/`list_runs` migration (A15 follow-ups).
- **Embedding model or chunking changes.**

---

## User flow

The flows below show the target configuration (`FUSION=rrf`, `FTS_MODE=or`, a hosted `RERANK_PROVIDER`). With the defaults (`linear`, `and`, `passthrough`), retrieval ranks as in Phase 0 (requirement 5).

### Happy path: analyst question over ingested filings
1. The user asks "How much did Apple spend on research and development in fiscal 2026?" in a conversation holding several 10-K/10-Q filings.
2. The agent plans a `document_retrieval` step. The tool calls `retrieve(db, user_id, conversation_id, query, top_k=5, doc_ids=None, ticker=None, form_type=None)`.
3. The service embeds the query (`text-embedding-3-small`).
4. **Prelude statement:** set `hnsw.ef_search=100` and the iterative scan for this transaction, and read the conversation's distinct tickers.
5. **FTS terms (Python):** tokenise, drop the stoplist (`apple`, `aapl`, `fiscal`, `2026`, …), keep `spend`, `research`, `development`. Build `spend | research | development`.
6. **Search statement:** the dense leg returns up to 100 chunks by cosine distance. The FTS leg returns up to 100 chunks matching any term, by `ts_rank_cd`. A full outer join sums `1/(60+rank)` per leg; the result is ordered by `(rrf_score DESC, chunk_id)` and the top 50 are kept. Cosine is computed for all 50.
7. **Rerank:** the configured provider scores the 50 against the query (plus instruction) and returns the top 10.
8. **Floor:** chunks scoring below `RERANK_FLOOR` are dropped, but the top `RERANK_MIN` (3) are always kept.
9. The tool returns the first `min(top_k, kept)` chunks. Each carries `similarity_score` (cosine), `rrf_rank`, `rrf_score` and `rerank_score`.
10. The chat badge shows the mean cosine, as it does today.

### Happy path: filtered question
1. The plan step carries `{"query": "...", "ticker": "aapl", "doc_type": "10k"}`.
2. The tool normalises `ticker` to `AAPL` and `doc_type` to `DocumentType.filing_10k`. Both legs add `ticker = 'AAPL' AND form_type = '10-K'`.
3. Only AAPL 10-K chunks are candidates. With iterative scan on, the HNSW leg keeps scanning until it has up to 100 filtered rows.

### Edge cases
- **Empty conversation, or no row passes the filters:** both legs return 0 rows. The rerank step is skipped (`rerank_mode="skipped_empty"`) and `[]` is returned.
- **All query terms are stopwords (`FTS_MODE=or`):** the FTS leg is disabled for this call (`fts_term_count=0`). Fusion uses the dense ranks only.
- **FTS matches but dense is empty:** this cannot happen while both legs require `embedding IS NOT NULL`. If it ever does, FTS-only candidates still fuse, and cosine is NULL → `similarity_score = 0.0` with a WARNING `retrieval_missing_cosine`.
- **Fewer than 50 fused candidates:** all of them go to the reranker. `top_n = min(RERANK_MAX, len(candidates))`.
- **`top_k` > `RERANK_MAX`** (the debug endpoint allows 20 and the harness diagnostic uses 50; the tool clamps to 10, R11): at most `RERANK_MAX` results are returned, in every mode.
- **The tool receives `top_k` > 10:** it is clamped to 10 and WARNING `top_k_clamped` is logged with the requested value. The call goes ahead. The planner and tool-selector prompts do not mention `top_k`.
- **`top_k` < `RERANK_MIN`:** `top_k` wins; `RERANK_MIN` only limits how much the floor trims.
- **`fiscal_year` given:** ignored. INFO `document_retrieval_filter_ignored` with `filter="fiscal_year"`. Results are unfiltered (today they are empty).
- **Unrecognised `doc_type`** (for example "annual report"): set to None. INFO `document_retrieval_filter_ignored` with `filter="doc_type", reason="unrecognised"`.
- **The rerank step reaches its 1.5 s deadline:** the call in flight is cancelled and there is no retry, because no time remains. Fall back to fused order: `rerank_mode="fallback"`, `rerank_error="timeout"`, `rerank_score=None`, no floor. The breaker records one failure.
- **Vendor returns HTTP 429 or 5xx, or the connection fails:** after 100–300 ms of jitter, one retry if at least 200 ms of the deadline remain, bounded by the time left. If there is no time for a retry, or the retry fails, fall back as above, with `rerank_error` set to `http_429`, `http_5xx`, `connection` or `timeout`.
- **Vendor returns HTTP 4xx other than 429** (bad key, bad request): no retry. Fallback with `rerank_error="http_4xx"`. The breaker records a failure.
- **Response is malformed** (unknown index, duplicate index, non-numeric score, more than `top_n` items): fallback with `rerank_error="invalid_response"`.
- **Circuit open:** the provider is not called. Fused order is used with `rerank_mode="circuit_open"`. After 60 s, one trial call is allowed (half-open). Success closes the breaker; failure reopens it for 60 s.
- **Search statement raises** (DB error): the exception propagates to the caller, as a dense-query failure does today. There is no separate FTS fallback, because FTS is part of the statement. FTS input cannot cause a syntax error: terms are `[a-z0-9]+` and passed as a bind parameter.
- **pgvector older than 0.8.0** (no iterative scan): detected at startup (R9). Only `ef_search` is set. WARNING `hnsw_iterative_scan_unavailable`, logged once per process.
- **Startup with an invalid reranker configuration:** the API refuses to start and the eval runners exit 2, both with the validation message (requirement 25).

---

## Detailed requirements

### A. Delivery order, flags and gates
1. Phase 1 lands as these steps, in order, each as one or more commits on `rag/p1-retrieval`. No step makes a live OpenAI or rerank-vendor call (D12).
   - **S0** test debt.
   - **S1** harness nDCG@10, offline mode (`--offline`, `evals/fakes.py`) and the test-suite network guard.
   - **S2** migration, model and ingestion.
   - **S3** the retrieval v2 search statement with the `FUSION` flag (`linear` default, `rrf`), filters and trace, with `FTS_MODE=and` only.
   - **S4** `FTS_MODE=or` and the stoplist.
   - **S5** reranker package and settings.
   - **S6** the mocked end-to-end test (requirement 108a).
   - **S7** `--include-unanswerable` and `calibrate_floor.py`, tested on fixture files.
   - **S8** code exit gate and docs.
2. After every step from S1 on, two checks must pass. After S0, only the first applies.
   - `python -m pytest -q` shows no failure or error outside `tests/known_failures.txt` (plan A14 rule), with the network guard active (requirement 91e).
   - `python -m evals.run_retrieval --smoke --offline` exits 0 (requirement 91d). It runs against Phase 1's copy of the seeded smoke database (requirement 2a) when one exists. Otherwise it runs inside the mocked end-to-end test's synthetic corpus, through `tests/evals/test_e2e_mocked.py`.

2a. Phase 1 runs migrations and offline smoke runs only against its own database copy, `fincopilot_p1_eval`, made with `pg_dump`/`pg_restore` from the seeded Phase 0 eval database. It never runs them against the database the Phase 0 session uses, and it never seeds with live embeddings (D12).
3. Every commit that changes retrieval behaviour, `RetrievalTrace`, `ChunkResult`, settings recorded by the harness, or the dense SQL also changes `backend/evals/` and `backend/tests/evals/` as needed, in that commit (D2).
4. S0 changes tests only, never app code. Each of the 12 tests is made to pass against the current app code, and its line is removed from `known_failures.txt`. A test that exposes a real app defect is not "fixed" in the test. It stays listed, under the comment `# app defect, see <note>`, with the defect recorded in the S0 commit message.
5. **The defaults reproduce Phase 0.** The defaults are `FUSION=linear`, `FTS_MODE=and` and `RERANK_PROVIDER=passthrough`. With them, `retrieve` returns the same chunk ids in the same order as the Phase 0 code for any `top_k` ≤ `RERANK_MAX`, with these known differences:
   - Ties are broken by `chunk_id` (D3).
   - The HNSW settings apply (D6).
   - FTS errors propagate instead of falling back to dense only (requirement 49).
   - `similarity_score` holds the cosine, not the hybrid score (D4). Order is unaffected.
   - Results are capped at `RERANK_MAX` (requirement 30).

   The parity test `test_linear_and_passthrough_parity_with_v1` pins this.
6. **Every behaviour change is flag-gated.** Each rung of the final session's ablation ladder is reached by settings alone, with no code change or checkout: `FUSION` × `FTS_MODE` × `RERANK_PROVIDER`/`RERANK_MODEL`, plus `RERANK_FLOOR`. The following are correctness fixes, not rungs, and are not flagged: filter passthrough (F6), `chunk_id` tie-breaks (D3), the HNSW settings (D6), the result cap (requirement 30) and the tool clamp (requirement 60a).
7. Every flag value that changes ranking is recorded in the config snapshot (requirement 81), so every result file names its rung.
8. Each step's commit message lists its test counts and its offline smoke result file paths.

### B. Reranker providers (`app/services/rerankers/`)
9. `base.py` defines `RerankDoc(chunk_id: uuid.UUID, text: str)` and `RerankResult(chunk_id: uuid.UUID, score: float)`, plus a `Reranker` protocol with attributes `name: str`, `model: str`, `supports_instruction: bool` and `async def rerank(self, query: str, instruction: str, docs: list[RerankDoc], top_n: int) -> list[RerankResult]`.
10. `rerank` returns at most `top_n` results, sorted by `score` descending and then by `chunk_id` ascending. Every `chunk_id` must come from `docs`, with no duplicates. A violation raises `RerankInvalidResponse`.
11. `base.py` defines the exception types `RerankTimeout`, `RerankHTTPError(status: int)`, `RerankConnectionError` and `RerankInvalidResponse`. Providers raise only these. Every other exception is wrapped as `RerankInvalidResponse`.
12. `base.py` defines `RERANK_INSTRUCTION`, a module constant: `"Given a question about a company's SEC filings, rank passages by whether they contain the facts needed to answer it."` Its SHA-256 is recorded in the config snapshot.
13. `passthrough.py`: `name="passthrough"`. Retrieval never calls it (requirement 34). It exists so `RERANK_PROVIDER=passthrough` resolves to a provider object.
14. `voyage.py`: calls Voyage AI's rerank HTTP API with `httpx.AsyncClient` (the existing pinned `httpx==0.27.2`; no vendor SDK). `supports_instruction` is set per model from Voyage's docs at implementation. When true, the instruction is prepended to the query as `f"{instruction}\n\n{query}"`. No default model: `RERANK_MODEL` is required.
15. `cohere.py`: calls Cohere's rerank HTTP API with `httpx.AsyncClient`. `supports_instruction` is set per model from Cohere's docs at implementation. When false, the instruction is not sent, and that is recorded in the trace. No default model: `RERANK_MODEL` is required.
16. Endpoint URLs, API version, model ids, instruction support, request field names, document truncation flags and response parsing for requirements 14 and 15 are checked against each vendor's current API reference when implemented. They are recorded as module constants with a comment giving the date checked. Any vendor-side per-request size limit that 50 × 800-token chunks would exceed is handled by sending fewer documents and recording `rerank_docs_sent` in the trace.
17. `local.py` (test only): imports `sentence_transformers.CrossEncoder` lazily and runs `predict` under `asyncio.to_thread`. Default model `cross-encoder/ms-marco-MiniLM-L-6-v2`. Scores are mapped to [0, 1] with a logistic sigmoid, so the floor works on the same scale as the hosted providers. `supports_instruction=False`.
18. `registry.py`: `get_reranker(settings) -> Reranker` returns one cached instance per process for the configured provider and model.
19. `client.py` (the resilience wrapper): the whole rerank step, all attempts and the jitter sleep included, has one deadline of `settings.RERANK_TIMEOUT_S` (default 1.5 s) from the moment the wrapper is entered (R4). Each attempt runs under `asyncio.wait_for` with the time remaining until that deadline.
20. After a failed first attempt with `RerankConnectionError`, or `RerankHTTPError` with status 429 or ≥ 500, the wrapper draws a uniform random jitter of 100–300 ms. It makes exactly one more attempt only if at least 200 ms (`RETRY_MIN_REMAINING_S = 0.2`, a constant in `client.py`) of the deadline would remain after the jitter. A first attempt that hits the deadline (`RerankTimeout`) is not retried, because no time remains. Other errors are not retried. The worst case before fallback is therefore 1.5 s.
21. Each logical rerank call that ends without a valid result counts as **one** failure for the circuit breaker, whatever the number of attempts.
22. The circuit breaker is per process and per `(provider, model)`. It opens when 5 failures occur within any 60-second window, stays open for 60 s, then allows one trial call. A success closes it and clears the failure window; a failure reopens it for 60 s. The clock is `time.monotonic()`, and it is injectable for tests.
23. State changes of the breaker are logged: WARNING `rerank_circuit_opened`, INFO `rerank_circuit_half_open`, INFO `rerank_circuit_closed`, each with `provider` and `model`.
24. `validate_rerank_config(settings)` raises `RerankConfigError` with an actionable message when any of these hold:
    - The provider is not one of `passthrough|voyage|cohere|local`.
    - `voyage` without `VOYAGE_API_KEY`.
    - `cohere` without `COHERE_API_KEY`.
    - `voyage` or `cohere` with an empty `RERANK_MODEL`.
    - `local` while `importlib.util.find_spec("sentence_transformers")` is None. Message: `RERANK_PROVIDER=local needs the optional extra: pip install ".[rerank-local]"`.
    - `local` while `APP_ENV == "production"`.
    - The size limits are out of order: not `1 ≤ RERANK_MIN ≤ RERANK_MAX ≤ RERANK_CANDIDATES ≤ 100`.
    - `RERANK_FLOOR` is not None and is outside [0, 1].
    - `RERANK_TIMEOUT_S` is not > 0.
25. The FastAPI lifespan (`app/main.py`) calls `validate_rerank_config` before yielding. A `RerankConfigError` stops the app from starting and logs CRITICAL `rerank_config_invalid` with the message (D10). `run_retrieval` and `run_answers` call it after `bootstrap()` and exit 2 with the message.

### C. Configuration (`app/config.py`)
26. Settings are added in two steps:
    - In S3: `FUSION: Literal["linear", "rrf"] = "linear"`, `FTS_MODE: Literal["and", "or"] = "and"` (`or` is rejected by validation until S4 lands), `RERANK_CANDIDATES: int = 50`, `RERANK_MAX: int = 10` and `RERANK_MIN: int = 3`. Until S5, the existing cross-encoder path and the v1 `rerank_mode` values stay.
    - In S5: `RERANK_PROVIDER: Literal["passthrough", "voyage", "cohere", "local"] = "passthrough"`, `RERANK_MODEL: str = ""` (required for `voyage` and `cohere`; empty for `local` means `cross-encoder/ms-marco-MiniLM-L-6-v2`; ignored for `passthrough`), `RERANK_FLOOR: float | None = None`, `RERANK_TIMEOUT_S: float = 1.5`, `VOYAGE_API_KEY: str = ""` and `COHERE_API_KEY: str = ""`.
27. `HYBRID_SEARCH_ALPHA` stays, and only `FUSION=linear` uses it. `RERANK_ENABLED` is removed in S5, in the same commit as the harness change that stops reading it (requirement 90). `RERANK_PROVIDER=local` replaces `RERANK_ENABLED=True`.
28. Retrieval constants live in `retrieval.py`, not in settings: `DENSE_K = 100`, `FTS_K = 100`, `RRF_K = 60`, `HNSW_EF_SEARCH = 100`, and `LINEAR_POOL_MULTIPLIER = 3` (Phase 0's `_RERANK_CANDIDATE_MULTIPLIER`, renamed). With `FUSION=rrf` the leg limits are `DENSE_K`/`FTS_K`. With `FUSION=linear` each leg and the fused pool are limited to `top_k × LINEAR_POOL_MULTIPLIER`, keeping Phase 0's pool dependence on `top_k` (P0 F3) on purpose, so the baseline rung reproduces Phase 0. `hnsw.ef_search` is `max(HNSW_EF_SEARCH, dense leg limit)` (D6).
28a. The defaults of `FUSION`, `FTS_MODE` and `RERANK_PROVIDER` stay at the Phase 0-equivalent values until the final measurement session picks production values (M11).

### D. Retrieval v2 (`app/services/retrieval.py`)
29. Signature: `retrieve(self, db, user_id, conversation_id, query, top_k=5, doc_ids=None, *, ticker: str | None = None, form_type: DocumentType | None = None, return_trace=False)`. The positional order of the first six parameters does not change. The `return_trace` overloads keep their return types.
30. The number of returned results is `min(top_k, RERANK_MAX, number of fused candidates)`, reduced by the floor (requirement 32) but never below `min(top_k, RERANK_MIN, number of fused candidates)`.
31. With `rerank_mode="applied"`, results are in reranker order. In every other mode they are in fused order.
32. The floor applies only with `rerank_mode="applied"` and `RERANK_FLOOR` not None. Reranked chunks with `score < RERANK_FLOOR` are dropped, but the first `RERANK_MIN` reranked chunks are always kept.
33. The floor never applies to fused order (passthrough, fallback, circuit open).
34. When `RERANK_PROVIDER="passthrough"`, the reranker is not called and `rerank_mode="passthrough"`.
35. **Prelude statement.** Exactly one statement runs on `db` before the search statement. It calls `set_config('hnsw.ef_search', :ef, true)` with `:ef = max(100, dense leg limit)` (requirement 28) and, when iterative scan is available (requirement 37), `set_config('hnsw.iterative_scan', 'strict_order', true)`. In the same round trip it returns `SELECT DISTINCT lower(ticker) FROM documents WHERE user_id=:u AND conversation_id=:c AND ticker IS NOT NULL`.
36. Both settings are transaction-local (`is_local=true`). They stay in effect on the caller's session until its transaction ends; this is accepted and documented in the method docstring.
37. pgvector's version (`SELECT extversion FROM pg_extension WHERE extname='vector'`) is detected at startup (R9): in the FastAPI lifespan, and in `run_retrieval`/`run_answers` after `bootstrap()`. It is cached in a module variable. If `retrieve` runs before any detection (for example in tests), it detects the version once on the injected session at its first call. Iterative scan is used only when the version is ≥ 0.8.0. Below that, WARNING `hnsw_iterative_scan_unavailable` is logged once per process, at detection.
38. **Search statement.** Exactly one further statement on `db` performs the dense leg, the FTS leg and the fusion (D1). No other session, connection or concurrent `execute` is used. A test enforces this (Testing plan: `test_single_session_used`).
39. **Dense leg:** chunks with `user_id = :u AND conversation_id = :c AND embedding IS NOT NULL` plus the filters (requirement 55), ordered by `embedding <=> :qvec` alone, `LIMIT 100`. A window `row_number() OVER (ORDER BY distance, id)` directly above that subquery assigns `dense_rank`. Ties exactly at the 100th position may vary when the HNSW index is used (R2).
40. **FTS leg:** same scope and filters, plus `content_tsv @@ :tsq`. Ordered by `ts_rank_cd(content_tsv, :tsq) DESC, id`, `LIMIT 100`. `fts_rank = row_number() OVER (ORDER BY ts_rank_cd DESC, id)`. When the term list is empty, the leg is a constant-false CTE (`WHERE false`), so the statement shape is the same in both cases.
41. **Fusion (`FUSION=rrf`):** `dense FULL OUTER JOIN fts ON id`. `rrf_score = COALESCE(1.0/(60 + dense_rank), 0) + COALESCE(1.0/(60 + fts_rank), 0)`. Ordered by `rrf_score DESC, id`, `LIMIT RERANK_CANDIDATES`. `rrf_rank = row_number() OVER (ORDER BY rrf_score DESC, id)`.
41a. **Fusion (`FUSION=linear`)** uses the same statement shape with leg limits and pool size `top_k × LINEAR_POOL_MULTIPLIER`:
    - The FTS leg's `ts_rank_cd` is min-max normalised over that leg with window `min()`/`max()`. When all values are equal, the normalised value is 1.0.
    - `fusion_score = HYBRID_SEARCH_ALPHA · cosine + (1 − HYBRID_SEARCH_ALPHA) · fts_norm`, with 0 for a side that did not find the chunk.
    - When the FTS leg returns no rows, `fusion_score` is the cosine (Phase 0's pure-vector fallback).
    - Rows are ordered by `fusion_score DESC, id`. `rrf_rank` and `rrf_score` are None in this mode.
41b. **FTS query (`FTS_MODE`).** With `and`, the FTS leg uses `websearch_to_tsquery('english', :query)`, with the raw query as a bind parameter (Phase 0), and `fts_term_count` is None. With `or`, it uses requirement 54.
42. The final SELECT joins `document_chunks` and `documents` for the fused rows and computes `cosine = 1 - (embedding <=> :qvec)` for **every** fused row, including FTS-only rows.
43. Python sorts on fused or reranked lists use the key `(-score, chunk_id)` (D3). The Python code iterates over no `set` or `dict` whose order could reach the output.
44. `_build_chunk_result` keeps writing the metadata keys `doc_filename`, `doc_ticker`, `doc_type` and `doc_filing_date` unchanged (executor and synthesizer read them).
45. The reranker receives the fused candidates in `rrf_rank` order as `RerankDoc(chunk_id, content)`, with `top_n = min(RERANK_MAX, len(candidates))`.
46. With `FUSION=rrf`, `top_k` affects only the final cut. For the same database state, query and settings, results of `top_k=a` are a prefix of results of `top_k=b` for any `a < b ≤ RERANK_MAX`, provided the reranker is deterministic for those inputs and the floor is unset (this closes P0 F3 for `FUSION=rrf`; `FUSION=linear` keeps the Phase 0 dependence on purpose, requirement 28).
47. In S3, the single statement replaces the Python alpha merge and `_fts_query` (for both fusions), and `_RERANK_CANDIDATE_MULTIPLIER` is renamed `LINEAR_POOL_MULTIPLIER`. In S5, `_get_cross_encoder` and `_rerank_sync` move into `rerankers/local.py`. The harness references change in the same commits (requirement 90).
48. The embedding model string appears once, as `_EMBEDDING_MODEL`. `evals/common.py` imports it instead of keeping its own copy.
49. Errors from the search statement propagate to the caller (no FTS-only fallback, see Edge cases). Spans are aborted as today.
50. `reranker_applied`'s `query_preview` field is removed. No log event carries query text.

### E. FTS query terms (`app/services/fts_terms.py`)
51. Used only with `FTS_MODE=or`. `build_fts_terms(query: str, extra_stop: set[str]) -> list[str]`: lower-cases, NFKC-normalises, extracts tokens with `[a-z0-9]+(?:[-.][a-z0-9]+)*`, drops whole tokens in the stoplist, then splits each token on `-` and `.` and drops parts that are in the stoplist, match `^(19|20)\d{2}$`, `^fy\d{2,4}$` or `^q[1-4]$`, are one character long, or appear in PostgreSQL's English stopword list (the `english.stop` word list, copied into the module as a frozen set so that `fts_term_count` counts only terms Postgres will keep).
52. It returns unique terms in first-seen order, each matching `^[a-z0-9]+$`, and at most 32 terms (any beyond 32 are dropped and counted).
53. The static stoplist is a frozen set in `fts_terms.py`:
    - form names: `10-k 10-q 10k 10q 8-k form forms filing filings annual quarterly report`
    - period words: `fiscal fy year years quarter quarters period ended ending month months`
    - generic company words: `company companys inc incorporated corp corporation co ltd plc llc group holdings`
    - question words: `what how much many which when does did was were`
    Its SHA-256 (over the sorted, newline-joined entries) is recorded in the config snapshot. `extra_stop` adds the conversation's lower-cased tickers from the prelude (requirement 35).
54. The tsquery is `to_tsquery('english', :tsq_text)` with `tsq_text = ' | '.join(terms)`, passed as a bind parameter. String interpolation into SQL is forbidden.

### F. Filters
55. `ticker` (upper-cased, stripped) adds `document_chunks.ticker = :ticker` to both legs. `form_type` adds `document_chunks.form_type = :form_type` to both legs. `doc_ids` keeps `document_id IN (:doc_ids)` on both legs.
56. `DocumentRetrievalInput.doc_type` becomes `DocumentType | None`. A `mode="before"` validator maps case-insensitive `10-k`, `10k`, `10 k`, `annual` to `10-K`, and `10-q`, `10q`, `10 q`, `quarterly` to `10-Q`. Any other value that is not a `DocumentType` value becomes None, and the tool logs INFO `document_retrieval_filter_ignored` (`filter="doc_type"`, `reason="unrecognised"`). The raw value is not logged.
57. `DocumentRetrievalInput.ticker` is stripped and upper-cased by a validator. An empty string becomes None.
58. `DocumentRetrievalInput.fiscal_year` stays in the schema and is not passed to `retrieve`. When set, the tool logs INFO `document_retrieval_filter_ignored` with `filter="fiscal_year"`, `reason="deferred_phase2"`.
59. `DocumentRetrievalTool` passes `top_k=input.top_k`, `doc_ids`, `ticker` and `form_type=input.doc_type` to `retrieve` as keywords. `_FILTER_MULTIPLIER`, `_apply_filters` and the post-filter slice are deleted.
60. The `document_retrieval_filtered` event is replaced by DEBUG `document_retrieval_filters` with booleans `ticker`, `doc_type`, `doc_ids` and the result count.

60a. `DocumentRetrievalInput.top_k` keeps `Field(5, ge=1)` with no upper validation bound (R11). A `top_k` above `TOOL_MAX_TOP_K = 10` (a constant in `document_retrieval.py`) is not a validation failure: `DocumentRetrievalTool` clamps it to 10 before calling `retrieve` and logs WARNING `top_k_clamped` with `requested_top_k` (the value received) and `clamped_top_k` (10). A `top_k` below 1 still fails validation. A test asserts that `TOOL_MAX_TOP_K` equals the default `RERANK_MAX`. `RetrieveDebugRequest.top_k` keeps `le=20`; results are capped by requirement 30.

### G. `ChunkResult` and `RetrievalTrace`
61. `ChunkResult` gains `rrf_rank: int | None = None`, `rrf_score: float | None = None`, `rerank_score: float | None = None`. Existing fields and their meanings are unchanged. `similarity_score` is the cosine similarity of the query and chunk embeddings (D4).
62. `rrf_rank` and `rrf_score` are set on every result when `FUSION=rrf`, and are None with `FUSION=linear`. `rerank_score` is set only with `rerank_mode="applied"`.
63. `/api/v1/documents/retrieve-debug` returns the new fields through `RetrieveDebugResponse` with no further change (see API contracts).
64. `executor.py` is not changed: `ChunkDict.score` keeps carrying `similarity_score`. No other agent file changes.

### H. Data model and ingestion
65. Migration `0012_chunk_filter_columns` (`down_revision = "0011"`) adds `document_chunks.ticker TEXT NULL` and `document_chunks.form_type document_type NULL` (existing enum, not re-created).
66. `0012` backfills one document at a time inside `op.get_context().autocommit_block()`: `UPDATE document_chunks SET ticker = upper(btrim(d.ticker)), form_type = d.doc_type FROM documents d WHERE d.id = document_chunks.document_id AND document_chunks.document_id = :doc_id`, committing after each document. It logs the number of documents and rows updated.
67. After the backfill, `0012` creates `ix_document_chunks_conv_ticker_form` on `(conversation_id, ticker, form_type)` with `CREATE INDEX CONCURRENTLY IF NOT EXISTS` inside an autocommit block (the pattern of `0007:64-70`).
68. `0012.downgrade()` drops the index (`IF EXISTS`), then `form_type`, then `ticker`.
69. `DocumentChunk` gains `ticker: Mapped[str | None]` (`sa.Text`) and `form_type: Mapped[DocumentType | None]` (the existing `document_type` enum with `create_type=False` and `values_callable` as on `Document.doc_type`), and declares the index in `__table_args__` so `create_all` test schemas have it.
70. `ingest_document` writes `ticker = doc.ticker.strip().upper()` if `doc.ticker` is non-empty, otherwise None, and `form_type = doc.doc_type`, on every `DocumentChunk` it creates.
71. No app code path updates `Document.ticker` or `Document.doc_type` after ingestion (a grep at spec time found none). If S2 finds one, it updates the chunk copies in the same transaction.

### I. Eval harness (`backend/evals/`)
72. **S1.** `run_retrieval` golden mode makes three calls per answerable question: `top_k=5` (no `return_trace`, unchanged), `top_k=10` with `return_trace=True` (new), and `top_k=50` with `return_trace=True` (unchanged).
73. **S1.** The `top_k=10` call is scored into `k10 = {first_ranks, hit, mrr, ndcg, evidence_coverage, returned, timings_ms}` per question, and into `headline_k10 = {hit, mrr, ndcg, evidence_coverage}` in `summary` and in each `by_category` section. `ndcg@10` is the Phase 1 gate metric.
74. **S1.** The Markdown report adds a "Headline (top_k=10)" table directly after "Headline (top_k=5)". The console prints `ndcg@10` after the @5 lines.
75. **S3.** `RetrievalTrace` v2 fields: `top_k`, `dense_k`, `fts_k`, `rrf_k`, `rerank_candidates`, `vector: list[StageCandidate]` (dense leg in `dense_rank` order, score = cosine), `fts: list[StageCandidate]` (FTS leg in `fts_rank` order, score = raw `ts_rank_cd`), `fts_term_count: int`, `fts_terms_dropped: int`, `merged: list[MergedCandidate]`, `fused_pre_truncation_count: int`, `hnsw_ef_search: int`, `hnsw_iterative_scan: str | None`, plus the rerank fields of requirement 77, `final: list[StageCandidate]` (score = `similarity_score`) and `timings_ms` with the keys `embed`, `prelude`, `search`, `rerank`, `total`.
76. **S3.** `MergedCandidate` v2: `chunk_id`, `dense_rank: int | None`, `fts_rank: int | None`, `cosine: float`, `fts_score: float | None` (raw `ts_rank_cd`), `fts_norm: float | None` (min-max value, `linear` only), `fusion_score: float` (the RRF sum or the linear hybrid score), `fusion_rank: int`. `RetrievalTrace` also records `fusion` and `fts_mode`. The v1 fields `vector_score`, `bm25_norm` and `hybrid_score` are removed.
77. **S5.** Rerank fields on `RetrievalTrace`: `rerank_mode: Literal["passthrough", "applied", "fallback", "circuit_open", "skipped_empty"]`, `rerank_provider: str`, `rerank_model: str`, `rerank_instruction_sent: bool`, `rerank_attempts: int`, `rerank_error: Literal["timeout", "http_429", "http_5xx", "http_4xx", "connection", "invalid_response"] | None`, `rerank_docs_sent: int`, `rerank_scores: list[StageCandidate]` (every score the provider returned, before the floor), `floor: float | None`, `floor_dropped: int`. Before S5 the trace has `rerank_mode` with the v1 values and no other rerank fields.
78. The trace still holds no chunk content, query text, FTS terms or query vector (existing test `test_trace_holds_no_content_or_query` is kept and extended to the new fields).
79. **S3.** `score_k50` computes `pool_recall` and `merged_stage_coverage` from the first 50 ids of `trace.merged` (the fused pool; with `FUSION=linear` and `top_k=50` it holds up to 150), not from the final list. This keeps Phase 0's definition for the baseline rung. `ann_truncated` becomes `len(trace.vector) < trace.dense_k and conversation_chunks_in_scope >= trace.dense_k`. The summary section keeps the name `diagnostic_k50`, and the report states that the pool size is `rerank_candidates`.
80. **S3.** `common.vector_statement` is replaced by `dense_leg_statement(user_id, conversation_id)`, built by the same helper `retrieval.py` uses for the dense leg (one source, no copy). `_explain` runs the prelude's `set_config` calls in the same transaction before `EXPLAIN`. `config.explain` holds `dense_leg` and `uses_hnsw`.
81. **S3/S5.** `RECORDED_SETTINGS` and the snapshot record:
    - S1: `offline` (requirement 91d).
    - S3: `retrieval_version` (`"v2"`), `FUSION`, `FTS_MODE`, `HYBRID_SEARCH_ALPHA` (kept), `linear_pool_multiplier`, `dense_k`, `fts_k`, `rrf_k`, `hnsw_ef_search_applied`, `hnsw_iterative_scan` (`"strict_order"` or `"unavailable"`), `fts_stoplist_sha256`.
    - S5: `RERANK_PROVIDER`, `RERANK_MODEL` (resolved to the effective model name), `RERANK_CANDIDATES`, `RERANK_MAX`, `RERANK_MIN`, `RERANK_FLOOR`, `RERANK_TIMEOUT_S`, `rerank_instruction_sha256`, `rerank_supports_instruction`.
    The `SHOW hnsw.ef_search` key `hnsw_ef_search` stays (session default) next to `hnsw_ef_search_applied`.
82. **S5.** `SECRET_SETTINGS` gains `VOYAGE_API_KEY` and `COHERE_API_KEY`. `redact_secrets` is applied to every rerank error text stored in any eval output.
83. **S2.** `seed_corpus.schema_problems` also requires the `document_chunks.ticker` and `document_chunks.form_type` columns and the index `ix_document_chunks_conv_ticker_form`. Without them it exits 2 with "run `alembic upgrade head`".
84. **S3.** Replay mode passes captured `ticker` and `doc_type` filters through to `retrieve` (normalised as in requirements 56–57) and still ignores `fiscal_year`. Each replay pair records `filters_applied`.
85. **S7.** `run_retrieval --include-unanswerable` (golden mode only; rejected with exit 2 together with `--replay`) also runs each unanswerable question once with `top_k=RERANK_MAX, return_trace=True`. It writes `unanswerable_diagnostic: [{id, category, rerank_mode, rerank_scores, final_count}]` and summary `unanswerable_top1_score_mean`. It does not change `headline_*`, `diagnostic_k50` or `skipped_unanswerable`.
86. **S7.** With `--include-unanswerable`, each answerable question's `k10` also records `rerank_scores` and `best_relevant_rerank_score` (the highest rerank score among chunks relevant to any evidence item, or null).
87. **S7.** `evals/calibrate_floor.py --retrieval PATH` reads one file produced with `--include-unanswerable` and `rerank_mode="applied"` for all calls. It proposes `floor = 5th percentile of best_relevant_rerank_score over answerable questions where it is non-null`, and reports: the proposed floor, the fraction of answerable questions whose best relevant chunk would be dropped, and the fraction of unanswerable questions whose top-1 score is below the floor. It writes `<input stem>-floor.md` and exits 2 when the file was not run with `--include-unanswerable` or has any non-`applied` rerank mode.
88. `run_retrieval`'s existing contract is kept: unanswerable questions are not retrieved without the flag (`test_unanswerable_never_sent_to_retrieve` unchanged), and the `top_k=5` call never passes `return_trace`.
89. `run_retrieval.SCHEMA_VERSION` increases by 1 in every commit that changes required output keys (S1, S3, S5, S7). `check_results` keeps one required-key set per schema version and validates a file against its own version, so Phase 0 and earlier Phase 1 files still pass.
90. In S5, `config_snapshot`, `check_results.CONFIG_KEYS` (per version) and `tests/evals/test_common.py` drop `RERANK_ENABLED` in the same commit that removes that setting. `HYBRID_SEARCH_ALPHA` stays recorded.
91. `run_answers`'s `FILTER_KEYS` is unchanged (`ticker`, `doc_type`, `fiscal_year` are still captured from plans).
91a. **S1.** `evals/fakes.py` provides `fake_embed(text) -> list[float]`. It is deterministic and makes no network call. Lower-cased `[a-z0-9]+` tokens are hashed (SHA-256, first 4 bytes mod 1536) into a count vector, which is L2-normalised; an all-zero vector maps to the unit vector e0. Texts that share tokens therefore get a higher cosine, so dense ranking on synthetic text is meaningful.
91b. `fakes.py` provides `fake_rerank_transport(behaviour) -> httpx.MockTransport`, which answers Voyage- and Cohere-shaped rerank requests:
    - `"overlap"` scores each document by the Jaccard overlap of its tokens with the query's tokens, in [0, 1];
    - `"timeout"` sleeps past the deadline;
    - `"http_503"`, `"http_401"` and `"invalid"` return those failures.
91c. Injection points:
    - `retrieval.py` gets the query embedding through a module-level `_embed_query(query) -> list[float]`. In production this makes the OpenAI call.
    - `rerankers.registry.get_reranker` accepts an optional `transport`, which providers pass to `httpx.AsyncClient`.
    Tests and offline mode use only these injection points. In offline mode no `openai` client object is created.
91d. **S1.** `run_retrieval --offline` installs `fake_embed` and `fake_rerank_transport("overlap")`, writes `config.offline = true`, and prints `offline: fake embeddings and reranker; metrics are not meaningful`. `check_results` rejects any file with `config.offline = true` as a smoke or baseline run, as it does `partial` (A9).
91e. **S1.** `tests/conftest.py` adds an autouse session fixture that wraps `socket.socket.connect` and `connect_ex`.
    - It allows only loopback addresses (`127.0.0.0/8`, `::1`, `localhost`) and Unix sockets. Any other connection raises `RuntimeError("network access blocked in tests (D12): <host>")`.
    - The test environment sets `OPENAI_API_KEY`, `VOYAGE_API_KEY` and `COHERE_API_KEY` to dummy values.
    - A LangSmith upload attempt is blocked the same way and swallowed by the span guard (`_RetrievalSpans`).

### J. Bake-off and floor-calibration tooling (runs deferred, D12)
92. The bake-off (M4) and floor calibration (M5) run in the final measurement session. Phase 1 delivers only what they need:
    - every candidate selectable by `RERANK_PROVIDER` and `RERANK_MODEL` alone;
    - per-call latency and rerank mode in the `top_k=10` trace (requirements 73 and 77);
    - `--include-unanswerable` (requirements 85–86);
    - `calibrate_floor.py` (requirement 87).
93–94. Moved to Deferred measurements M4.
95. Retrieval+rerank latency is `timings_ms.total − timings_ms.embed`, from the `top_k=10` call's trace. Offline runs record it too, but it means something only in the final session.
96. Moved to Deferred measurements M4.
97. Moved to Deferred measurements M5.

### K. Security and privacy
98. Vendor API keys are read only from settings. They never appear in logs, traces, LangSmith span inputs or outputs, or eval output files (redaction in requirement 82; tests in `test_rerankers.py` and the eval-harness tests).
99. Rerank error text stored in the trace or logs is the error class plus HTTP status. It never includes the response body or request payload, because these can echo document text.
100. LangSmith span `retrieval.rerank` records counts, chunk ids, scores, provider, model, mode, error class, attempts and latency. It never records document text or query text.
101. `docs/privacy/data-processors.md` lists the services that receive user content: OpenAI (queries, document text for embeddings and generation), LangSmith (traces, metadata only for retrieval spans), and the configured rerank vendor (query text and up to `RERANK_CANDIDATES` chunk texts per retrieval). For each, it notes the no-training term the selection relied on and the date checked.
102. Requests to vendors use HTTPS only. TLS verification is not disabled anywhere.

### L. Phase 1 exit gate (code gate, D12)
103. Moved to Deferred measurements M7.
104. The prelude plus search statements run in ≤ 2 database round trips per `retrieve` call. The pgvector version check adds one more, only when it was not already done at startup.
105. **Exit gate 1 (tests):** `python -m pytest -q` from `backend/` shows no failure or error outside `tests/known_failures.txt`, with the network guard active (requirement 91e) and the S0 entries removed.
106. **Exit gate 2 (offline smoke):** `run_retrieval` in smoke mode exits 0 with fake embedding and vendor clients for each of these configurations:
    - `FUSION` ∈ {`linear`, `rrf`} × `FTS_MODE` ∈ {`and`, `or`}, with `RERANK_PROVIDER=passthrough`;
    - `FUSION=rrf`, `FTS_MODE=or` with `RERANK_PROVIDER=voyage` and with `cohere` (fake transport, dummy keys).

    This is checked always by the mocked end-to-end test (requirement 108a). It is also checked by `python -m evals.run_retrieval --smoke --offline` against `fincopilot_p1_eval` when that copy exists (requirement 2a). Each result file has `config.offline = true` and passes every `check_results` retrieval check except the offline rejection.
107. **Exit gate 3 (fallback, mocked):** the mocked end-to-end test's forced-timeout case passes. With `fake_rerank_transport("timeout")`, every question's `top_k=10` trace has `rerank_mode="fallback"` and `rerank_error="timeout"`, its `final` ids equal the first `len(final)` ids of `merged`, and the run exits 0.
108. The gate results are recorded in `docs/evals/phase1-exit.md`: commands, test counts, result files, and the Deferred measurements still to run. Phase 1's code is done when requirements 105–107 pass. Its measurements are done only after the final session (M1–M11).
108a. **Mocked end-to-end test** (`tests/evals/test_e2e_mocked.py`).
    - **Setup.** It builds a synthetic corpus in the test database: 3 documents (2 tickers, a 10-K and a 10-Q) and about 40 chunks with designed term overlaps, embedded with `fake_embed`. It writes a manifest and a 4-question golden file (3 answerable questions with quotes, 1 unanswerable), then calls `run_retrieval.run` in smoke mode with explicit paths, `_embed_query = fake_embed` and the fake transport.
    - **Ladder.** Each configuration of requirement 106 exits 0 and writes a result file whose config records its flags. Each trace shows the expected path: its `fusion` and `fts_mode` values, and `rerank_mode` `passthrough` or `applied`.
    - **Dense + FTS + RRF.** With `FTS_MODE=or`, a designed question's chunk that only FTS finds appears in `merged` with `dense_rank` None, `fts_rank` set and `fusion_score` = 1/(60 + `fts_rank`). With `FTS_MODE=and` it is absent (the A22 case).
    - **Rerank.** With `"overlap"`, `final` is in descending overlap order with `chunk_id` tie-breaks, and `rerank_score` is set.
    - **Fallback.** `"timeout"` gives the gate 3 assertions. `"http_503"` gives a retry and then a fallback with `http_5xx` and 2 attempts. `"http_401"` gives a fallback with `http_4xx` and 1 attempt. `"invalid"` gives `invalid_response`.
    - **Circuit breaker.** After 5 failing calls the breaker opens. The next call has `rerank_mode="circuit_open"` and makes no transport request.
    - **Unanswerable and floor.** With `--include-unanswerable`, the unanswerable question appears in `unanswerable_diagnostic`, and `calibrate_floor.py` on that output exits 0 and writes its report.
    - **No network.** The run completes under the network guard. The OpenAI client constructor is patched to raise and is never called.

### M. Logging and observability
109. `retrieval_complete` (DEBUG) carries `results_count`, `dense_count`, `fts_count`, `fts_term_count`, `fused_count`, `rerank_mode`, `rerank_provider`, `floor_dropped` and `latency_ms`. `hybrid_search_applied` is removed.
110. The rerank wrapper logs WARNING `rerank_failed` with `provider`, `model`, `error` (class) and `attempts` on every fallback. It logs DEBUG `rerank_applied` with `provider`, `model`, `input_count`, `output_count` and `latency_ms`.
111. LangSmith child spans of `retrieval` become `retrieval.embed`, `retrieval.search` and `retrieval.rerank`. `retrieval.search` outputs dense, FTS and fused counts, ids, scores and ranks, plus `hnsw_ef_search_applied` and `latency_ms`.

### N. Dependencies
112. `pyproject.toml`: `sentence-transformers` moves from `dependencies` to `[project.optional-dependencies] rerank-local = ["sentence-transformers==<exact version installed in the worktree venv at S5>"]`. `dev` does not include it.
113. No new production dependency is added. The vendor clients use the existing `httpx`.
114. `backend/Dockerfile` and the root `Dockerfile` are unchanged (`pip install .`), so production images do not contain torch.

### O. Production switch-over (after the final measurement session; R9, R10, D12)
115. Before the switch, Railway's pgvector version is read (`SELECT extversion FROM pg_extension WHERE extname='vector'`) and recorded in `docs/evals/phase1-exit.md`. If it is below 0.8.0, that is noted with the expected effect (filtered dense legs may return fewer than 100 rows).
116. Arnav sets the chosen `FUSION`, `FTS_MODE`, `RERANK_PROVIDER`, `RERANK_MODEL`, the vendor key and `RERANK_FLOOR` (from M5 and M11) on Railway. For one day after the switch, the LangSmith `retrieval.rerank` spans are watched. The canary passes when `rerank_mode="applied"` on more than 99% of calls (fallback plus `circuit_open` under 1%) and the `retrieval` span p95, minus `retrieval.embed`, is under 600 ms.
117. Rollback: set `RERANK_PROVIDER=passthrough` on Railway and redeploy. If fusion or FTS is suspected, also set `FUSION=linear` and `FTS_MODE=and`. No code or schema change is needed. The canary result, or the rollback and its reason, is recorded in `docs/evals/phase1-exit.md`.

---

## Data model changes

### `document_chunks`: two new columns and one index (migration `0012`, after `0011`)

| Column | Type | Nullable | Default | Source |
|---|---|---|---|---|
| `ticker` | `text` | yes | none | `upper(btrim(documents.ticker))` at backfill; written by ingestion |
| `form_type` | `document_type` (existing enum: `10-K`, `10-Q`, `transcript`, `presentation`, `research_note`, `other`) | yes | none | `documents.doc_type` at backfill; written by ingestion |

```sql
-- 0012 upgrade(), in order
ALTER TABLE document_chunks ADD COLUMN ticker text;
ALTER TABLE document_chunks ADD COLUMN form_type document_type;
-- per document, autocommit block, one commit each:
UPDATE document_chunks
   SET ticker = upper(btrim(d.ticker)), form_type = d.doc_type
  FROM documents d
 WHERE d.id = document_chunks.document_id
   AND document_chunks.document_id = :doc_id;
-- autocommit block:
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_document_chunks_conv_ticker_form
    ON document_chunks (conversation_id, ticker, form_type);

-- 0012 downgrade(), in order
DROP INDEX IF EXISTS ix_document_chunks_conv_ticker_form;
ALTER TABLE document_chunks DROP COLUMN IF EXISTS form_type;
ALTER TABLE document_chunks DROP COLUMN IF EXISTS ticker;
```

**Why the index:** every retrieval is scoped by `conversation_id`. Filtered calls add equality on `ticker` and/or `form_type`. A composite btree with `conversation_id` first lets the planner narrow exact scans in the dense and FTS legs to the filtered rows, and `conversation_id` alone still uses the prefix. No index on `ticker` or `form_type` alone: no query filters on them without `conversation_id`.

**Foreign keys:** none added. The columns are denormalised copies of `documents` values. `document_chunks.document_id → documents.id ON DELETE CASCADE` is unchanged, so a deleted document's chunks and their copies are removed together.

**Why the backfill is per document:** updating a row rewrites the whole tuple (with the stored generated `content_tsv` and the HNSW-indexed embedding). Committing per document keeps each transaction small and lets the migration be resumed: the `UPDATE` is idempotent.

**Migration order:** `0011 → 0012`. The chain stays linear with a single head (`0001 → … → 0004 → 1cfb79155de6 → 0006 → … → 0011 → 0012`).

**ORM:** `DocumentChunk.ticker`, `DocumentChunk.form_type` and `__table_args__ = (sa.Index("ix_document_chunks_conv_ticker_form", "conversation_id", "ticker", "form_type"),)`.

No other table changes. `messages.relevance_score` keeps its meaning (mean cosine).

---

## API contracts

### `POST /api/v1/documents/retrieve-debug` (modified response only)
- **Auth:** yes. A Clerk JWT validated by `clerk_auth`; any signed-in user, scoped to their own `user.id`.
- **Request headers:** `Authorization: Bearer <jwt>`, `Content-Type: application/json`.
- **Request body:** unchanged. `{"conversation_id": uuid, "query": str (1–2000 chars), "top_k": int (1–20, default 5)}`. Filters are not exposed on this endpoint.
- **Response 200:** `{"results": [ChunkResult]}`:

```json
{
  "chunk_id": "uuid",
  "document_id": "uuid",
  "similarity_score": 0.0,
  "content": "string",
  "metadata": {"page_numbers": [0], "chunk_index": 0, "source_filename": "...", "file_type": "...",
               "doc_filename": "...", "doc_ticker": "AAPL|null", "doc_type": "10-K|null", "doc_filing_date": "YYYY-MM-DD|null"},
  "document_filename": "string|null",
  "document_type": "string|null",
  "rrf_rank": 1,
  "rrf_score": 0.0328,
  "rerank_score": 0.91
}
```

  `rrf_rank` and `rrf_score` are set when `FUSION=rrf` and are null with `FUSION=linear`. `rerank_score` is null unless the reranker was applied. `results` length is at most `min(top_k, RERANK_MAX)`, so a `top_k` of 11–20 returns at most 10.
- **Errors:** unchanged. 401 for a missing or invalid JWT, 422 for body validation, 500 if retrieval raises.
- **Rate limiting:** none (unchanged).

### Internal contracts (no HTTP)
- `RetrievalService.retrieve`: requirement 29.
- `DocumentRetrievalInput`: `query`, `user_id`, `conversation_id`, `top_k` (≥ 1; above 10 clamped to 10 by the tool, requirement 60a), `ticker: str | None` (normalised), `doc_type: DocumentType | None` (lenient mapping), `fiscal_year: int | None` (accepted, ignored), `doc_ids` (≤ 10). `DocumentRetrievalOutput` is unchanged (`chunks: list[ChunkResult]`).
- `Reranker` protocol: requirements 9–11.
- Outbound vendor calls: `voyage` and `cohere` rerank endpoints over HTTPS with `Authorization: Bearer <key>`. Request and response shapes are confirmed per requirement 16.

---

## Component and file structure

### Backend: created
- `backend/app/services/rerankers/__init__.py`: exports `get_reranker`, `validate_rerank_config`, `rerank_with_resilience` and the error types.
- `backend/app/services/rerankers/base.py`: `RerankDoc`, `RerankResult`, the `Reranker` protocol, error types and `RERANK_INSTRUCTION`.
- `backend/app/services/rerankers/passthrough.py`: the no-op provider that names the default configuration.
- `backend/app/services/rerankers/voyage.py`: the Voyage AI HTTP client provider.
- `backend/app/services/rerankers/cohere.py`: the Cohere v2 HTTP client provider.
- `backend/app/services/rerankers/local.py`: the test-only cross-encoder provider (optional extra, sigmoid-scaled).
- `backend/app/services/rerankers/client.py`: the timeout, retry with jitter and circuit breaker wrapper.
- `backend/app/services/rerankers/registry.py`: provider lookup, caching, config validation and the optional test transport.
- `backend/app/services/fts_terms.py`: query → OR term list, with the domain stoplist and its SHA.
- `backend/alembic/versions/0012_chunk_filter_columns.py`: columns, per-document backfill and index.
- `backend/evals/calibrate_floor.py`: proposes `RERANK_FLOOR` from an `--include-unanswerable` run.
- `backend/evals/fakes.py`: the fake embedder and fake rerank transport for tests and `--offline` (D12).

### Backend: modified
- `backend/app/services/retrieval.py`: prelude plus a single search statement with the `FUSION` (`linear`/`rrf`) and `FTS_MODE` (`and`/`or`) flags, the `_embed_query` injection point, RRF, tie-breaks, filters, reranker integration, floor, trace v2, span changes; deletes the v1 merge and cross-encoder code.
- `backend/app/tools/document_retrieval.py`: passes filters to `retrieve`; removes `_apply_filters`/over-fetch; logs ignored filters.
- `backend/app/schemas/tools/document_retrieval.py`: `doc_type: DocumentType | None` with a lenient validator; `ticker` normaliser.
- `backend/app/schemas/document.py`: `ChunkResult.rrf_rank`, `rrf_score`, `rerank_score`.
- `backend/app/models/document.py`: `DocumentChunk.ticker`, `form_type` and the composite index.
- `backend/app/tasks/ingestion.py`: writes `ticker`/`form_type` on new chunks.
- `backend/app/config.py`: the new `FUSION`, `FTS_MODE`, `RERANK_*` and vendor-key settings; removes `RERANK_ENABLED` (`HYBRID_SEARCH_ALPHA` stays for `FUSION=linear`).
- `backend/app/main.py`: calls `validate_rerank_config` in the lifespan.
- `backend/evals/run_retrieval.py`: `--offline`, the k10 call and headline, trace-based pool diagnostics, `--include-unanswerable`, replay filters, schema versions, config validation call.
- `backend/evals/common.py`: the dense-leg EXPLAIN from the shared builder, new recorded settings, secret list, embedding-model import.
- `backend/evals/check_results.py`: required keys per schema version; rejects `offline` files as smoke or baseline runs.
- `backend/evals/seed_corpus.py`: at-head check includes the new columns and index.
- `backend/evals/run_answers.py`: calls `validate_rerank_config` after `bootstrap()` (no other change).

### Tests: created
- `backend/tests/test_rerankers.py`: the protocol contract, each provider with HTTP mocked (`httpx.MockTransport`), timeout/retry/jitter, the breaker state machine, config validation.
- `backend/tests/test_fts_terms.py`: tokenising, stoplist, years and quarters, the 32-term cap, output charset.
- `backend/tests/test_migrations.py`: an Alembic round trip on a scratch database (D7; see the Testing plan).
- `backend/tests/evals/test_calibrate_floor.py`: the floor computation and input rejection.
- `backend/tests/evals/test_e2e_mocked.py`: the mocked end-to-end test (requirement 108a).
- `backend/tests/evals/test_fakes.py`: `fake_embed` and `fake_rerank_transport` behaviour.
- `backend/tests/fixtures/retrieval_v1_parity.json`: v1 outputs on a fixed corpus, recorded before S3 deletes the v1 code (requirement 5).

### Tests: modified
- `backend/tests/test_ingestion_task.py`: S0 fixes for the 4 stale tests; asserts the new chunk columns.
- `backend/tests/test_documents_api.py`: S0 fixes for the 8 stale tests; retrieve-debug returns the new optional fields.
- `backend/tests/test_retrieval_service.py`: v2 behaviour (RRF, ties, filters, OR FTS, floor, result-count rules).
- `backend/tests/test_retrieval_tracing.py`: trace v2 fields, three child spans, rerank modes including `circuit_open`, the forced timeout.
- `backend/tests/tools/test_document_retrieval.py`: replaces the mock-only ticker test with filter passthrough tests and a DB-backed filter test (F7).
- `backend/tests/evals/test_run_retrieval.py`: the k10 call, schema versions, trace-based diagnostics, `--include-unanswerable`, replay filters.
- `backend/tests/evals/test_common.py`: the dense-leg EXPLAIN, recorded settings, secrets.
- `backend/tests/evals/test_check_results.py`: per-version key sets; Phase 0 files still pass.
- `backend/tests/evals/test_seed_corpus.py`: the at-head check for the new columns and index.
- `backend/tests/known_failures.txt`: the 12 S0 entries removed.
- `backend/tests/conftest.py`: the network guard and dummy API keys (requirement 91e).

### Config and docs
- `backend/pyproject.toml`: the `rerank-local` extra; `sentence-transformers` removed from `dependencies`.
- `backend/.env.example`: `FUSION=linear`, `FTS_MODE=and`, `RERANK_PROVIDER=passthrough`, empty `RERANK_MODEL`, `VOYAGE_API_KEY`, `COHERE_API_KEY`, the size and timeout defaults.
- `docs/specs/hybrid-search.md`: header note "Superseded by retrieval-v2.md".
- `README.md` and `docs/ARCHITECTURE.md`: retrieval sections describe v2.
- `docs/privacy/data-processors.md`: new (requirement 101).
- `docs/evals/baseline.md`: Phase 1 baseline section, written in the final session (M1).
- `docs/evals/phase1-exit.md`: new in S8 (code gate results and the open M-list). `docs/evals/rerank-bakeoff.md` and `docs/evals/rerank-floor.md`: written in the final session (M4, M5).

---

## External dependencies

| Dependency | What it does | If unavailable | Limits |
|---|---|---|---|
| Voyage AI rerank API | Scores up to 50 chunk texts against the query. Not called before the final measurement session (D12); tests use `fake_rerank_transport` | Error → one retry only if time remains in the 1.5 s deadline → fused order (`fallback`); 5 failures in 60 s → breaker open for 60 s (`circuit_open`) | Per-request token and document limits and the rate limits of the account tier are confirmed on the bake-off date and recorded in `rerank-bakeoff.md` |
| Cohere rerank API (v2) | Same | Same | Same |
| OpenAI embeddings (existing) | Query embedding | Unchanged: `retrieve` raises, the tool step fails as today | Unchanged. Not called by Phase 1 tests or offline runs (D12) |
| PostgreSQL 15 + pgvector | Dense leg, `set_config`, HNSW | DB errors propagate as today | Iterative scan needs pgvector ≥ 0.8.0, detected at startup; below 0.8.0 only `ef_search` is set. Railway's version is checked before the switch-over (requirement 115) |
| PostgreSQL FTS (`to_tsquery`, `ts_rank_cd`, GIN index from `0011`) | FTS leg | Part of the search statement; failures propagate | `ts_rank_cd` has no IDF (why the stoplist exists) |
| `sentence-transformers` (optional extra `rerank-local`) | Local cross-encoder for tests and offline comparison | Missing with `RERANK_PROVIDER=local` → startup fails (D10) | Not in production images |
| `httpx==0.27.2` (existing) | Vendor HTTP calls | — | — |

---

## Testing plan

### Unit tests
| Test file | Cases |
|---|---|
| `test_rerankers.py` | Each provider parses a recorded-shape success response into sorted `RerankResult`s with `chunk_id` ties broken ascending. Unknown, duplicate or out-of-range index → `RerankInvalidResponse`. More than `top_n` items → `RerankInvalidResponse`. 401 → `RerankHTTPError(401)` with no retry. 429/503/connection error at 0.2 s → retry once after a sleep in [100, 300] ms (sleep and clock injected and spied), and the retry's `wait_for` gets only the remaining time. The same error at 1.2 s → no retry (less than 200 ms would remain). A first attempt that hits the 1.5 s deadline → `RerankTimeout` with 1 attempt and no retry. No path takes longer than `RERANK_TIMEOUT_S` (+ scheduling tolerance). Breaker: 5 failures in 59 s opens it, 5 failures over 61 s does not, open → no provider call, 60 s later → one trial, trial success closes, trial failure reopens (injected clock). A model with `supports_instruction=True` sends a query starting with `RERANK_INSTRUCTION`; with `False` the instruction is not sent. Local: sigmoid maps logits into (0, 1); runs only when the extra is installed (`pytest.importorskip`). `validate_rerank_config`: each invalid case in requirement 24 raises with its message; `passthrough` with no keys passes. Error text never contains the API key or response body |
| `test_fts_terms.py` | "How much did Apple spend on R&D in fiscal 2026?" with tickers `{aapl}` → `["apple", "spend"]` (`r`/`d` are one character; `how`, `much`, `did`, `on`, `in` are stopwords; `fiscal` and `2026` are stoplisted; `apple` stays because no company-name source exists, R1). `10-K`, `FY2025`, `Q3`, `2026` are all dropped. All-stopword query → `[]`. 40 distinct content words → 32 terms, 8 dropped. Every term matches `^[a-z0-9]+$`. The stoplist SHA is stable |
| `test_fakes.py` | `fake_embed` is deterministic, unit-length, 1536-dim, and gives shared-token texts a higher cosine. Each `fake_rerank_transport` behaviour produces its response or failure |
| `test_calibrate_floor.py` | The 5th percentile over a fixed score list, null `best_relevant_rerank_score` excluded, unanswerable rejection fraction, exit 2 for a file without the flag or with a `fallback` call |
| `schemas`/tool | `doc_type` mapping table (requirement 56). Unrecognised value → None and one `document_retrieval_filter_ignored` log. `ticker` normalised. `top_k=11` (and `top_k=50`) validates, `retrieve` is called with `top_k=10` (spy), and exactly one `top_k_clamped` WARNING is logged with `requested_top_k` 11 (50) and `clamped_top_k=10`. `top_k=10` is passed through unchanged with no `top_k_clamped` log. `top_k=0` fails validation. `fiscal_year` logged and not passed to `retrieve` (spy). `retrieve` receives `top_k=input.top_k` with no multiplier |

### Integration tests (real PostgreSQL with pgvector, existing test DB fixtures; schema from `create_all`)
| Test | Verifies |
|---|---|
| `test_linear_and_passthrough_parity_with_v1` | Before S3 deletes the v1 code, S3's first commit records v1's ordered chunk ids for `top_k` 1, 5 and 10, with an FTS match and with FTS empty, on a fixed fixture corpus built without ties, into `tests/fixtures/retrieval_v1_parity.json`. With the default flags, v2 reproduces them (requirement 5) |
| `test_linear_fusion_scores` | `FUSION=linear`: `fusion_score` = alpha·cosine + (1−alpha)·`fts_norm`; with FTS empty, `fusion_score` = cosine; `rrf_*` fields are None |
| `test_network_guard_blocks_outbound` | A connection to a non-loopback address raises the guard's `RuntimeError`; the test database connection works |
| `test_e2e_mocked.py` | Requirement 108a (gates 2 and 3) |
| `test_rrf_scores_and_ranks` | With known embeddings and texts, each result's `rrf_score` equals `1/(60+dense_rank) + 1/(60+fts_rank)` (a missing side counts 0) and `rrf_rank` is 1..n |
| `test_rrf_ties_broken_by_chunk_id` | A dense-only chunk and an FTS-only chunk at the same leg rank tie; the order is by `chunk_id`, identical across 5 repeated calls |
| `test_or_fts_matches_partial_terms` | A chunk containing only 2 of 4 question content terms is in `trace.fts` with `FTS_MODE=or` and absent with `FTS_MODE=and` (the A22 case) |
| `test_cosine_for_fts_only_candidate` | An FTS-only candidate gets a non-null `similarity_score` equal to its cosine |
| `test_filters_ticker_and_form_type` | DB-backed (replaces the F7 mock test): documents for AAPL 10-K, AAPL 10-Q and MSFT 10-K ingested through `make_chunk` with columns set; `ticker="aapl"` returns only AAPL chunks; `form_type=10-K` only 10-K; both together only the AAPL 10-K |
| `test_tool_filter_end_to_end` | `DocumentRetrievalTool` with `ticker="AAPL", doc_type="10k"` against the DB returns only matching chunks, `top_k` respected |
| `test_result_count_rules` | `top_k=20` → ≤ `RERANK_MAX`; `top_k=1` → 1; floor drops below-floor chunks but keeps `RERANK_MIN`; floor ignored on fallback |
| `test_prefix_property` | `FUSION=rrf`, passthrough: the results of `top_k=3` are a prefix of `top_k=10` |
| `test_single_session_used` | `retrieve` issues exactly 2 statements on the injected session (3 on first call), and `AsyncSessionFactory` is never called (patched to raise) |
| `test_forced_timeout_falls_back_and_traces` | Provider mock sleeps 0.05 s with `RERANK_TIMEOUT_S=0.01`: `rerank_mode="fallback"`, `rerank_error="timeout"`, `rerank_attempts=1`, the step returns within `RERANK_TIMEOUT_S` + tolerance, `final` ids = `merged` prefix, `rerank_score` None on all results |
| `test_circuit_open_mode` | After 5 forced failures, the 6th call's trace has `rerank_mode="circuit_open"` and the provider mock was not called |
| `test_trace_holds_no_content_or_query` (extended) | No chunk text, query text, FTS term or vector appears in `trace.model_dump_json()` or in span payloads, including the rerank fields |
| `test_spans_parent_and_three_children_metadata_only` | Replaces the five-children test |
| `test_ingestion_writes_filter_columns` | `ingest_document` sets `ticker` (upper-cased) and `form_type` on every chunk |
| Eval harness tests | The k10 call has `return_trace=True` and k5 never has it. `ann_truncated` uses `dense_k`. Pool diagnostics come from `trace.merged`. `--include-unanswerable` sends unanswerable questions only with the flag. Replay passes `ticker`/`doc_type` and not `fiscal_year`. `check_results` accepts a Phase 0 (schema 1) file and each new version's file, and rejects a new-version file missing a new key. `config_snapshot` contains every requirement-81 key and no vendor key value. `--offline` writes `config.offline = true`, constructs no OpenAI client, and `check_results` rejects the file |
| `test_migrations.py` round trip | Creates a scratch database `fincopilot_migtest_<random>` on the test server, runs `alembic upgrade head`, inserts a document and chunk at `0011` (via `alembic upgrade 0011` first, then insert, then upgrade) and checks the backfill, runs `alembic downgrade 0011` and checks columns and index are gone, runs `upgrade head` again, then drops the database. Runs Alembic as a subprocess with `DATABASE_URL` set to the scratch database (`alembic/env.py:18-22` reads it). `CREATEDB` is assumed available on the local test server (R8). If the role lacks it, the test is skipped with that reason, and S2's gate is a recorded manual round trip (commands and output in the S2 commit message) |

### Manual verification (no live calls, D12)
1. **S2:** run `alembic upgrade head` on `fincopilot_p1_eval` (requirement 2a). Then check:
   - `\d document_chunks` shows `ticker`, `form_type` and `ix_document_chunks_conv_ticker_form`.
   - `SELECT count(*) FROM document_chunks WHERE ticker IS NULL` returns 0 for the seeded corpus.
   - `python -m evals.seed_corpus seed` against that copy reports that it is already seeded, and the manifest still verifies.
2. **S3:** an offline smoke run's `config.explain.dense_leg` and `uses_hnsw` are recorded. EXPLAIN uses a constant vector and makes no OpenAI call. `ann_truncated` on real queries is M9.
3. **S5:** start the API with `RERANK_PROVIDER=local` in a venv without the extra. The process exits with the requirement 24 message. With `RERANK_PROVIDER=voyage` and no key, it exits with the key message.
4. **S8:** run the offline smoke gate (requirement 106) for each flag combination and record it in `phase1-exit.md`.

The UI chat check, real-query EXPLAIN and ANN checks, and every eval run move to Deferred measurements.

---

## Deferred measurements (final measurement session, D12)
These run once, after the code of all RAG v2 phases is complete, in one session with live OpenAI and vendor access. The session follows these rules:
- **Preconditions.** The full test suite and the offline gates pass on the final code. The golden database is seeded with live embeddings at the start of the session. Later phases (for example the Phase 2 parser) change chunk text, so the corpus is reseeded and golden quotes are re-checked first.
- **Same conditions for every rung.** All rungs run on the same seeded database in the same session, in the order M1 → M6. Each rung is selected by environment variables only, and each run is a separate process.
- **Records.** Each measurement records its result file names, date, model ids, and the vendor terms check (D9).

| ID | Moved from | Measurement | Configuration | Output | Decision rule |
|---|---|---|---|---|---|
| M1 | S1 baseline runs (old req 6) | Baseline, 3 golden runs | `FUSION=linear`, `FTS_MODE=and`, `RERANK_PROVIDER=passthrough` | "Phase 1 baseline" section of `docs/evals/baseline.md`: per run `ndcg@10`, `hit@5`, `mrr@5`, `fts_stage_coverage`, `merged_stage_coverage`, retrieval p50/p95 (requirement 95); the mean and range of each | A mean that differs from the Phase 0 cross-check @5 values (Hit@5 0.558, MRR@5 0.485, nDCG@5 0.504, evidence_coverage@5 0.625; see Baseline numbers) by more than M1's range is investigated before M2 |
| M2 | new rung | RRF fusion, 3 runs | `rrf`, `and`, `passthrough` | `phase1-exit.md` | Informational rung of the ladder |
| M3 | S4 keep/revert (old req 7) | FTS OR, 3 runs | `rrf`, `or`, `passthrough` | `phase1-exit.md` | Keep `or` only if mean `fts_stage_coverage` > M2's and mean `hit@5` ≥ M2's mean − M2's `hit@5` range. Otherwise `FTS_MODE=and` for all later rungs and production |
| M4 | S6 bake-off (old reqs 92–94, 96) | Vendor bake-off, 3 runs per candidate | `rrf`, `FTS_MODE` from M3, and per candidate (R7): Cohere Rerank 5 Fast; Voyage rerank-3; Voyage rerank-3-lite; Voyage rerank-2.5-lite (cheap fallback); `passthrough` (the control, reusing M3's runs); `local` cross-encoder (offline comparison point, dev venv with the `rerank-local` extra, `APP_ENV` not `production`) | `docs/evals/rerank-bakeoff.md`: per configuration, mean and range of `ndcg@10`, `hit@5`, `mrr@5`; p50/p95 retrieval+rerank latency (requirement 95); fallback and `circuit_open` counts; cost per 1,000 queries from the vendor's billing unit × the 50-document request at list price (with the date read); result file names | Only hosted candidates are eligible. Among those with p95 < 600 ms and zero fallback/`circuit_open` calls, pick the highest mean `ndcg@10`. If the top two differ by less than the larger of their `ndcg@10` ranges, pick the cheaper. Drop a candidate whose terms do not exclude training (D9) or whose model id cannot be confirmed |
| M5 | S7 floor calibration (old req 97) | Floor calibration, 1 run with `--include-unanswerable` | M4 winner | `docs/evals/rerank-floor.md`: `calibrate_floor.py` output | `RERANK_FLOOR` = the proposed floor, or None if it would drop more than 5% of answerable best-relevant chunks |
| M6 | exit gate 1 (old req 105) | Quality gate, 3 golden runs | M4 winner with the M5 floor | `phase1-exit.md` | The lowest of the 3 `ndcg@10` values > the highest of the 3 M1 values (R3) |
| M7 | old reqs 103, 106 | Latency gates | M1, M3 and M6 runs | `phase1-exit.md` | M3 retrieval p95 ≤ M1 p95 + 50 ms. M6 retrieval+rerank p95 < 600 ms, eval environment, embedding excluded (R6) |
| M8 | exit gate 3, live (old req 107) | Forced timeout against the real vendor | M4 winner, `RERANK_TIMEOUT_S=0.001`, `--smoke` | `phase1-exit.md` | Exits 0. Every `top_k=10` trace has `rerank_mode="fallback"` and `rerank_error="timeout"`, and `final` is a prefix of `merged` |
| M9 | old manual step 2 | EXPLAIN and ANN truncation on real queries | M1 and M6 config snapshots | `phase1-exit.md` | Record `uses_hnsw` and `ann_truncated_count` |
| M10 | old manual step 4 | One UI chat | M6 configuration | `phase1-exit.md` | The relevance badge is in the cosine range, and the LangSmith spans carry no text |
| M11 | new | Choose production flags | M3–M7 | `phase1-exit.md` | `FUSION`, `FTS_MODE`, `RERANK_PROVIDER`/`RERANK_MODEL` and `RERANK_FLOOR` for the switch-over (requirements 115–117). If M6 or M7 fails, production stays on the defaults and the failure is recorded |

---

## Observability

### Log events (structlog)
| Event | Level | Fields |
|---|---|---|
| `retrieval_called` | DEBUG | unchanged, plus `ticker_filter: bool`, `form_type_filter: bool` |
| `retrieval_complete` | DEBUG | `results_count`, `dense_count`, `fts_count`, `fts_term_count`, `fused_count`, `rerank_mode`, `rerank_provider`, `floor_dropped`, `latency_ms` |
| `retrieval_missing_cosine` | WARNING | `chunk_id` |
| `hnsw_iterative_scan_unavailable` | WARNING (once per process, at startup detection) | `pgvector_version` |
| `pgvector_version_detected` | INFO (at startup) | `pgvector_version`, `iterative_scan` |
| `rerank_applied` | DEBUG | `provider`, `model`, `input_count`, `output_count`, `latency_ms` |
| `rerank_failed` | WARNING | `provider`, `model`, `error`, `attempts` |
| `rerank_circuit_opened` / `_half_open` / `_closed` | WARNING / INFO / INFO | `provider`, `model` |
| `rerank_config_invalid` | CRITICAL | `message` |
| `document_retrieval_filter_ignored` | INFO | `filter`, `reason` |
| `document_retrieval_filters` | DEBUG | `ticker`, `doc_type`, `doc_ids` (booleans), `result_count` |
| `top_k_clamped` | WARNING | `requested_top_k`, `clamped_top_k` |

Removed: `hybrid_search_applied`, `fts_query_failed`, `reranker_applied` (with `query_preview`), `reranker_failed`, `reranker_load_failed`, `document_retrieval_filtered`.

### Traces
- LangSmith: `retrieval` with children `retrieval.embed`, `retrieval.search` and `retrieval.rerank`, metadata only (requirements 100 and 111).
- `RetrievalTrace` v2 (requirements 75–77), used by the eval harness.

### Healthy state
- `rerank_mode="applied"` on more than 99% of calls once a vendor is enabled; `rerank_failed` rare; no `rerank_circuit_opened`.
- `fts_term_count ≥ 1` and `fts_count ≥ 1` for most analyst questions.
- `dense_count` = min(100, chunks in scope) (no ANN truncation).
- Retrieval+rerank p95 < 600 ms.

### Unhealthy state
- Repeated `rerank_circuit_opened`: vendor outage or bad key. Users get fused order (degraded, but working).
- `rerank_failed` with `error="http_4xx"`: configuration error (key or model). Fix the env; the breaker limits call volume.
- `dense_count` well below min(100, chunks in scope) with `uses_hnsw=true`: `ef_search` or iterative scan not in effect.
- `fts_count = 0` on most calls: the stoplist or tokeniser is removing content terms; compare `fts_stage_coverage` against S4's run.
- `document_retrieval_filter_ignored` with `reason="unrecognised"` often: the LLM is sending free-text doc types; consider prompt guidance (Phase 3).

---

## Risks and open questions

### Risks
- **Latency budget.** Sending 50 chunks of about 800 tokens (≈ 40k tokens) per query to a hosted reranker may not fit p95 < 600 ms on top of two SQL round trips. If no candidate passes, lowering `RERANK_CANDIDATES` is a setting change, but it is a new decision (D-level), not an implementation choice.
- **A failing vendor still costs up to 1.5 s per retrieval** before fallback (R4), until the breaker opens.
- **Backfill cost in production.** Each updated row is rewritten, including its HNSW and GIN index entries. Production row counts are unknown, so time the migration on a production-sized copy before deploying.
- **The HNSW ORDER BY cannot include `chunk_id`** without losing the index, so ties at the 100th dense position can still vary in production (accepted, R2). Eval runs use an exact scan at the current corpus size (`uses_hnsw=false`); if a larger corpus flips that, the config snapshot shows it.
- **Stoplist overfitting.** A stoplist tuned on golden questions can inflate eval gains. The static list in requirement 53 is fixed in S4, before any golden run, and must not be edited in response to golden results in the final session.
- **OR FTS noise.** Even with the stoplist, `ts_rank_cd` without IDF can surface long chunks dense with common terms. M3's keep rule bounds the damage, and `FTS_MODE=and` stays available.
- **Vendor nondeterminism and drift.** Hosted model versions can change silently. The bake-off records the model id and date; M6 re-runs the chosen configuration.
- **Late discovery (D12).** With no live runs until the end, a quality regression or a vendor API mismatch (request shape, size limits, model ids) is found only in the final session, after later phases have built on Phase 1. Mitigations: the defaults reproduce Phase 0 (requirement 5), every change can be switched off by a flag, and providers are written against vendor docs (requirement 16). But real vendor responses are first seen in M4.
- **Fake signals are not quality signals.** `fake_embed` and the overlap reranker test plumbing only. Passing the code gate says nothing about retrieval quality.
- **Shared database.** The Phase 0 session's eval database must not be migrated or reseeded by Phase 1 (requirement 2a).
- **Corpus drift before the final session.** Later phases that change chunk text force a reseed before M1. The baseline rung is then measured on the new chunks and compares with Phase 0's own numbers only as a cross-check.
- **Run-to-run variance from embeddings.** OpenAI embeddings are not bit-stable, so the 3-run min/max gate is conservative by design.
- **Tool `top_k` clamping.** A plan step asking for more than 10 chunks gets at most 10 (R11). The `top_k_clamped` warning makes this visible; frequent warnings mean plans want more context than Phase 1 returns.
- **Model ids not yet verified.** The R7 model names (for example Cohere Rerank 5 Fast, Voyage rerank-3) are taken from the review. A candidate whose id cannot be confirmed in vendor docs at implementation is dropped from the bake-off, and the reason is recorded.

### Decisions deferred
- `fiscal_year` filter and its data source (Phase 2).
- Abstention driven by retrieval scores (P0 F14): Phase 3 (R5).
- BM25 extension (stretch).
- A company-name source for the FTS stoplist (R1).
- Production values of `FUSION`, `FTS_MODE` and `RERANK_*` (M11), and every measurement in Deferred measurements (D12).

### Open questions
None. The draft's 11 open questions were closed by the spec review of 2026-12-10 (R1–R11 in Background).
