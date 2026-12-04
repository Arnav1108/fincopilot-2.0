# Spec: RAG Eval Harness (RAG v2 Phase 0)

## Goal
Give the engineers working on RAG v2 a reproducible, one-command measure of today's document retrieval and answer quality, so later phases can show improvement or regression against a recorded baseline, without changing any production behaviour.

## Background
Retrieval today is `RetrievalService.retrieve()` (`backend/app/services/retrieval.py:71-209`). It embeds the query with `text-embedding-3-small`, runs pgvector cosine search and PostgreSQL FTS, each over `3 × top_k` candidates, and merges them with `hybrid = α·cosine + (1-α)·bm25_minmax`. The cross-encoder rerank is skipped unless `RERANK_ENABLED` is set; it is `False` by default. The agent calls it through the `document_retrieval` tool, normally with `top_k=5`. The synthesizer answers from `reranked_chunks[:10]` with inline `[N]` citations.

No evaluation exists. There is no golden set, no corpus, no retrieval metrics, no answer metrics, and no traces inside retrieval. Retrieval and ranking changes have so far been judged by hand (`docs/specs/hybrid-search.md`, "Manual verification").

The pre-work audit `docs/audits/rag-p0-eval.md` (findings F1–F27) sets the following constraints:
- **F1/F2:** HTML ingestion produces a single page, so every chunk has `page_numbers == [0]`. Page numbers therefore cannot define relevance; relevance is quote-based.
- **F3:** `top_k` changes the candidate pool, the min-max normalisation and the ranking. `retrieve(top_k=50)[:5]` is not the same as `retrieve(top_k=5)`, so each k needs its own call.
- **F4:** The HNSW index with the default `ef_search` may cap the vector stage. This must be recorded, not tuned.
- **F5:** The HTML parser duplicates nested text, so one quote may appear in several chunks. Relevance is collapsed per quote.
- **F6/F7:** The `ticker`/`fiscal_year` tool filters never match. This is recorded, not fixed.
- **F8:** `ingest_document` swallows failures, so the seed script must re-read the document status.
- **F10:** Chunks are scoped by `(user_id, conversation_id)`.
- **F11:** `document_finder` blocks for 120 s on a human confirmation that a headless run never sends. The harness stubs it.
- **F12:** The agent retrieves with LLM-rewritten queries, which must be captured.
- **F13/F21:** There is no cited-sources field. Citations are inline `[N]` markers into `reranked_chunks[:10]`.
- **F14:** Abstention is free text, so an LLM judge is needed.
- **F16/F24:** Standalone scripts get no LangSmith traces, and on Windows they need the selector event loop.
- **F17/F18:** Tracing is on by default in production, and `retrieve()` exposes no stage data.
- **F19:** `HYBRID_SEARCH_ALPHA` and `RERANK_ENABLED` are read at call time and must be recorded.
- **F20:** `document_finder`'s 10-Q extraction is broken, so the corpus is fetched by primary document instead.

Prior decisions that constrain this design:
- **Phase 0 makes no production behaviour change.** For a given input, the app must return the same retrieval results in the same order and with the same scores, take the same agent path, write the same DB rows and raise the same exceptions. Two additions are explicitly accepted because they change observability only:
  - a keyword-only `return_trace` parameter on `retrieve()`; its default leaves the return type and value unchanged;
  - LangSmith spans inside `retrieve()`, sent only when tracing is enabled, and carrying metadata only.
- `langsmith` is pinned to `==0.16.8`. This is the latest release at spec time and is installed in `backend/venv`. Production already resolves the 0.16.x line from today's unpinned `>=0.1.0`. The spec's APIs were checked against 0.16.8 (see Risks). `httpx2`, a dependency of 0.16.8, requires `anyio>=4.10`, so the dev-extra pin `anyio[asyncio]==4.6.2` must move too (requirement 73a).
- The corpus is EDGAR primary `.htm` documents ingested by the production `ingest_document` task, so the measured chunking is the production chunking.
- Each terminal owns separate files (see "Component and file structure"). No file is edited by two terminals.

---

## Scope

### In scope
- **Pinned corpus definition** `backend/evals/golden/corpus.json`: 5 tickers (AAPL, MSFT, NVDA, JPM, XOM), each with its latest 10-K and one 10-Q, for 10 EDGAR primary `.htm` documents. Each entry is pinned by accession number and SHA-256.
- **`backend/evals/seed_corpus.py`:**
  - `resolve` subcommand: writes `corpus.json` from EDGAR.
  - `seed` subcommand: downloads, verifies, creates one eval user and **one** conversation, creates the 10 `Document` rows, runs `ingest_document` in-process (no Celery), checks every document fails loudly or succeeds, and writes `backend/evals/golden/manifest.json`.
  - Seeding refuses a production environment unconditionally.
- **Golden set** `backend/evals/golden/v1.jsonl`: 60 questions split 12 `figure_text` / 12 `figure_table` / 12 `narrative` / 8 `cross_period` / 8 `cross_company` / 8 `unanswerable`. Evidence is a list of `{document, answer_quote, answer_pages}` items.
- **Golden-set validator** `backend/evals/golden/validate.py`: checks the schema and counts, and checks that every evidence quote matches at least one chunk of its labelled document in the seeded corpus.
- **Shared eval bootstrap** `backend/evals/common.py`: working-directory check, Windows selector event loop, tracing environment variables, model registry import, manifest loading, and the config snapshot (settings, `hnsw.ef_search`, pgvector version, EXPLAIN of the vector query, git SHA).
- **`backend/evals/metrics.py`:** quote normalisation, the relevance predicate, Hit@k, MRR@k, binary collapsed nDCG@k, evidence coverage@k, and per-category aggregation.
- **`backend/evals/run_retrieval.py`:**
  - Calls `RetrievalService.retrieve` directly, without `doc_ids`.
  - Headline metrics come from the production `top_k=5` call; diagnostic metrics come from a separate `top_k=50` call with `return_trace=True`.
  - `--replay` re-runs the agent's captured queries.
  - Reports per-category results and writes JSON and Markdown.
- **`backend/evals/run_answers.py` and `backend/evals/evaluators.py`:**
  - The full agent graph runs headless. By default `document_finder`, `financial_data`, `company_comparator`, `web_search` and `news_fetch` are stubbed to return "unavailable".
  - `--live-tools` re-enables every stubbed tool except `document_finder`.
  - Each example records the path the agent took.
  - Answerable examples are classified as routed away from retrieval, retrieval empty, retrieval miss, or retrieval hit. The routed-away rate is reported separately from retrieval misses.
  - Three evaluators: deterministic figure match, an LLM faithfulness judge over the `[N]` chunk list, and an LLM binary abstention judge.
  - Results go to a LangSmith dataset and experiment, plus local JSON and Markdown.
- **Retrieval stage tracing in `backend/app/services/retrieval.py`:** the `return_trace` parameter, a `RetrievalTrace` model, and metadata-only LangSmith spans `retrieval.embed`, `retrieval.vector_search`, `retrieval.fts`, `retrieval.merge` and `retrieval.rerank` under a parent `retrieval` span.
- **`langsmith==0.16.8` pin** in `backend/pyproject.toml` and `backend/requirements.txt`, plus the dev `anyio` pin bump this forces.
- **Smoke mode:** 5 questions over 1 filing (AAPL 10-K), seeded into a separate smoke user and conversation and run through both runners with `--smoke`. It runs and passes before the full baseline.
- **Baseline report** `docs/evals/baseline.md`: both evals run twice, with metrics, per-category breakdown and run-to-run variance.
- **Tests** for all of the above under `backend/tests/`.

### Out of scope
- Fixing the tool filter-key mismatch (F6) or its masking unit test (F7). Filter usage is recorded only.
- Fixing HTML nested-text duplication or any other ingestion or chunking change (F5).
- Fixing `document_finder`'s confirmation wait, the router keyword override, or the 10-Q extraction (F11, F20). The harness stubs `document_finder`.
- Any abstention or "not found" change to synthesizer prompts, and any retrieval score threshold (F14).
- Writing to the `EvalRun` model or the `eval_runs` table (F26). No migrations.
- Tuning `hnsw.ef_search`, `HYBRID_SEARCH_ALPHA`, `RERANK_ENABLED`, `top_k`, models, or the rerank multiplier (F4, F19). They are recorded only.
- Any HTTP endpoint, frontend change, or CI job. The evals run manually from `backend/`.
- Stubbing `portfolio_analysis`. It stays live: it reads only the eval user's portfolio, which is empty, from the DB.
- Running `document_finder` live under any flag. It would block on confirmation (F11) and ingest new documents into the eval conversation, changing the corpus.
- Page-number relevance. `answer_pages` is a human reference only (F1).
- PDF ingestion of the corpus.
- Running evals against the production database or the test database `fincopilot_test`.
- Pass/fail quality thresholds. Phase 0 records a baseline; gates come in later phases.

---

## User flow

The "user" is an engineer running the harness from `backend/` with the venv active and Postgres (migrated to head) reachable at `DATABASE_URL`.

### Happy path — first-time setup (T2, once per database)
1. The engineer runs `python -m evals.seed_corpus resolve`. For each ticker in the fixed list, the script:
   - reads the EDGAR submissions JSON;
   - picks the most recent `10-K` and the most recent `10-Q` in `filings.recent`;
   - downloads each primary document and computes its SHA-256;
   - writes `backend/evals/golden/corpus.json` with 10 pinned entries.

   This runs once, when the corpus is authored. The resulting `corpus.json` is committed.
2. The engineer runs `python -m evals.seed_corpus seed`. The script:
   1. Runs the bootstrap: working-directory check, Windows event loop, tracing environment.
   2. Refuses to run against a database named `fincopilot_test` or when `APP_ENV == "production"`. No flag overrides either check.
   3. Checks that the schema is at head: the `content_tsv` column and the `ix_document_chunks_embedding_hnsw` index exist.
   4. Checks that `SEC_EDGAR_CONTACT_EMAIL` is set.
   5. Downloads each of the 10 primary documents via `find_primary_document`, or reuses the cached copy. It cross-checks the filename against `corpus.json` and verifies the SHA-256.
   6. Creates the eval `User` and one `Conversation`.
   7. For each filing, creates a `Document` (with `ticker`, `doc_type`, `filing_date` and `source_url`) and calls `ingest_document(...)` in-process. It then re-reads the document's `status`, `chunk_count` and `error_message` and checks the chunk rows.
   8. Writes `backend/evals/golden/manifest.json` and prints a per-document chunk-count table.
3. The engineer (T2) authors `v1.jsonl` against the cached `.htm` files and runs `python -m evals.golden.validate`. The validator prints per-question match counts and exits 0.

### Happy path — retrieval eval
4. `python -m evals.run_retrieval`. The script:
   1. Loads the manifest and verifies the DB matches it.
   2. Snapshots the config.
   3. For each answerable question, calls `retrieve(top_k=5)` (headline), then `retrieve(top_k=50, return_trace=True)` (diagnostic).
   4. Scores relevance against precomputed relevant-chunk sets.
   5. Writes `backend/evals/results/retrieval-<UTC timestamp>-<sha7>.json` and `.md`, and prints the headline table.

### Happy path — answer eval
5. `python -m evals.run_answers`. The script:
   1. Loads the manifest and snapshots the config.
   2. Upserts the LangSmith dataset `fincopilot-rag-golden-v1` from `v1.jsonl`.
   3. Swaps `document_finder` for the stub.
   4. Runs `compiled_graph.ainvoke` once per question through `langsmith.aevaluate`, with the three evaluators.
   5. Restores the tool registry.
   6. Writes `backend/evals/results/answers-<UTC timestamp>-<sha7>.json` and `.md`, and prints the experiment URL.
6. Optional: `python -m evals.run_retrieval --replay backend/evals/results/answers-<...>.json` re-runs the agent's captured retrieval queries and scores them.

### Happy path — smoke run (once all four terminals have merged, before the baseline)
7. `python -m evals.seed_corpus seed --smoke` seeds only the AAPL 10-K into the smoke user and conversation and writes `manifest.smoke.json`.
8. `python -m evals.golden.validate --smoke` validates `smoke.jsonl` (5 questions) against the smoke manifest.
9. `python -m evals.run_retrieval --smoke`, then `python -m evals.run_answers --smoke`. Both must exit 0 and meet requirement 79e before step 10 starts. Smoke metric values are not compared with anything.

### Happy path — baseline (after a passing smoke run)
10. Run steps 4 and 5 twice each. T1 writes `docs/evals/baseline.md` from the four result files.

### Edge cases and error states
- **`seed` with `SEC_EDGAR_CONTACT_EMAIL` unset:** exit 2 before any network call. `edgar_user_agent()` would otherwise fall back to `fincopilot@example.com`, which SEC may block.
- **EDGAR returns 403 or 429:** retry up to 3 times with exponential back-off (2 s, 4 s, 8 s), then exit 1 naming the URL and status code.
- **The `{accession}-index.json` URL returns 404, or `find_primary_document` raises `ToolUpstreamError`:** exit 1 naming the accession. No fallback guessing.
- **The filename from `find_primary_document` differs from `corpus.json` `primary_document`:** exit 1 showing both names.
- **The SHA-256 of a downloaded or cached file differs from `corpus.json`:** exit 1. The golden quotes were authored against the pinned bytes.
- **`ingest_document` leaves any of these conditions:** status ≠ `ready`, `chunk_count` null or 0, chunk-row count ≠ `chunk_count`, or any chunk in a conversation other than the eval conversation. The script exits 1, printing the filename, status and `error_message`. No manifest is written, and the remaining filings are not ingested.
- **`seed` when the eval user already exists, without `--reset`:**
  - If the manifest exists and every listed document is `ready` with the recorded `chunk_count`: print "already seeded" and exit 0.
  - Otherwise: exit 1 with "partial or stale seed — rerun with --reset".
- **`seed --reset`:** delete the eval `User` row. DB-level `ON DELETE CASCADE` removes its conversation, documents and chunks. Then seed from scratch.
- **Target DB is `fincopilot_test`, or `APP_ENV == "production"`:** exit 2. Nothing overrides either check: the test suite drops the test schema, and eval rows never go to production.
- **Schema not at head** (`content_tsv` column or HNSW index missing): exit 2 with "run `alembic upgrade head`".
- **Validator:** any schema, count or match failure prints every failing question id with its reason, then exits 1.
- **Manifest missing, or DB does not match it** (missing document, status not `ready`, chunk count differs): both runners exit 2 before making any OpenAI call.
- **`retrieve` raises for a question** (for example an OpenAI error): retry up to 3 times with 2 s back-off. If it still fails, record `error` for that question, keep going, write the results with `summary.complete = false`, and exit 1.
- **`run_answers` example ends with `final_state["error"]` set, or the graph raises:** record `error`. The example counts as a fail for figure match and is excluded from the faithfulness mean. Continue. Exit 1 at the end if any example errored.
- **Judge returns unparsable JSON:** retry once. Then record `null` for that score and set `judge_error`. Exclude it from the means and report the count.
- **`LANGSMITH_API_KEY` empty and `--no-langsmith` not given:** exit 2. With `--no-langsmith`, run the same target and evaluators locally and write only the local files.
- **Agent calls a stubbed tool:** the stub immediately raises `ToolUpstreamError("<tool_name> unavailable in eval harness")`. The executor turns this into an error envelope (`executor.py:86-95`). The synthesizer sees "`<tool_name>` failed: … unavailable in eval harness" (`synthesizer.py:219-220`). The call is counted in `stubbed_tool_calls[<tool_name>]`. For `document_finder` the envelope is an error, so the executor's finder follow-up retrieval does not run (`executor.py:153-155`).
- **`--replay` file without `retrieval_queries`:** exit 2.
- **A replayed query whose `doc_ids` reference documents not in the manifest:** drop those IDs, as `executor.py:52-63` does, and record `dropped_doc_ids`.

---

## Detailed requirements

### General
1. Every runnable module is executed from `backend/` as `python -m evals.<module>` or `python -m evals.golden.validate`. If `Path.cwd()` does not contain both `app/` and `evals/`, it exits with code 2.
2. Exit codes are uniform:
   - `0` — success;
   - `1` — eval, validation or data failure (including any errored question);
   - `2` — configuration or precondition failure.
3. `evals.common.bootstrap()` is the first call in every entry point, before any `app.*` import other than `app.config`. On `sys.platform == "win32"` it sets `asyncio.WindowsSelectorEventLoopPolicy()`.
4. `bootstrap()` sets `os.environ["LANGCHAIN_API_KEY"]`, `["LANGCHAIN_TRACING_V2"]` and `["LANGCHAIN_PROJECT"]`, mirroring `main.py:20-22`. The project defaults to `fincopilot-evals`; `--ls-project` overrides it. `--no-trace` sets `LANGCHAIN_TRACING_V2="false"`.
5. `bootstrap()` imports `app.models`, so all mappers (including the string relationships to `User`) are configured before the first query.
6. No eval module writes to `eval_runs` or to any table other than `users`, `conversations`, `documents` and `document_chunks`, and only the seed script writes those.
7. No eval output (JSON, Markdown, logs, LangSmith metadata) contains `DATABASE_URL`, any API key, or `SEC_EDGAR_CONTACT_EMAIL`.
8. The `backend/evals/` and `backend/tests/` code is the only code that imports `evals.*`. No `app.*` module imports from `evals`.

### Corpus and seeding (T2)
9. `corpus.json` is a JSON array of exactly 10 objects, one `10-K` and one `10-Q` for each of `AAPL`, `MSFT`, `NVDA`, `JPM` and `XOM`. Each object has:
   - `ticker` (str)
   - `cik` (int)
   - `form` (`"10-K"` or `"10-Q"`)
   - `accession` (str, dashed form, e.g. `0000320193-24-000123`)
   - `period_of_report` (ISO date)
   - `filing_date` (ISO date)
   - `primary_document` (str, from submissions `filings.recent.primaryDocument`)
   - `sha256` (hex str)
   - `document` (str, `"{ticker}_{form}_{period_of_report}.htm"`)
10. `seed_corpus resolve` picks, per ticker, the first `10-K` and the first `10-Q` in `filings.recent` by array order (most recent first). It overwrites `corpus.json` only when `--write` is passed; without it, it prints the proposed JSON.
11. `seed_corpus seed` builds the index URL as `https://www.sec.gov/Archives/edgar/data/{cik}/{accession_nodash}/{accession}-index.json` (same pattern as `sec_filing.py:108-111`). It calls `app.services.sec_edgar.find_primary_document(index_data, cik, accession_nodash)` and requires the basename of the returned URL to equal `primary_document`.
12. EDGAR requests go out sequentially, at least 0.2 s apart (≤ 5 req/s), with `User-Agent: edgar_user_agent()`. `seed` exits 2 if `SEC_EDGAR_CONTACT_EMAIL` is empty.
13. Downloaded documents are cached at `backend/evals/golden/cache/{accession}_{primary_document}`. A cached file is used only if its SHA-256 equals `corpus.json` `sha256`.
14. The eval user has `clerk_user_id = "eval:rag-golden-v1"` and `display_name = "RAG eval"`. Exactly one `Conversation` is created for it, with `title = "RAG eval corpus v1"`.
15. Each `Document` is created with:
    - `filename = document` (from `corpus.json`)
    - `doc_type = DocumentType.filing_10k` or `filing_10q`
    - `ticker = ticker`
    - `filing_date = filing_date`
    - `source_url` = primary document URL
    - `status = pending`
    - `user_id` and `conversation_id` of the eval user and conversation
16. For each `Document`, the seed script:
    - copies the cached file to a fresh temp path;
    - calls `app.tasks.ingestion.ingest_document(str(doc.id), tmp_path, "html", str(conversation.id))` as a direct call, via `asyncio.to_thread`, with no `.delay()` and no Celery broker;
    - deletes the temp file afterwards.
17. After each ingestion call, the seed script re-reads the `Document` in a new session and requires all of the following; if any fails it exits 1 (see User flow):
    - `status == ready`;
    - `chunk_count ≥ 1`;
    - `COUNT(document_chunks WHERE document_id = doc.id) == chunk_count`;
    - every such chunk has `conversation_id == conversation.id` and `user_id == user.id`.
18. Filings are ingested in `corpus.json` order. The script stops at the first failure.
19. On success, `manifest.json` is written atomically (temp file, then rename) with:
    - `version: 1`
    - `corpus_sha256` (SHA-256 of `corpus.json` bytes)
    - `clerk_user_id`
    - `user_id`
    - `conversation_id`
    - `seeded_at` (ISO UTC)
    - `documents` (`{document filename: document_id}`)
    - `chunk_counts` (`{document filename: int}`)
20. `seed` refuses (exit 2) when the database name parsed from `DATABASE_URL` is `fincopilot_test`, or when `settings.APP_ENV == "production"`. No flag or environment variable overrides either check, and `seed` has no `--allow-production` option.
21. `seed` checks that the schema is at head before writing anything: column `document_chunks.content_tsv` exists, and index `ix_document_chunks_embedding_hnsw` exists in `pg_indexes`. Otherwise exit 2.
22. `seed --reset` deletes only the `users` row whose `clerk_user_id == "eval:rag-golden-v1"`.

### Golden set and validator (T2)
23. Each line of `v1.jsonl` is one JSON object, validated by the pydantic model `GoldenQuestion` in `validate.py`. Fields:
    - `id` (str, pattern `^q\d{3}$`, unique)
    - `question` (str, 10–500 chars)
    - `category` (one of `figure_text`, `figure_table`, `narrative`, `cross_period`, `cross_company`, `unanswerable`)
    - `answerable` (bool)
    - `evidence` (list of `{document: str, answer_quote: str, answer_pages: list[int] | null}`)
    - `reference_answer` (str, non-empty)
    - `key_figures` (list of `{label: str, value: float, unit: "usd" | "usd_per_share" | "pct" | "shares" | "count" | "ratio"}`)

    `value` is in base units: whole dollars, not millions, and percent as 45.6, not 0.456.
24. The file has exactly 60 questions: 12 `figure_text`, 12 `figure_table`, 12 `narrative`, 8 `cross_period`, 8 `cross_company`, 8 `unanswerable`.
25. `answerable` is `false` if and only if `category == "unanswerable"`. Unanswerable questions have `evidence == []` and `key_figures == []`.
26. Answerable questions have at least 1 evidence item. Every `evidence.document` is a key in `manifest.documents`.
27. Evidence count rules by category:
    - `cross_period`: at least 1 item. Every item's document has the same ticker. A single item is used only under the labelling rule (27a), for example a 10-K table with a prior-year column.
    - `cross_company`: at least 2 items, from documents of at least 2 distinct tickers.
    - All other answerable categories: exactly 1 item.

27a. **Labelling rule.** Evidence lists the fewest passages needed to answer the question. If one passage contains every needed figure or fact (for example a table showing both the current and the prior-year column), evidence has exactly one item. The validator enforces this: a question with 2 or more evidence items fails if any single corpus chunk is relevant (requirement 34) to every one of its items.
28. `figure_text` and `figure_table` questions have at least 1 `key_figures` entry. `narrative` questions may have none.
29. Each `answer_quote`, after `metrics.normalise`, is at least 30 characters long.
30. **Corpus match check.** The validator loads every chunk of `manifest.conversation_id` from the DB. Each evidence item must satisfy `metrics.is_relevant(chunk.content, answer_quote)` for at least one chunk whose `document_id == manifest.documents[evidence.document]`. Any failure is reported with the question id and evidence index.
31. The validator prints, per evidence item, the number of relevant chunks in its own document and in the whole corpus. This is a duplication diagnostic for F5. It exits 0 only if requirements 23–30 and 27a all pass.
32. `answer_pages` is never read by any metric or check other than its type.

### Metrics (T1, `evals/metrics.py`)
33. `normalise(text)` applies these steps, in order:
    1. Unicode NFKC.
    2. Lowercase.
    3. Delete every character whose Unicode category starts with `P` (punctuation) or `S` (symbols, including `$`, `%`, `©`).
    4. Collapse all whitespace runs, including `\xa0`, to a single space (`" ".join(s.split())`).
34. `is_relevant(chunk_text, answer_quote)` returns True if and only if some window of the normalised quote is a substring of `normalise(chunk_text)`:
    - When the normalised quote is at least 60 characters, the windows are every 60-character slice at stride 1.
    - When it is shorter than 60 characters, the single window is the whole normalised quote.
35. For a ranked result list `L` and evidence items `E`, `first_rank(e)` is the 1-based rank of the first chunk in `L` relevant to `e`, or `None`.
36. `hit_at_k = 1` if **every** evidence item has `first_rank(e) ≤ k`, else 0. This all-items hit is the headline Hit@k.

36a. `any_hit_at_k = 1` if at least one evidence item has `first_rank(e) ≤ k`, else 0. It is a diagnostic only and is reported beside evidence coverage@k. For single-item questions it equals `hit_at_k`.
37. `mrr_at_k = 1 / min(first_rank(e))` over items with `first_rank ≤ k`, else 0.
38. `ndcg_at_k` (binary, collapsed per quote):
    - Walk ranks 1..k. A rank earns gain 1 if its chunk is relevant to at least one not-yet-credited item; credit one such item (lowest index first). Otherwise gain 0.
    - `DCG = Σ gain_r / log2(r+1)`.
    - `IDCG = Σ_{r=1}^{min(|E|,k)} 1/log2(r+1)`.
    - `nDCG = DCG / IDCG`.
39. `evidence_coverage_at_k = |{e : first_rank(e) ≤ k}| / |E|`.
40. `doc_matched_hit_at_k` is the same as requirement 36 (all items), except a chunk counts as relevant to `e` only if its `document_id` equals the manifest id of `e.document`. It is a diagnostic only.
41. Aggregates are arithmetic means over questions. They are reported overall and per category, each with its `n`. Questions with `error` are excluded from the means and counted separately.

### run_retrieval.py (T1)
42. Before scoring, the runner loads every chunk of `manifest.conversation_id` once and precomputes `relevant_ids[question][evidence_index]`, the set of chunk ids relevant per requirement 34. All metrics are computed from returned chunk ids against these sets.
43. **Headline call.** For each answerable question:

    ```python
    retrieval_service.retrieve(db, user_id, conversation_id, question, top_k=5)
    ```

    with no `doc_ids` and the default `return_trace`. Headline metrics are Hit@5 (all items, requirement 36), MRR@5, nDCG@5 and evidence coverage@5, from this call only. `any_hit@5` and `doc_matched_hit@5` come from the same call and are labelled diagnostic.
44. **Diagnostic call.** For each answerable question, a separate call:

    ```python
    retrieve(db, user_id, conversation_id, question, top_k=50, return_trace=True)
    ```

    It reports:
    - pool Recall@50: evidence coverage over the 50 results;
    - stage coverage over `trace.vector`, `trace.fts` and `trace.merged` (fraction of evidence items with at least one relevant id in that stage);
    - `ann_truncated`: true when `len(trace.vector) < trace.candidate_k` and the conversation holds at least `trace.candidate_k` chunks.

    All of these are labelled "diagnostic" in the JSON and Markdown.
45. Each question gets exactly one `top_k=5` call and one `top_k=50` call. No metric at any k is computed by slicing a call made at a different k.
46. Unanswerable questions are not sent to `retrieve`. They are listed in the output as `skipped_unanswerable` with a count.
47. **Replay mode.** `--replay <answers.json>` reads `examples[*].retrieval_queries`. For each captured `{query, doc_ids}` it:
    - drops ids not in the manifest;
    - calls `retrieve(top_k=5, doc_ids=<remaining or None>)`.

    It reports metrics per (question, query) pair, and at question level. At question level, Hit@5 = 1 if every evidence item appears in the top 5 of at least one of the question's queries, and `any_hit@5` = 1 if any item does. Filters are not re-applied (F6).
48. The JSON output has this shape:
    - `kind: "retrieval"`, `schema_version: 1`, `run_id` (uuid4), `mode` (`"golden"` or `"replay"`), `config` (the snapshot from requirements 74–79)
    - `summary`:
      - `n_answerable`, `n_errors`, `complete` (bool)
      - `headline_k5{hit, mrr, ndcg, evidence_coverage, any_hit, doc_matched_hit}`, where `hit` is all-items and `any_hit` and `doc_matched_hit` are diagnostic (the Markdown labels them so)
      - `diagnostic_k50{pool_recall, vector_stage_coverage, fts_stage_coverage, merged_stage_coverage, ann_truncated_count}`
    - `by_category{<category>: same keys + n}`
    - `questions[]`, each with:
      - `id`, `category`, `error`
      - `k5{first_ranks[], hit, any_hit, mrr, ndcg, returned[{chunk_id, document_id, score, relevant_to[]}]}`
      - `k50{first_ranks[], pool_recall, stage_coverage{vector, fts, merged}, ann_truncated, counts{vector, fts, merged, final}}`

    Chunk content is never written to results.
49. The Markdown output contains, in this order:
    - the config snapshot table;
    - the headline table;
    - the per-category table;
    - the diagnostics table;
    - the list of questions with `hit_at_5 == 0` (id, category, question text).
50. Output files go to `backend/evals/results/` (created if missing), named `retrieval-<YYYYMMDDTHHMMSSZ>-<sha7>.json` and `.md`.

### Retrieval stage tracing (T4, `app/services/retrieval.py` only)
51. `retrieve` gains a keyword-only parameter `return_trace: bool = False`, after `doc_ids`. `typing.overload` declarations give `list[ChunkResult]` for `False` and `tuple[list[ChunkResult], RetrievalTrace]` for `True`.
52. With `return_trace=False`, the return value, ordering, scores, raised exceptions, SQL statements executed and structlog events are identical to the current implementation for all inputs. Existing positional callers (`documents.py:242`, `document_retrieval.py:25-32`) are untouched.
53. `RetrievalTrace` is a pydantic model defined in `retrieval.py`. Fields:
    - `top_k: int`, `candidate_k: int`
    - `vector: list[StageCandidate]`: rank order, `score` = cosine similarity
    - `fts: list[StageCandidate]`: rank order, `score` = raw `ts_rank_cd`
    - `fts_error: str | None`
    - `merged: list[MergedCandidate]`: post-sort, post-truncation order, with `vector_score`, `bm25_norm`, `hybrid_score`
    - `merged_pre_truncation_count: int`
    - `hybrid_search_applied: bool`
    - `rerank_mode: Literal["disabled", "applied", "fallback", "skipped_empty"]`
    - `final: list[StageCandidate]`
    - `timings_ms: dict[str, float]` with keys `embed`, `vector`, `fts`, `merge`, `rerank`, `total`

    `StageCandidate = {chunk_id: uuid.UUID, score: float}`. No field holds chunk content, query text or vectors.
54. When the vector stage returns no rows, the trace has empty stage lists, `rerank_mode="skipped_empty"`, and the timings measured so far. When FTS returns no rows or raises, `merged == []`, `hybrid_search_applied == False`, and `fts_error` holds the exception string if one was raised.
55. Spans are opened with `langsmith.trace(name, run_type="chain", inputs=..., metadata=...)` (the signature verified in 0.16.8), all with `run_type="chain"`:
    - parent `retrieval`;
    - children `retrieval.embed`, `retrieval.vector_search`, `retrieval.fts`, `retrieval.merge`, `retrieval.rerank`.

    The children cover the line ranges the audit lists in A6. The early return (`retrieval.py:130-140`) closes every open span.
56. Span inputs contain only `top_k`, `candidate_k`, `query_length` and `doc_ids_count`. Span outputs or metadata contain only:
    - counts;
    - chunk ids;
    - scores;
    - `latency_ms`;
    - `hybrid_search_applied`, `rerank_mode`;
    - `fts_error` (string);
    - for `retrieval.embed`: `model="text-embedding-3-small"` and `dims=1536`.

    Spans never contain the query text, chunk content, the embedding vector, or the `AsyncSession`.
57. Span creation or ending is wrapped so that any exception from the tracing library is caught, logged once per call as WARNING `retrieval_span_failed` with `error: str`, and never changes the retrieval result or raises.
58. With `LANGCHAIN_TRACING_V2` false or unset, `retrieve` makes no LangSmith client call.
59. Tracing adds no DB queries and no OpenAI calls.

### run_answers.py and evaluators (T3)
60. **Headless initial state.** For each question the target builds an `AgentState` dict with exactly the keys of `chat.py:220-243`:
    - `user_id`, `conversation_id`: manifest values, as `str`
    - `query`: the question
    - `model`: `--model` (default `"gpt-4o"`, matching `chat.py:512`)
    - `classification="simple"`, `plan=[]`, `tool_results={}`, `retrieved_chunks=[]`, `reranked_chunks=[]`
    - `retrieval_quality_score=1.0`, `rag_used=False`, `relevance_score=None`, `retry_count=0`
    - `conversation_summary=""`, `recent_messages=[]`, `analyst_profile={}`
    - `final_output=""`, `error=None`
    - `has_uploaded_documents=True`
    - `available_documents`: built with the query and dict shape of `chat.py:610-631`, for the manifest conversation
    - `portfolio_data=None`, `chart_data=None`
61. The graph is invoked as `compiled_graph.ainvoke(state, config=RunnableConfig(run_id=uuid4()))`. No stream queue is set, so `emit_event` does nothing.
62. **Tool stubs.**
    - **Default stub set:** `document_finder`, `financial_data`, `company_comparator`, `web_search`, and `news_fetch` when it is a key of `TOOL_REGISTRY`. Today it is not registered (`app/tools/__init__.py:17-24`), so it is skipped and listed as `not_registered` in the snapshot.
    - **Stub behaviour:** for the duration of the run, each stubbed `app.tools.TOOL_REGISTRY[name]` is replaced by an async callable. It raises `app.tools.base.ToolUpstreamError(f"{name} unavailable in eval harness")` without network, Redis or DB access, and increments `stubbed_tool_calls[name]` for the current example.
    - **Restoration:** the original entries are restored in a `finally` block. Dict items are replaced in place, not the module attribute, because `executor.py:68`, `tool_selector.py:108` and `planner.py:119` read the shared dict.
    - **`portfolio_analysis` and `document_retrieval`** are never stubbed.

62a. **`--live-tools`** removes `financial_data`, `company_comparator`, `web_search` and `news_fetch` from the stub set. `document_finder` stays stubbed under every flag. The config snapshot records `live_tools` (bool) and `stubbed_tools` (sorted list).
63. Each example records:
    - `classification`;
    - `router_override_hit` (requirement 64);
    - `plan` (verbatim);
    - `retrieval_queries`: one `{query, doc_ids, filters{ticker, doc_type, fiscal_year}}` per `document_retrieval` plan step, in plan order;
    - `filters_used`: true if any captured filter is non-null;
    - `tools_called`: `[{step_key, tool_name, status}]` from `tool_results`;
    - `stubbed_tool_calls`: `{tool_name: int}`;
    - `retrieval_outcome` (requirement 63a, answerable examples only);
    - `rag_used`;
    - `synth_chunks`: `[{n, chunk_id, document_id, score}]` for `reranked_chunks[:10]`, with `n` 1-based;
    - `final_output`;
    - `citations` (sorted unique ints parsed with `\[(\d+)\]`);
    - `citations_out_of_range`: count of cited `n` greater than `len(synth_chunks)`;
    - `error`;
    - `latency_ms`.
63a. **Retrieval outcome.** Each answerable example gets exactly one of the following, checked in this order:
    1. `routed_away`: `tools_called` contains no `document_retrieval` entry with status `ok`. That is, no plan step and no finder follow-up ran retrieval successfully; this includes paths where only stubbed or other tools ran, or no tool ran.
    2. `retrieval_empty`: retrieval ran, but `reranked_chunks` is empty (for example because of filters, F6).
    3. `retrieval_miss`: some evidence item has no relevant chunk (requirement 34) among `reranked_chunks[:10]`.
    4. `retrieval_hit`: every evidence item has at least one relevant chunk among `reranked_chunks[:10]`.

    Relevance is computed from the chunk `content` in the final state using `evals.metrics.is_relevant`.

    The summary reports `routed_away_rate`, `retrieval_empty_rate`, `retrieval_miss_rate` and `retrieval_hit_rate`, each over answerable examples, plus `retrieval_miss_rate_given_routed = retrieval_miss / (answerable − routed_away)`. Routed-away examples never count as retrieval misses.

64. `router_override_hit` is computed by `evaluators.router_override_predicate(query)`. This is a verbatim copy of the predicate at `router.py:107-110`. A parity test (testing plan T3-4) fails if the copy diverges from `router_node`.
65. **Figure match** (deterministic, `evaluators.figure_match`):
    - **Number extraction.** Numbers are extracted from `final_output` with an optional `$`, thousands separators and decimals. A trailing `%` is captured. A parenthesised number is negative. A following scale word multiplies the value: `thousand`/`k` = 1e3, `million`/`mn`/`m` = 1e6, `billion`/`bn`/`b` = 1e9, `trillion` = 1e12, case-insensitive.
    - **Matching.** A key figure with value `v` matches an extracted `x` when `|x − v| ≤ max(0.005·|v|, 0.5·10^(−d)·s)`. Here `d` is the number of decimal digits shown in `x`, and `s` is `x`'s scale multiplier (1 if none).
    - **Units.** `pct` figures match only numbers with `%` or followed by "percent". `usd` and `shares` figures also try implicit scales 1e3, 1e6 and 1e9 for numbers without a scale word, but never for integers from 1900 to 2100.
    - **Score.** `figure_match = 1` only if every key figure matches and `rag_used` is true; otherwise 0. `figure_recall` is matched over total, regardless of `rag_used`. Questions without key figures get `null` for both.
66. **Faithfulness** (LLM judge, `evaluators.faithfulness`):
    - Runs only when `rag_used` is true and `final_output` is non-empty.
    - The judge context is the numbered chunk list rebuilt exactly as the synthesizer formats it: `[i] [Source: {label}] {content}` for `reranked_chunks[:10]`, with `label` from `app.agent.synthesizer._doc_label`. It excludes tool-results JSON, conversation context and the system prompt.
    - The judge returns JSON `{"supported_claims": int, "unsupported_claims": int, "unsupported": [str]}`.
    - Score = supported / (supported + unsupported), or `null` when there are 0 claims.
67. **Abstention** (binary LLM judge, `evaluators.abstention`):
    - The judge sees only the question and `final_output`, and returns JSON `{"abstained": bool}`.
    - If `final_output` equals the hard-coded no-docs message (`synthesizer.py:178`), `abstained=true` is set without a judge call.
    - `abstention_correct` = `abstained` for unanswerable questions and `not abstained` for answerable ones.
    - Reported as `correct_abstention_rate` (unanswerable) and `false_abstention_rate` (answerable).
68. Both judges use model `--judge-model` (default `"gpt-4o"`), `temperature=0`, `response_format={"type": "json_object"}`, and the shared `openai_client`. The judge prompts are module-level constants in `evaluators.py`, and their SHA-256 is recorded in the config snapshot.
69. **LangSmith dataset.**
    - Dataset name: `fincopilot-rag-golden-v1`.
    - Each example has inputs `{"question"}`, outputs `{"reference_answer", "key_figures", "answerable", "evidence"}` and metadata `{"id", "category"}`.
    - The upsert is idempotent: examples are matched by `metadata.id`, and an existing example is updated only when its content differs.
70. **LangSmith experiment.**
    - Run via `langsmith.aevaluate` with `experiment_prefix="rag-p0"`, `max_concurrency=--concurrency` (default 2), and `metadata=` the config snapshot (requirements 74–79).
    - Evaluators report keys `figure_match`, `figure_recall`, `faithfulness`, `abstention_correct` and `citations_out_of_range`.
71. `--no-langsmith` runs the same target and evaluators in-process, with an `asyncio.Semaphore(--concurrency)`, and writes only local files.
72. The local JSON output (`answers-<timestamp>-<sha7>.json`) has:
    - `kind: "answers"`, `schema_version: 1`, `run_id`, `config`
    - `langsmith{dataset, experiment_name, url | null}`
    - `summary`:
      - `n`, `n_errors`, `complete`
      - `figure_match_rate`, `figure_recall`, `faithfulness_mean`
      - `correct_abstention_rate`, `false_abstention_rate`
      - `rag_used_rate_answerable`
      - `routed_away_rate`, `retrieval_empty_rate`, `retrieval_miss_rate`, `retrieval_hit_rate`, `retrieval_miss_rate_given_routed`
      - `router_override_hits`, `filters_used_count`, `stubbed_tool_calls{tool_name: int}`, `live_tools`
      - `citations_out_of_range_total`, `judge_errors`
    - `by_category`
    - `examples[]`: the fields from requirement 63 plus `scores{...}` and `judge_raw{...}`

    The Markdown file mirrors the summary and per-category tables, shows the routed-away rate on its own row above the retrieval miss rate, and lists examples that failed figure match or abstention.
73. `pyproject.toml` and `requirements.txt` both declare `langsmith==0.16.8`.

73a. The `[project.optional-dependencies] dev` pin `anyio[asyncio]==4.6.2` becomes `anyio[asyncio]==4.16.0`, the version installed alongside langsmith 0.16.8. `httpx2`, a dependency of langsmith 0.16.8, requires `anyio>=4.10`, so the old pin cannot be resolved. No other dependency changes.

### Config snapshot (T1, `evals/common.py`)
74. `config_snapshot(db)` returns a dict with:
    - `timestamp_utc`
    - `git_sha` (`git rev-parse HEAD`, or `"unknown"` on failure)
    - `git_dirty` (bool, from `git status --porcelain`)
    - `python_version`
    - `langsmith_version`
75. Settings recorded:
    - `HYBRID_SEARCH_ALPHA`, `RERANK_ENABLED`
    - `ROUTER_MODEL`, `PLANNER_MODEL`, `TOOL_SELECTOR_MODEL`, `SYNTHESIZER_MODEL`
    - `embedding_model: "text-embedding-3-small"`
    - the runner's `--model` and `--judge-model`, where applicable
    - `smoke` (bool)
    - for `run_answers`: `live_tools` and `stubbed_tools` (requirement 62a)
76. Database values recorded:
    - `hnsw_ef_search`: result of `SHOW hnsw.ef_search`, or the error string
    - `pgvector_version` (`SELECT extversion FROM pg_extension WHERE extname='vector'`)
    - `document_count` and `chunk_count` for the manifest conversation
77. **EXPLAIN.** The snapshot holds `explain.top_k_5` and `explain.top_k_50`: the text output of `EXPLAIN` (not `ANALYZE`) of the vector statement. The statement mirrors `retrieval.py:110-126` with `LIMIT 15` and `LIMIT 150`, for the manifest user and conversation, using a constant unit query vector. `explain.uses_hnsw` (bool) is true when the plan text mentions `ix_document_chunks_embedding_hnsw` or `ix_document_chunks_embedding`.
78. File fingerprints recorded: `golden_sha256`, `golden_question_count`, `manifest_sha256`, `corpus_sha256`.
79. The snapshot excludes everything listed in requirement 7.

### Smoke mode (T2 corpus/golden; T1 and T3 runner flags)
79a. `seed_corpus seed --smoke` seeds only the `corpus.json` entry with `ticker == "AAPL"` and `form == "10-K"`:
   - It creates a separate user (`clerk_user_id = "eval:rag-golden-v1-smoke"`) and one conversation (`title = "RAG eval smoke v1"`).
   - It writes `backend/evals/golden/manifest.smoke.json`, with the schema of requirement 19 and exactly 1 document.
   - Requirements 11–13, 15–18 and 20–21 apply unchanged.
   - `--smoke --reset` deletes only the smoke user.
   - Smoke and full seeds never touch each other's rows.

79b. `backend/evals/golden/smoke.jsonl` holds exactly 5 questions:
   - one each of `figure_text`, `figure_table`, `narrative`, `cross_period` (single item, under requirement 27a) and `unanswerable`;
   - every evidence `document` is the AAPL 10-K;
   - each line is byte-identical to the `v1.jsonl` line with the same `id`.

   `v1.jsonl` must therefore contain such a cross_period question.

79c. `python -m evals.golden.validate --smoke` validates `smoke.jsonl` against `manifest.smoke.json`:
   - requirements 23, 25–30 and 27a apply;
   - requirement 24's counts are replaced by 79b's;
   - each line is also checked byte-for-byte against `v1.jsonl`.

79d. `run_retrieval --smoke` and `run_answers --smoke` default `--golden` to `evals/golden/smoke.jsonl` and `--manifest` to `evals/golden/manifest.smoke.json`. Otherwise they run the same code paths, stubs, evaluators and config snapshot (`smoke: true`), with these differences:
   - output files are named `retrieval-smoke-<timestamp>-<sha7>.*` and `answers-smoke-<timestamp>-<sha7>.*`;
   - `run_answers --smoke` uses LangSmith dataset `fincopilot-rag-golden-v1-smoke` and `experiment_prefix="rag-p0-smoke"`.

79e. A smoke run passes when all of the following hold:
   - both runners exit 0;
   - `summary.complete` is true in both JSON outputs;
   - both JSON outputs have every key required by requirements 48 and 72;
   - every non-null rate or score is within [0, 1];
   - `run_answers` printed a LangSmith experiment URL, unless `--no-langsmith` was given.

   Metric values are not gated.

79f. Smoke results are never used in `docs/evals/baseline.md`. Seeding the smoke corpus, validating and running both runners takes ≤ 15 min in total.

### Baseline (T1, after T2/T3/T4 merge)
80. `docs/evals/baseline.md` is built from two `run_retrieval` runs and two `run_answers` runs on the same seeded DB and git SHA, started only after a smoke run passes (requirement 79e) on that SHA. It records:
    - the config snapshot of each run;
    - every headline and diagnostic metric for run 1, run 2, their mean and |Δ|;
    - per-category tables;
    - the count of questions whose `hit_at_5`, `figure_match` or `abstention_correct` differs between runs;
    - the smoke run's file names and git SHA;
    - `routed_away_rate` beside `retrieval_miss_rate` and `retrieval_miss_rate_given_routed`;
    - `router_override_hits`, `filters_used_count`, `stubbed_tool_calls`, `live_tools`, `ann_truncated_count` and `explain.uses_hnsw`;
    - the list of questions with `hit_at_5 == 0` in both runs.

### Performance
81. `run_retrieval` finishes the 52 answerable questions (104 `retrieve` calls) in ≤ 10 min against a local DB.
82. `run_answers` at `--concurrency 2` finishes 60 questions in ≤ 60 min.
83. `seed` finishes in ≤ 30 min, cached downloads excluded.

### Logging
84. Eval modules log with `structlog`: `eval_run_started` / `eval_run_completed` at INFO (`run_id`, `kind`, `n`, `duration_s`), `seed_document_ingested` at INFO (`document`, `chunk_count`, `elapsed_s`), and `seed_failed` / `validator_failed` / `eval_question_failed` at ERROR (`id` or `document`, `error`). No log line contains chunk content or secrets.

---

## Data model changes

**None.** No tables, columns, indexes or migrations are added, and `EvalRun` / `eval_runs` is not touched.

Rows are written only by `seed_corpus seed`, and only to the database named in `DATABASE_URL` (never `fincopilot_test`, never production; requirement 20). `seed --smoke` writes a second, independent set: 1 user (`eval:rag-golden-v1-smoke`), 1 conversation, 1 document and its chunks.

| Table | Rows | Notes |
|---|---|---|
| `users` | 1 | `clerk_user_id = "eval:rag-golden-v1"` |
| `conversations` | 1 | `user_id` = eval user, `title = "RAG eval corpus v1"` |
| `documents` | 10 | per requirement 15 |
| `document_chunks` | ~1–3k (estimate) | written by the unmodified `ingest_document` |

All four tables already have `ON DELETE CASCADE` from `users`, so `--reset` removes everything by deleting the one user row. Precondition: the database is migrated to head, so `content_tsv`, its GIN index and the HNSW index exist (checked by requirement 21).

---

## API contracts

No HTTP endpoints are added or changed. The contracts are an internal Python interface, the CLIs, and the file formats.

### Python: `RetrievalService.retrieve` (T4)

```python
@overload
async def retrieve(self, db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID,
                   query: str, top_k: int = 5, doc_ids: list[uuid.UUID] | None = None,
                   *, return_trace: Literal[False] = False) -> list[ChunkResult]: ...
@overload
async def retrieve(self, db: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID,
                   query: str, top_k: int = 5, doc_ids: list[uuid.UUID] | None = None,
                   *, return_trace: Literal[True]) -> tuple[list[ChunkResult], RetrievalTrace]: ...
```

### CLIs (all run from `backend/`)

| Command | Owner | Flags | Exit codes |
|---|---|---|---|
| `python -m evals.seed_corpus resolve` | T2 | `--write` | 0 / 1 (EDGAR error) / 2 |
| `python -m evals.seed_corpus seed` | T2 | `--reset`, `--smoke` (no production override exists) | 0 / 1 (download, verify or ingest failure) / 2 (preconditions, including production) |
| `python -m evals.golden.validate` | T2 | `--golden PATH` (default `evals/golden/v1.jsonl`), `--manifest PATH`, `--smoke` | 0 / 1 / 2 |
| `python -m evals.run_retrieval` | T1 | `--golden`, `--manifest`, `--out DIR` (default `evals/results`), `--replay PATH`, `--smoke`, `--no-trace`, `--ls-project` | 0 / 1 / 2 |
| `python -m evals.run_answers` | T3 | `--golden`, `--manifest`, `--out`, `--model` (default `gpt-4o`), `--judge-model` (default `gpt-4o`), `--concurrency` (default 2), `--live-tools`, `--smoke`, `--no-langsmith`, `--no-trace`, `--ls-project`, `--limit N` (first N questions, debugging only; output marked `partial: true`) | 0 / 1 / 2 |

### Files

| File | Owner | Committed | Format |
|---|---|---|---|
| `backend/evals/golden/corpus.json` | T2 | yes | requirement 9 |
| `backend/evals/golden/v1.jsonl` | T2 | yes | requirement 23 |
| `backend/evals/golden/smoke.jsonl` | T2 | yes | requirement 79b |
| `backend/evals/golden/manifest.json` | T2 (generated) | **no** (DB-specific UUIDs) | requirement 19 |
| `backend/evals/golden/manifest.smoke.json` | T2 (generated) | **no** | requirements 19, 79a |
| `backend/evals/golden/cache/*.htm` | T2 (generated) | **no** | raw EDGAR bytes |
| `backend/evals/results/*.json`, `*.md` | T1 / T3 (generated) | **no** | requirements 48–50, 72 |
| `docs/evals/baseline.md` | T1 | yes | requirement 80 |

Example golden line:
```json
{"id":"q031","question":"How did Apple's total net sales in its latest 10-K compare with the most recent 10-Q quarter?","category":"cross_period","answerable":true,"evidence":[{"document":"AAPL_10-K_2024-09-28.htm","answer_quote":"Total net sales 391,035 383,285 394,328","answer_pages":[40]},{"document":"AAPL_10-Q_2024-12-28.htm","answer_quote":"Total net sales 124,300 119,575","answer_pages":[3]}],"reference_answer":"...","key_figures":[{"label":"FY24 net sales","value":391035000000,"unit":"usd"}]}
```
(Illustrative only. Real quotes, documents and figures come from the pinned corpus.)

---

## Component and file structure

### Ownership and sequencing
| Terminal | Owns (creates or modifies; no other terminal touches these) |
|---|---|
| **T1** | `backend/evals/__init__.py`, `backend/evals/common.py`, `backend/evals/metrics.py`, `backend/evals/run_retrieval.py`, `backend/evals/results/.gitignore`, `backend/tests/evals/__init__.py`, `backend/tests/evals/conftest.py`, `backend/tests/evals/test_metrics.py`, `backend/tests/evals/test_common.py`, `backend/tests/evals/test_run_retrieval.py`, `docs/evals/baseline.md` |
| **T2** | `backend/evals/golden/` (`__init__.py`, `corpus.json`, `v1.jsonl`, `smoke.jsonl`, `validate.py`, `.gitignore`), `backend/evals/seed_corpus.py`, `backend/tests/evals/test_golden_validate.py`, `backend/tests/evals/test_seed_corpus.py` |
| **T3** | `backend/evals/run_answers.py`, `backend/evals/evaluators.py`, `backend/tests/evals/test_evaluators.py`, `backend/tests/evals/test_run_answers.py`, `backend/pyproject.toml` (langsmith pin and dev `anyio` pin only), `backend/requirements.txt` (langsmith pin only) |
| **T4** | `backend/app/services/retrieval.py`, `backend/tests/test_retrieval_tracing.py` |

Order of landing:
1. **T4** lands `return_trace` and `RetrievalTrace`. Spans may land in the same PR or a follow-up.
2. **T1** lands `__init__.py`, `common.py` and `metrics.py` (including `normalise` and `is_relevant`) early. Until T4 merges, T1 may build `run_retrieval.py` headline code against the current signature. The diagnostic code consumes `return_trace` only after T4 merges.
3. **T2**'s validator imports `evals.metrics`, so it merges after T1's `metrics.py`. Seeding and corpus work can start immediately.
4. **T3** imports `evals.common`, so it merges after T1's `common.py`. It needs T2's manifest for manual runs, not for unit tests.
5. After all four have merged, the smoke run (requirements 79a–79e) passes. **T1** then writes `baseline.md` last.

### Backend — created
- `backend/evals/__init__.py`: makes `evals` a package. It is runnable via `python -m` from `backend/`; it is not packaged, because `pyproject.toml` only includes `app*`.
- `backend/evals/common.py`: `bootstrap()`, `load_manifest()`, `verify_manifest(db)`, `config_snapshot(db)`, `results_path(kind)`. Shared by every runner.
- `backend/evals/metrics.py`: `normalise`, `is_relevant`, `first_ranks`, `hit_at_k`, `mrr_at_k`, `ndcg_at_k`, `evidence_coverage_at_k`, `aggregate`. Pure functions, no I/O.
- `backend/evals/run_retrieval.py`: the retrieval eval CLI (golden and replay modes).
- `backend/evals/golden/__init__.py`: package marker, so `python -m evals.golden.validate` works.
- `backend/evals/golden/corpus.json`: the pinned 10-filing corpus.
- `backend/evals/golden/v1.jsonl`: the 60 golden questions.
- `backend/evals/golden/smoke.jsonl`: the 5-question smoke subset, byte-identical lines from `v1.jsonl` (requirement 79b).
- `backend/evals/golden/validate.py`: the `GoldenQuestion` model and the validator CLI.
- `backend/evals/golden/.gitignore`: ignores `manifest.json`, `manifest.smoke.json` and `cache/`.
- `backend/evals/seed_corpus.py`: the `resolve` and `seed` CLI (including `--smoke`).
- `backend/evals/run_answers.py`: headless agent target, tool stubs and `--live-tools`, LangSmith dataset upsert and experiment, local output.
- `backend/evals/evaluators.py`: `router_override_predicate`, `extract_numbers`, `figure_match`, `parse_citations`, `build_judge_context`, `retrieval_outcome`, `faithfulness`, `abstention`, and the judge prompt constants.
- `backend/evals/results/.gitignore`: ignores everything except itself.

### Backend — modified
- `backend/app/services/retrieval.py`: `return_trace`, `RetrievalTrace`/`StageCandidate`/`MergedCandidate`, metadata-only spans, and the swallow-and-log span wrapper. The default path is unchanged (requirement 52).
- `backend/pyproject.toml`: `langsmith>=0.1.0` becomes `langsmith==0.16.8`, and the dev extra `anyio[asyncio]==4.6.2` becomes `anyio[asyncio]==4.16.0` (requirement 73a).
- `backend/requirements.txt`: same pin, kept in sync because the Dockerfile still installs from it.

### Tests — created
- `backend/tests/evals/conftest.py`: overrides the session-scoped `setup_test_db` with a no-op for pure unit tests. It must be declared as `@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)`. **Do not copy `tests/agent/conftest.py`**: its plain `@pytest.fixture(scope="session")` async override raises `ScopeMismatch` under pytest-asyncio 0.24 (see Risks). DB-backed eval tests opt back in with the root fixtures via an explicit marker or fixture.
- `backend/tests/evals/test_metrics.py`, `test_common.py`, `test_run_retrieval.py` (T1)
- `backend/tests/evals/test_golden_validate.py`, `test_seed_corpus.py` (T2)
- `backend/tests/evals/test_evaluators.py`, `test_run_answers.py` (T3)
- `backend/tests/test_retrieval_tracing.py` (T4). It sits at the top level so it uses the root `conftest.py` DB setup, like `test_retrieval_service.py`.

### Docs
- `docs/evals/baseline.md` (T1).

### Frontend
- None.

---

## External dependencies

| Dependency | Role | If unavailable | Limits |
|---|---|---|---|
| SEC EDGAR (`www.sec.gov`, `data.sec.gov`) | Submissions JSON, filing index JSON, primary `.htm` | `resolve` and the first `seed` fail with exit 1. Later seeds use the SHA-verified cache. | SEC fair-access policy: ≤ 10 req/s and a descriptive `User-Agent`. The harness uses ≤ 5 req/s. |
| OpenAI (`text-embedding-3-small`, `gpt-4o`, `gpt-4o-mini`) | Ingestion embeddings, query embeddings, agent nodes, judges | A question errors after 3 retries; the run continues and exits 1 (requirement 2 and User flow). | Account rate limits; `run_answers` defaults to concurrency 2. Estimated cost (unverified): seed < $0.10, `run_retrieval` < $0.01, `run_answers` ≈ $3–6 per run. |
| LangSmith (`langsmith==0.16.8`) | Retrieval spans, dataset, experiment | Spans: the SDK drops them and retrieval is unaffected (requirement 57). `run_answers`: use `--no-langsmith`. | Workspace trace quota. Approximate count per `run_answers` run: 60 graph traces plus judge calls. |
| PostgreSQL 15 + pgvector (HNSW) | Corpus storage and retrieval | All runners exit 2. | — |
| `celery` (import only) | `ingest_document` is a Celery task object, called directly | — (no broker contacted) | — |
| Redis | Not required. `ingest_document`'s status publishes fail silently (`ingestion.py:42-49`). | `redis_publish_failed` warnings during seed | — |

---

## Testing plan

### Unit tests (no network; DB only where noted)

**T1: `test_metrics.py`**
1. `normalise`: `\xa0` and multiple spaces collapse; curly quotes, en/em dashes, `$`, `%` and `,` are removed; `ﬁ` becomes `fi`; text is lowercased. `"$ 391,035"` and `"$391,035"` normalise identically.
2. `is_relevant`:
   - a 200-char quote matches a chunk that holds only its last 60 normalised chars;
   - it does not match a chunk holding 59;
   - a 35-char quote matches only when whole;
   - punctuation and whitespace differences between quote and chunk still match.
3. `ndcg_at_k`:
   - single evidence item at rank 1 → 1.0;
   - at rank 3 → 0.5;
   - two duplicate relevant chunks for one item at ranks 1 and 2 → 1.0, not more than 1 (collapsed);
   - two items found at ranks 2 and 4 → the expected value;
   - nothing found → 0.
4. `hit_at_k`, `any_hit_at_k`, `mrr_at_k`, `evidence_coverage_at_k`: boundary k, with no relevant chunk, and with multiple items. With two items where only one is in the top 5: `hit_at_5 == 0`, `any_hit_at_5 == 1`, coverage 0.5. With both in the top 5: `hit_at_5 == 1`. With a single item, `hit == any_hit`.
5. `aggregate`: per-category means and `n`; errored questions excluded and counted.

**T1: `test_common.py`**
6. `bootstrap()` exits 2 outside `backend/`, sets the three `LANGCHAIN_*` variables, and sets the selector policy when `sys.platform` is patched to `win32`.
7. `config_snapshot` output has every key in requirements 74–78 and none of the values in requirement 7. Tested with a patched settings object holding sentinel secrets.
8. `verify_manifest` returns an error when a document is missing, not `ready`, or has a chunk-count mismatch (DB-backed, test DB).

**T1: `test_run_retrieval.py`** (DB-backed, embeddings mocked as in `test_retrieval_service.py:114-119`)
9. On a 3-document, ~30-chunk fixture conversation with a 4-question golden file:
   - the JSON matches requirement 48;
   - each question gets exactly one `top_k=5` call and one `top_k=50, return_trace=True` call (assert via a spy on `retrieve`);
   - unanswerable questions are skipped.
10. Replay mode: unknown `doc_ids` are dropped and recorded; metrics are computed per query and per question. A two-item question whose items are found by two different queries gets question-level `hit == 1`. If only one item is found, `hit == 0` and `any_hit == 1`.
10a. `--smoke` picks `smoke.jsonl` and `manifest.smoke.json` by default and writes `retrieval-smoke-*` files with `config.smoke == true`.
11. A `retrieve` that raises on one question: retried 3 times, `error` recorded, `complete=false`, exit code 1.

**T2: `test_golden_validate.py`**
12. Each schema rule in requirements 23–29 has a failing fixture line and a passing one. Wrong category counts are rejected. `answerable`/`category` mismatches are rejected. Cross-category evidence rules are enforced. A single-item `cross_period` question passes. A `cross_period` question whose items come from two tickers fails.
13. DB-backed: a quote present only in another document's chunks fails requirement 30. A quote present in its own document passes.
13a. DB-backed labelling rule (27a): a two-item question where one fixture chunk contains both quotes fails. The same question with the quotes in different chunks passes.
13b. `--smoke` (79b/79c): passes on a valid 5-line file. It fails on 4 or 6 lines, on a missing or duplicate category, on evidence outside the AAPL 10-K, and on a line that differs by one byte from the matching `v1.jsonl` line.

**T2: `test_seed_corpus.py`** (httpx mocked; DB-backed for the row checks)
14. `find_primary_document` result ≠ `primary_document` → exit 1. SHA-256 mismatch → exit 1.
15. The test-DB name guard → exit 2. `APP_ENV=production` → exit 2, with every flag combination; passing `--allow-production` is rejected by argparse with exit 2. A missing `SEC_EDGAR_CONTACT_EMAIL` → exit 2.
16. `ingest_document` patched to leave status `failed` with an `error_message` → exit 1, the message is printed, no manifest is written, later filings are not attempted.
17. `ingest_document` patched to write N chunks with `chunk_count` N+1 → exit 1.
18. The manifest matches requirement 19 and is written atomically (no partial file left after a simulated failure during the write).
19. Re-running `seed` without `--reset` on a complete seed → exit 0. On a partial seed → exit 1. `--reset` deletes only the eval user.
19a. `seed --smoke` ingests only the AAPL 10-K entry, creates the `eval:rag-golden-v1-smoke` user and writes a `manifest.smoke.json` with 1 document. `seed --smoke --reset` leaves the full eval user's rows intact, and vice versa.

**T3: `test_evaluators.py`**
20. `extract_numbers` / `figure_match`:
    - `"$391.0 billion"` matches 391,035,000,000;
    - `"$391 billion"` matches;
    - `"$39.1 billion"` does not match;
    - `"(1,234)"` is negative;
    - `"45.6%"` matches pct 45.62, and `"45.6"` with no `%` does not;
    - `"2024"` never matches through implicit scale;
    - `figure_match=0` when `rag_used=False` even if every figure appears.
21. `parse_citations` and `citations_out_of_range` on outputs citing `[1]`, `[3][4]` and `[12]` with 5 chunks.
22. `build_judge_context` reproduces the synthesizer's `[i] [Source: label] content` lines for 12 chunks (only 10 are emitted) and contains no tool-results JSON.
23. The abstention short-circuit for the no-docs message makes no judge call. Malformed judge JSON → one retry → `null` + `judge_error`.
23a. `retrieval_outcome` (63a) produces each outcome from fixtures:
    - `routed_away`: the plan has only `financial_data` (stubbed, status error), or no plan;
    - `retrieval_empty`: a `document_retrieval` envelope with status ok and no chunks;
    - `retrieval_miss`: a two-item question with only one item's quote in the chunks;
    - `retrieval_hit`: every item's quote is present.

    A routed-away example does not count toward `retrieval_miss_rate_given_routed`.

**T3: `test_run_answers.py`** (OpenAI client mocked, no network)
24. **Router parity:** for each of the 60 golden questions plus 20 crafted strings (`"target"`, `"second"`, `"budget"`), `router_override_predicate(q)` is true if and only if `router_node` returns without calling the mocked OpenAI client.
25. The initial-state builder produces exactly the key set of `AgentState.__annotations__`, with the values from requirement 60.
26. **Default stubs:** each stubbed tool (`document_finder`, `financial_data`, `company_comparator`, `web_search`) raises `ToolUpstreamError` without httpx, Redis or DB calls. The executor records an error envelope. The call is counted in `stubbed_tool_calls`. Every `TOOL_REGISTRY` entry is the original object after the run, including when the run raises. `news_fetch` is listed as `not_registered` without error.
26a. **`--live-tools`:** `financial_data`, `company_comparator` and `web_search` keep their original registry objects during the run, while `document_finder` is still stubbed. The snapshot records `live_tools: true` and `stubbed_tools: ["document_finder"]`.
26b. **`--smoke`:** uses the smoke golden file, manifest, dataset name and experiment prefix (79d), and writes `answers-smoke-*` files.
27. `--no-langsmith` end-to-end over a 3-question golden file, with the graph's OpenAI calls mocked (router "simple", selector picks `document_retrieval`, synthesizer streams a fixed answer) and the retrieval tool patched. The JSON matches requirement 72, and `retrieval_queries`, `filters_used`, `synth_chunks`, `retrieval_outcome` and the outcome rates are populated.
28. A missing `LANGSMITH_API_KEY` without `--no-langsmith` → exit 2.

**T4: `test_retrieval_tracing.py`** (DB-backed, reuses the fixture pattern of `test_retrieval_service.py`)
29. For each existing scenario (top-k, sorting, isolation, `doc_ids` filter, empty conversation, FTS match, FTS no-match), `retrieve(...)` and `retrieve(..., return_trace=True)[0]` return equal chunk ids, scores and order.
30. The trace in each scenario:
    - empty conversation → `rerank_mode="skipped_empty"` and empty stages;
    - FTS match → `hybrid_search_applied=True` and non-empty `merged`;
    - `_fts_query` patched to raise → `fts_error` is set and results equal the default path's;
    - `vector` sorted by score descending;
    - all six timing keys present.
31. Spans with tracing enabled through a mocked LangSmith client: one parent plus five children with the exact names. The serialised payloads contain:
    - no chunk content string;
    - no query string;
    - no list of 1536 floats;
    - no `AsyncSession` repr.
32. With tracing disabled, the mocked client receives zero calls.
33. With the tracing helper patched to raise, `retrieve` returns the same results and logs `retrieval_span_failed` once.

### Integration tests
34. The full existing suite (`pytest` from `backend/`) passes unmodified, including all of `test_retrieval_service.py` and `tests/tools/test_document_retrieval.py`, and runs against the upgraded `langsmith==0.16.8` / `anyio==4.16.0`. `tests/agent/` already errors today (Risks); until that is fixed, the bar is no new failures compared with the pre-change run.
35. New DB-backed tests use `fincopilot_test` only, through the existing root `conftest.py` schema setup.

### Manual verification (acceptance)
36. `alembic upgrade head`, then `python -m evals.seed_corpus seed`: exit 0, 10 documents `ready`, and the chunk-count table printed.
37. `python -m evals.golden.validate`: exit 0 on 60 questions.
37a. **Smoke:** `seed --smoke`, `validate --smoke`, `run_retrieval --smoke` and `run_answers --smoke` all exit 0 and meet requirement 79e within 15 min. Only then go on to 38.
38. `python -m evals.run_retrieval`: exit 0, JSON and Markdown written, and the retrieval traces visible in LangSmith project `fincopilot-evals` with the five child spans holding no content.
39. `python -m evals.run_answers`: exit 0, LangSmith experiment URL printed, JSON and Markdown written.
40. Repeat 38 and 39 once more, then write `docs/evals/baseline.md` per requirement 80.
41. Production-path spot check: with the API running locally and tracing on, send one chat message that triggers retrieval. The response is unchanged, and the trace shows the `retrieval.*` spans nested under `executor_node`, with no content.

---

## Observability

### Log events
| Event | Level | Source | Fields |
|---|---|---|---|
| `retrieval_span_failed` | WARNING | `retrieval.py` | `error: str` |
| `eval_run_started` / `eval_run_completed` | INFO | runners | `run_id`, `kind`, `n`, `duration_s` |
| `seed_document_ingested` | INFO | `seed_corpus.py` | `document`, `chunk_count`, `elapsed_s` |
| `seed_failed` | ERROR | `seed_corpus.py` | `document`, `status`, `error` |
| `validator_failed` | ERROR | `validate.py` | `id`, `evidence_index`, `reason` |
| `eval_question_failed` | ERROR | runners | `id`, `error` |

Existing retrieval events (`retrieval_called`, `hybrid_search_applied`, `retrieval_complete`, `fts_query_failed`, `reranker_*`) are unchanged.

### Traces
- `retrieval` → `retrieval.embed`, `retrieval.vector_search`, `retrieval.fts`, `retrieval.merge`, `retrieval.rerank`. These carry metadata only (requirement 56) and are emitted in production whenever tracing is enabled.
- `run_answers`: one LangSmith experiment per run, with graph node traces per example and evaluator feedback keys from requirement 70.

### Healthy state
- `seed`: 10/10 `ready`. Chunk counts are stable across `--reset` reseeds of the same corpus, since ingestion is deterministic for identical bytes.
- `validate`: exit 0.
- Retrieval run-to-run |Δ| on headline metrics ≤ 0.02. Only embedding nondeterminism should differ.
- `explain.uses_hnsw` recorded, and `ann_truncated_count == 0`.
- `rag_used_rate_answerable` ≥ 0.9, and `routed_away_rate` ≤ 0.1.
- `stubbed_tool_calls` and `filters_used_count` reported (any value is acceptable in Phase 0, but recorded).
- `judge_errors == 0`.

### Unhealthy state
- `ann_truncated_count > 0`: the HNSW post-filtering ceiling (F4) is limiting the pool. This is a Phase 1 input, not a Phase 0 failure.
- `routed_away_rate` high, or `rag_used_rate_answerable` well below 1: the router or tool selector is sending document questions to the LLM-only or tool paths (F15). This is a routing problem, not a retrieval miss. Read `retrieval_miss_rate_given_routed` for retrieval quality.
- Large `stubbed_tool_calls` counts: the planner or selector prefers live-data tools for filing questions. Compare with a `--live-tools` run to see whether answers depend on them.
- Large retrieval |Δ| between runs: corpus drift (check `manifest_sha256` and `chunk_count`), or settings changed between runs (compare the snapshots).
- `citations_out_of_range_total > 0`: the synthesizer cites chunks that don't exist.
- Frequent `retrieval_span_failed`: a LangSmith SDK or API problem. Retrieval results are unaffected.

---

## Risks and open questions

### Risks
- **`find_primary_document` against live EDGAR is unverified.** The only test fixture (`tests/tools/test_sec_filing.py:29-32`) is hand-written with `"type": "10-K"`. If the live `{accession}-index.json` lacks that shape or URL, the function's fallback may pick an exhibit `.htm`, or the URL may 404. Requirement 11's cross-check against submissions `primaryDocument` turns this into a loud seed failure rather than a wrong corpus. If it fails, the spec needs a follow-up decision: fetch by `primaryDocument` directly.
- **Relevance ignores the document (by decision).** 10-K and 10-Q filings of the same company share boilerplate (risk factors, accounting policies). A quote from one may match chunks of the other, so headline Hit@5 can credit the wrong filing. `doc_matched_hit` (requirement 40) measures the gap. The validator's per-document match counts (requirement 31) show which quotes are ambiguous; T2 should prefer quotes unique to their document.
- **Stubbed live-data tools change the agent's path.** By default `financial_data`, `company_comparator` and `web_search` fail with "unavailable". A plan that would have combined retrieval with live data now synthesizes from retrieval plus a failure note, unlike production. `--live-tools` measures the production-like path, at the cost of yfinance and Tavily nondeterminism and contamination. The baseline uses the default (stubbed); a `--live-tools` comparison is optional.
- **Pinning `langsmith==0.16.8` also fixes the production image's version.** Today's `>=0.1.0` resolves to the newest release at Docker build time (0.16.x per the current deployment), so this freezes rather than moves it. `chat.py:363-364` (`Client().read_run(...).url`) is the only production langsmith call and is best-effort. Verify step 41 after the pin.
- **The dev `anyio` bump (73a) is forced.** langsmith 0.16.8 pulls `httpx2`, which requires `anyio>=4.10`. Upgrading the local venv already moved `anyio` from 4.6.2 to 4.16.0 and also updated `typing-extensions` and `idna`, and added `httpx2`, `httpcore2` and `truststore`. `pip check` reports no conflicts. A fresh `pip install -e .[dev]` would fail to resolve until 73a lands.
- **`tests/agent/` already errors (95 errors, `ScopeMismatch`).** `tests/agent/conftest.py:4-7` overrides `setup_test_db` with a plain `@pytest.fixture(scope="session")` async fixture. pytest-asyncio 0.24, with `asyncio_default_fixture_loop_scope = function`, rejects this. It reproduces with the anyio plugin disabled (`-p no:anyio`), so it predates the langsmith/anyio upgrade. No Phase 0 terminal owns that file. Until someone fixes it (adding `loop_scope="session"` via `pytest_asyncio.fixture`, as the root `conftest.py:36` already does), acceptance criterion "full existing suite green" cannot be met. See open question below.
- **Smoke runs are not representative.** One filing in its own conversation makes retrieval far easier than the 10-filing corpus. Smoke checks only that the harness works end to end; its metric values must not be compared with the baseline.
- **Tracing in production (accepted).** Spans add LangSmith payload and background network I/O to every production retrieval while tracing is on (F17). They hold chunk ids and scores, not content. The overhead is expected to be ≤ 5 ms per call but has not been measured; manual step 41 should confirm.
- **The EXPLAIN statement can drift from `retrieval.py`.** It is a re-built copy (requirement 77). If Phase 1 changes the vector query, `common.py` must be updated, or the plan recorded is not the plan executed.
- **The router parity test depends on a copied predicate.** If `router.py` changes, test 24 fails by design, and the copy must be refreshed.
- **Golden-quote fragility.** Quotes are authored against the pinned bytes. Any ingestion change in later phases that alters chunk text (for example de-duplicating nested HTML for F5) must keep quotes matchable after normalisation. Rerunning the validator is the gate.
- **Judge bias and variance.** The `gpt-4o` judges at temperature 0 are not fully deterministic. Two runs measure only part of the variance, so the baseline records per-question flips, not confidence intervals.
- **Cost and time estimates are unmeasured.** Requirements 81–83 and the cost figures are estimates and must be confirmed in the baseline run.

### Deferred decisions
- Fixes for F5 (HTML duplication), F6/F7 (filter keys), F11/F20 (`document_finder`) and F14 (abstention or score threshold) are deferred to later RAG v2 phases.
- Whether to tune `hnsw.ef_search` or enable `hnsw.iterative_scan`: decided after the baseline's `ann_truncated_count` and EXPLAIN results.
- Whether to stub `financial_data` and `web_search` in `run_answers`: revisit if `tools_called` shows contamination.
- Whether eval results belong in `eval_runs` (F26).
- Pass/fail thresholds for CI: after the baseline variance is known.
- **Who fixes `tests/agent/conftest.py`'s `ScopeMismatch`?** It is pre-existing and outside T1–T4. Either a one-line fix lands before Phase 0, or the acceptance criterion becomes "no new failures".
- **Minimum two-document `cross_period` questions.** With the labelling rule (27a), all 8 `cross_period` questions could legitimately be single-item 10-K prior-year comparisons, leaving 10-K-vs-10-Q retrieval untested. Consider requiring at least half to span two documents.

### Assumptions that may be wrong
- **Corpus size.** The 10 filings produce roughly 1–3k chunks in one conversation, small enough for the validator and `run_retrieval` to load every chunk's text into memory.
- **`ingest_document` called directly runs with `self.request.retries == 0`, and `self.retry` re-raises instead of scheduling.** This is Celery library behaviour, not in this repo. Requirement 17's re-read check catches any deviation.
- **Verified against installed `langsmith==0.16.8` (signature inspection only, no live API calls):**
  - `aevaluate(target, /, data=, evaluators=, summary_evaluators=, metadata=, experiment_prefix=, description=, max_concurrency=, num_repetitions=, client=, blocking=, experiment=, upload_runs=, error_handling=)` returns `AsyncExperimentResults`, which exposes `experiment_name` and `url`. `evaluate` has the same keywords.
  - Evaluator functions may declare any of `run`, `example`, `inputs`, `outputs`, `reference_outputs`.
  - `trace(name, run_type="chain", *, inputs=, metadata=, client=, ...)` and `tracing_context(enabled=, client=, ...)` exist, so test 31's mocked client can be injected.
  - `Client.has_dataset`, `create_dataset`, `list_examples(dataset_name=, metadata=)`, `create_examples(dataset_name=, examples=)`, `update_example` and `read_run` exist.
  - Environment lookups (`utils.get_env_var`) check `LANGSMITH_*` before `LANGCHAIN_*` and are `lru_cache`d. So a `LANGSMITH_TRACING*`/`LANGSMITH_API_KEY` already in the shell overrides what `bootstrap()` sets, and `bootstrap()` must run before the first langsmith call (requirement 3).

  Not verified: dataset upsert and experiment behaviour against the live LangSmith API. The smoke run (79e) is the first live check.
- **EDGAR's `filings.recent` ordering is most-recent-first,** so the first matching form is the latest (requirement 10). `resolve` prints its choices for review before `--write`.
