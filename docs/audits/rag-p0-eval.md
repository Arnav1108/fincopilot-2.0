# Audit: RAG v2 Phase 0 — evaluation foundation

Report-only. No source files were changed. Line numbers are from the working tree as read on 2026-12-05. The git status snapshot shows uncommitted edits to `backend/app/config.py`, so line numbers there may shift after commit.

Scope: what `backend/evals/` (T1 `metrics.py` + `run_retrieval.py`, T2 `golden/` + `seed_corpus.py`, T3 `run_answers.py` + LangSmith dataset/evaluators) and the retrieval spans (T4, `app/services/retrieval.py`) plug into.

---

## Summary

- **`RetrievalService.retrieve` can be called directly from a script.** It needs only an `AsyncSession`, the `user_id`/`conversation_id` UUIDs and a query (`retrieval.py:71-79`). It does not use FastAPI, Celery, Redis or auth. At call time it reads `OPENAI_API_KEY`, `HYBRID_SEARCH_ALPHA` and `RERANK_ENABLED`, so every eval run must record those values.
- **`top_k` changes the ranking, not only the cut-off.** The candidate pool is `3 × top_k` at both the vector and FTS stages, FTS scores are min-max normalised over that pool, and chunks found by only one stage score 0 for the other. So the first 5 results of a `top_k=50` call are not, in general, the results of a `top_k=5` call. Production always calls with `top_k=5`, or `top_k=20` when filters are set. Recall@5 must come from a `top_k=5` call to match production.
- **Page labels mean nothing for EDGAR HTML.** `_parse_html` returns one page (`ingestion.py:143`), so every HTML chunk has `page_numbers == [0]`. PDF page numbers are 0-based pypdf indices (`ingestion.py:57`), not the printed 10-K page numbers. For HTML the "overlaps `answer_pages`" half of the relevance rule does not work. Only the `answer_quote` match can be trusted.
- **The HTML parser duplicates text.** It emits nested `div`/`p`/`table` elements separately (`ingestion.py:139-142`), so the same sentence appears in several chunks. Recall (which divides by the number of relevant chunks) is pushed down. Hit@k and MRR are not affected.
- **`ingest_document` can run in-process without a Celery broker or Redis.** Status publishing swallows errors (`ingestion.py:42-49`). But the task also swallows its own failures (`ingestion.py:341-353`), so `seed_corpus.py` must re-read `Document.status` and `error_message` after every call.
- **The agent can run headless.** `emit_event` does nothing when no queue is set (`stream_context.py:13-16`). There is no checkpointer and no interrupt (`graph.py:108`), and auth exists only at the HTTP layer. One hazard: `document_finder` blocks for 120 s waiting for a Redis "yes/no" that never arrives (`document_finder.py:27,78-97`). The router's substring keyword override (`router.py:107-112`) makes that path easy to trigger.
- **There is no "cited sources" field in the final state.** Citations exist only as inline `[N]` markers in `final_output`. They index into `reranked_chunks[:10]` (`synthesizer.py:224-229`). Abstention has no fixed wording (`synthesizer.py:21`), and retrieval has no score threshold, so an unanswerable question still gets chunks.
- **A standalone script gets no LangSmith traces today.** The `LANGCHAIN_*` environment variables are set only in the FastAPI lifespan (`main.py:20-22`). Nothing uses `@traceable` or `langsmith.trace`. The OpenAI client is not wrapped (`openai_client.py:10`). `langsmith` is unpinned (`>=0.1.0`); the local venv has 0.8.5.

---

## A. Retrieval (run_retrieval.py, tracing)

### A1. Signature; calling outside FastAPI/Celery; settings read

```python
# backend/app/services/retrieval.py:71-79
async def retrieve(
    self,
    db: AsyncSession,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    query: str,
    top_k: int = 5,
    doc_ids: list[uuid.UUID] | None = None,
) -> list[ChunkResult]:
```
Module singleton: `retrieval_service = RetrievalService()` (`retrieval.py:269`).

`docs/specs/hybrid-search.md:118-129` still shows the signature without `doc_ids`. That spec is out of date; the code is the source of truth.

**Can it run outside FastAPI and Celery? Yes.** It takes any `AsyncSession` as an argument and has no `Depends`, `Request` or auth inside. A script can use `async with AsyncSessionFactory() as db:` (`database.py:6-10`). The production tool does exactly this (`document_retrieval.py:24`). Requirements for the script:
- The full model registry must be imported before the first query, because `Document` and `DocumentChunk` declare string relationships to `"User"` (`models/document.py:65,102`). `import app.models` does this (`models/__init__.py:1-6`). The tests import `app.models.user` directly (`test_retrieval_service.py:14`).
- `settings` loads `.env` relative to the working directory (`config.py:44`), so run from `backend/` or export the variables.
- On Windows, the tests force `WindowsSelectorEventLoopPolicy` for asyncpg (`tests/conftest.py:19-21`). A script on Windows needs the same.
- Everything must run inside one event loop. The engine is created at import time (`database.py:6`), and asyncpg connections are bound to the loop that opened them.
- Chunks must already exist, scoped to that `user_id` and `conversation_id` (see B9).

**Settings read at call time:**

| Setting | Line | Effect |
|---|---|---|
| `settings.OPENAI_API_KEY` | `retrieval.py:100` | A new `openai.AsyncOpenAI` client is built on every call |
| `settings.HYBRID_SEARCH_ALPHA` | `retrieval.py:178` | Hybrid mix weight (default 0.7, `config.py:31`) |
| `settings.RERANK_ENABLED` | `retrieval.py:252` | Cross-encoder on or off (default `False`, `config.py:35`) |

Hard-coded values, not settings: embedding model `text-embedding-3-small` (`retrieval.py:102`), `_RERANK_CANDIDATE_MULTIPLIER = 3` (`retrieval.py:18`), cross-encoder `ms-marco-MiniLM-L-6-v2` (`retrieval.py:17`), FTS language `'english'` (`retrieval.py:221`).

### A2. How `top_k` drives each stage; is `top_k=50`[:5] equal to `top_k=5`?

`candidate_k = top_k * 3` (`retrieval.py:108`).

| Stage | Lines | Pool size |
|---|---|---|
| Vector | `110-128` | `ORDER BY cosine_distance LIMIT candidate_k`, scoped by user, conversation, `embedding IS NOT NULL` and optional `doc_ids` |
| FTS | `148-153`, `_fts_query` `211-241` | `websearch_to_tsquery` + `@@`, `ORDER BY ts_rank_cd DESC LIMIT candidate_k` (`237-238`) |
| Merge | `159-189` | Union of both maps. FTS min-max normalised over the fetched FTS set (`165-175`). `hybrid = α·cos + (1-α)·bm25_norm`, with 0.0 for a missing side (`180-185`). Sorted and truncated to `candidate_k` (`187`) |
| FTS empty or failed | `155-158` | Pure vector candidates (≤ `candidate_k`) and the score stays plain cosine |
| Rerank | `198`, `_rerank` `243-266` | With `RERANK_ENABLED=False` (the default): `candidates[:top_k]` (`252-253`). If enabled: cross-encoder over all candidates, returns top_k (`49`); on failure falls back to `candidates[:top_k]` (`264-266`) |

**Does `top_k=50` give the same first 5 as `top_k=5`? No, not in general.** The two calls use pools of 150 and 15.
1. **Missing-side zeros.** Take a chunk at vector rank 20 and FTS rank 3. With `top_k=5` it is not in `vector_map`, so `vec_score = 0.0` (`retrieval.py:181`) and its hybrid score is at most 0.3. With `top_k=50` it is in the vector pool, gets its real cosine, and can move into the top 5. The reverse also happens for chunks found only by vector search.
2. **Min-max over a different set.** `bm25_norm = (s - min)/(max - min)` (`retrieval.py:172-175`). A pool of 150 has a lower or equal `min`, so every shared chunk's normalised BM25 score changes, and so does the hybrid order among them.
3. **Truncation after merge.** `[:candidate_k]` at `retrieval.py:187` drops different tails. Once the pool is filled (or with `RERANK_ENABLED=False` and `[:top_k]` at `253`), the head can differ.
4. **Fallback branch.** In pure-vector mode the 15 results are the first 15 of the 150, so the top 5 agree, except where (a) or (b) below applies. But whether FTS is empty does not depend on `top_k`: both calls use the same query.
5. **Possible ANN ceiling (pgvector behaviour, not in this repo).** The HNSW index exists (`alembic/versions/0007_hnsw_index.py:29-32`, `m=16, ef_construction=64`). No `hnsw.ef_search` is set anywhere in the repo, so the default applies. If the planner uses the HNSW index for the vector query, the index scan returns at most `ef_search` rows (default 40), and the user/conversation `WHERE` filters are applied after the index scan. So the vector stage of a `top_k=50` call (`LIMIT 150`) may return far fewer than 150 rows. With a `conversation_id` btree (`models/document.py:83-88`) and a small corpus, the planner may instead pick an exact scan. Check with `EXPLAIN` on the seeded database.

Also: (a) the vector `ORDER BY` has no tie-breaker (`retrieval.py:124`); (b) the merge iterates over a `set` (`retrieval.py:180`) and sorts by score, so ties resolve differently depending on which IDs are in the pool.

**Consequence for T1.** Calling once with `top_k=50` and reading Recall@5, @10 and @50 from slices of that list measures a configuration production never runs. To match production, call once per k: `top_k=5` for @5 (this is the production call), and `top_k=10`/`top_k=50` for the deeper cut-offs, labelled as "pool-size-k" metrics.

### A3. What `document_retrieval` passes in production, and what it returns

- Input schema: `DocumentRetrievalInput` (`schemas/tools/document_retrieval.py:10-18`). `top_k` defaults to 5 with bounds `ge=1, le=20` (`:14`). Optional `ticker`, `doc_type`, `fiscal_year` and `doc_ids` (max 10).
- `has_filters` is true if any of ticker, doc_type or fiscal_year is set (`document_retrieval.py:19-21`). Then `fetch_k = top_k * 4` (`:12,22`).
  - **Without filters:** `retrieve(top_k=input.top_k)`. The tool-selector and planner prompts never mention `top_k` (`tool_selector.py:33`, `planner.py:20`), so in practice this is **5**, giving a candidate pool of 15.
  - **With filters:** `retrieve(top_k=20)`, then `_apply_filters`, then `[:input.top_k]` (`:34-37`).
  - The executor's finder follow-up builds `DocumentRetrievalInput(query, user_id, conversation_id)` with default `top_k=5` and no filters (`executor.py:163-167`).
- `doc_ids` is passed as `input.doc_ids or None` (`document_retrieval.py:31`). The executor first drops any IDs not in `state["available_documents"]` (`executor.py:52-63`).
- The query is whatever the LLM wrote into the plan step, cut to 500 characters (`executor.py:19,49-51`). **It is not the user's question.** The tool-selector example rewrites "What does the document say about risks?" to `{"query": "risks"}` (`tool_selector.py:55`).
- Returns `DocumentRetrievalOutput(chunks=list[ChunkResult])` (`document_retrieval.py:49`; schema `:21-22`). The executor stores `result.model_dump(mode="json")` in `tool_results[step_key]` (`executor.py:83`). It converts each chunk to a `ChunkDict` `{content, metadata, score}`; the metadata adds `chunk_id`, `document_id`, `document_filename` and `document_type` (`executor.py:209-227`). Chunks are deduplicated by exact `content` (`executor.py:248-256`).

### A4. Filter keys read vs keys written: do the filters ever match?

| Filter | `_apply_filters` reads | Written by `_build_chunk_result` (`retrieval.py:58-64`) | Written by ingestion `chunk_metadata` (`ingestion.py:310-315`) | Matches? |
|---|---|---|---|---|
| ticker | `meta["ticker"]` (`document_retrieval.py:58`) | `doc_ticker` | — | **Never.** The key is missing, so `None != "AAPL"` and every chunk is dropped |
| doc_type | `meta["doc_type"]` (`:60`) | `doc_type` = enum value, e.g. `"10-K"`, `"10-Q"` | — | **Only on an exact enum value.** `"10-K"` matches; `"10k"`, `"annual"` and `"10-k"` do not |
| fiscal_year | `meta["fiscal_year"]` (`:62`) | — (only `doc_filing_date`, an ISO string) | — | **Never** |

Ingestion writes only `page_numbers`, `chunk_index`, `source_filename` and `file_type` (`ingestion.py:310-315`). Retrieval adds `doc_filename`, `doc_ticker`, `doc_type` and `doc_filing_date` (`retrieval.py:58-64`).

Any call with `ticker` or `fiscal_year` set therefore returns **zero chunks**. The unit test hides this by building chunks whose metadata already has a `"ticker"` key (`tests/tools/test_document_retrieval.py:15-20,56-64`). The prompts do not advertise these fields (`tool_selector.py:33`, `planner.py:20`), but `model_validate` accepts them if the LLM emits them (`executor.py:65`, `tool_selector.py:119`). Phase 0 cannot fix this, because `document_retrieval.py` has no owner among T1–T4. `run_answers.py` should flag runs where `state["plan"][*].input` contains `ticker` or `fiscal_year`.

### A5. Fields that give a chunk's pages and text; quote normalisation

From `ChunkResult` (`schemas/document.py:39-46`):
- Text: `content` (`:43`), the exact stored chunk text (`retrieval.py:57`).
- Pages: `metadata["page_numbers"]` (list[int]), coming from `chunk_metadata` via `**(chunk.chunk_metadata or {})` (`retrieval.py:59`; written at `ingestion.py:311`).
- Identity: `chunk_id`, `document_id`, `metadata["chunk_index"]`, `metadata["source_filename"]`, `metadata["doc_filename"]`, `document_filename`.

So "contains `answer_quote` OR overlaps `answer_pages`" can be computed from the returned results alone, with these caveats:
- **Page semantics.** PDF pages are 0-based pypdf indices (`ingestion.py:57`), not the printed folio and not 1-based viewer numbers. HTML and TXT always give `[0]` (`ingestion.py:129,143`). DOCX gives groups of 30 segments (`:93-98`) and CSV gives groups of 10 rows (`:104-122`). Only PDF page labels carry information, and they need an explicit convention.
- **Page attribution drift.** Character offsets come from decoding single tokens, falling back to byte length on `UnicodeDecodeError` (`ingestion.py:169-176`). Offsets can drift on non-ASCII text, so a chunk's `page_numbers` can be off by one near page edges.
- **Quote normalisation `metrics.py` will need:**
  - Collapse all whitespace, including `\n`, `\t` and `\xa0` (EDGAR HTML uses `&nbsp;` heavily, and `get_text(separator=" ")` at `ingestion.py:140` inserts spaces between inline elements).
  - Rejoin PDF line-end hyphenation (`reve-\nnue`).
  - NFKC-normalise ligatures (`ﬁ`, `ﬂ`) and fold curly quotes and apostrophes, en/em dashes and minus signs (`−` vs `-`).
  - Normalise currency and number spacing. EDGAR tables put `$` and the figure in separate cells, which come out as `$ 391,035`. Negatives are often written `(1,234)`.
  - Match case-insensitively.
  - Allow for `�` at chunk edges. `enc.decode(all_tokens[start:end])` (`ingestion.py:195`) can split a multi-byte character.
- **Chunk boundaries.** Chunks are 800 tokens with 100 tokens of overlap (`ingestion.py:187-188,217`). A quote longer than about 100 tokens may not sit wholly inside any single chunk. Keep `answer_quote` short, or use a fuzzy or partial-overlap match.

### A6. Span boundaries (for T4)

| Span | Lines | Candidate counts available there | Existing structlog event |
|---|---|---|---|
| **embed** | `100-105` | n/a (one query vector, 1536 dims) | none. `retrieval_called` (`91-98`, DEBUG) runs just before, with `query_length`, `top_k`, `doc_ids_filter_count` |
| **vector search** | `107-128` (+ empty early-return `130-140`) | `candidate_k` (`108`); `len(rows)` (`128`) | `retrieval_complete` with `results_count=0` on early return (`131-139`) |
| **full-text search** | `148-153` (call); `_fts_query` `211-241` | `len(fts_rows)` | `fts_query_failed` WARNING (`153`) |
| **merge** | `155-189` | `len(rows)`, `len(fts_rows)`, `len(merged)` (pre-truncation, `179-185`), `len(candidates)` (`187`); `hybrid_search_applied` flag | `hybrid_search_applied` DEBUG (`191-196`): `fts_candidate_count`, `vector_candidate_count`, `merged_candidate_count` (post-truncation) |
| **rerank** | `198` → `_rerank` `243-266` | `len(candidates)` in, `len(reranked)` out; disabled or failed/fallback path | `reranker_applied` DEBUG (`257-262`), `reranker_failed` WARNING (`265`), `reranker_load_failed` (`34`) |
| (end) | `200-208` | `len(results)`, `top_score` | `retrieval_complete` DEBUG |

Notes for T4:
- The rerank span must cover the three exits: empty (`247-248`), disabled (`252-253`), and thread/fallback (`255-266`).
- `_rerank_sync` runs under `asyncio.to_thread` (`256`). That copies contextvars, so a parent span opened in the coroutine still applies.
- The early return at `130-140` must close any open span.
- Do not log the 1536-float vector, the `AsyncSession` or the full chunk contents as span inputs or outputs. With `@traceable` on `retrieve`, `db` would be serialised by default.

---

## B. Ingestion (seed_corpus.py)

### B7. Entry point; running in-process; prerequisites

```python
# backend/app/tasks/ingestion.py:224-231
@celery_app.task(bind=True, max_retries=3, name="app.tasks.ingestion.ingest_document")
def ingest_document(self, document_id: str, file_path: str, file_type: str, conversation_id: str) -> None:
```
All arguments are strings. `file_type` must be one of `pdf | docx | csv | txt | html` (`ingestion.py:147-156`).

**Can it run synchronously in-process? Yes.**
- The body is fully synchronous. It uses a psycopg2 engine built from `DATABASE_URL` with `+asyncpg` swapped for `+psycopg2` (`ingestion.py:24-28`) and a sync OpenAI client (`:273`). Nothing needs a broker.
- Celery library behaviour (not in this repo): calling the task object directly, `ingest_document(doc_id, path, "html", conv_id)`, runs the body with `self.request.retries == 0`. In that mode `self.retry(...)` re-raises the original exception instead of scheduling a retry. That exception is caught by the outer `except Exception` at `ingestion.py:341`, which marks the document `failed`. There is no back-off.
- Importing the module imports `app.celery_app` (`ingestion.py:20`). That builds a `Celery(...)` object with `broker=REDIS_URL` (`celery_app.py:5-10`) but does not connect at import.
- Call it outside any running asyncio loop, or via `asyncio.to_thread`: it blocks on embedding calls and a 1 s sleep between batches (`ingestion.py:282-283`).

**What must exist first:**
- **The `Document` row.** `db.get(Document, uuid)` (`ingestion.py:242`) is not checked for `None`. A missing row raises `AttributeError` at `:243`. That is caught at `:341`, and because `doc is None` (`:346`) the task returns silently.
- **The status column.** It can start at anything. It is set to `processing` (`:243`), then to `ready` (`:326`) or `failed` (`:259,288,347`).
- **The file.** `file_path` must exist on the local disk of the process running the task (`_extract_pages` opens it directly, `:249`). The file is deleted in `finally` only when `self.request.retries >= self.max_retries` (`:358-359`). On a direct call that is `0 >= 3`, so the seed script's source files are never deleted.
- **Redis is not required.** `_publish_status` catches every exception and logs `redis_publish_failed` (`:42-49`). The client is lazy (`:29`). An unreachable but routable `REDIS_URL` host could still add a connect delay per publish; there are four or more publishes per document.
- **Failures are swallowed.** The task returns `None` on every path. `seed_corpus.py` must re-read `Document.status`, `chunk_count` and `error_message` after each call.
- **Single-worker constraint.** If the seed script instead uses `.delay()`, the worker must be able to see `file_path`. Only one worker, inside the API container, may consume the queue, so the path must be inside that container (`chat.py:124` writes to `/app/uploads/`). Running in-process avoids this.

### B8. What is written per chunk; page numbers; HTML vs PDF

Per `DocumentChunk` row (`ingestion.py:302-318`; model `models/document.py:69-102`):

| Column | Value |
|---|---|
| `id` | default `uuid4` (`models/document.py:72`) |
| `document_id` | `doc.id` |
| `user_id` | `doc.user_id` (from the Document row) |
| `conversation_id` | `uuid.UUID(conversation_id)` from the **task argument**, not `doc.conversation_id` (`ingestion.py:301,306`) |
| `chunk_index` | sequence number |
| `content` | `enc.decode(tokens[start:end])`, 800 tokens, 100 overlap, `cl100k_base` (`:163,187-195`) |
| `embedding` | `text-embedding-3-small`, batches of 200 (`:271-281`) |
| `metadata` (JSONB, attr `chunk_metadata`) | `{"page_numbers": [...], "chunk_index": n, "source_filename": doc.filename, "file_type": file_type}` (`:310-315`) |
| `content_tsv` | generated `to_tsvector('english', content)` (`models/document.py:91-96`; migration `0011`) |
| `created_at` | server default |

Then `doc.chunk_count`, `status=ready` (`:325-328`).

**How `page_numbers` is computed** (`ingestion.py:179-205`). Pages are joined with `"\n"`. Each page gets a character range. A chunk's pages are every page whose range intersects the chunk's character span, using token-to-character offsets from `:167-176`.

**How meaningful that is per format:**
- **HTML:** `_parse_html` returns `[(0, "\n".join(parts))]` (`:143`). One logical page, so every chunk is `[0]`. Page numbers carry no information.
- **PDF:** one entry per pypdf page, **0-based** (`:57`). That is meaningful, but it is not the printed page number in the filing.
- **HTML duplication:** `soup.find_all(["p","div","h1".."h6","table"])` returns nested elements, and each one's `get_text` is appended (`:139-142`). A `div` that wraps `p` elements emits its text once for itself and once per child. EDGAR 10-K HTML is deeply `div`-nested, so expect heavy duplication: the same passage in several chunks, and tables flattened twice or more. The iXBRL hidden header (`ix:header`, usually in a hidden `div`) is not removed (only `script`/`style` are, `:136-137`), so raw XBRL facts can leak into chunks.

**Accepted formats:** `pdf`, `docx`, `csv`, `txt`, `html` (`ingestion.py:147-153`). Anything else raises `ValueError` (`:155-156`).

**Which is the better input for an EDGAR 10-K?**
- EDGAR's primary document is HTML (iXBRL). Production ingests EDGAR filings as `html` (`document_finder.py:203`; `sec_filing.py:200`). For production fidelity, use HTML, and label relevance by `answer_quote` only.
- PDF gives usable page labels, but EDGAR rarely provides one, so the seed script would have to render one itself. That is a corpus production never sees.
- Do not reuse `document_finder`'s SEC download for the 10-Q. It pulls the full submission `.txt` (`:171`) and extracts only `<TYPE>10-K` sections (`:190-196`). For a 10-Q it falls back to the entire submission file, exhibits and XBRL included (`:198-200`). Download the primary-document `.htm` from the filing index instead.

### B9. Rows required before ingestion; what scopes chunks

| Row | Required columns | Source |
|---|---|---|
| `User` | `clerk_user_id` (text, unique, NOT NULL). Everything else has a default or is nullable | `models/user.py:15-21` |
| `Conversation` | `user_id` (FK users). `deleted_at` must stay NULL if `MemoryManager.load_memory` will ever see it (`state.py:96-104`), which the graph does not call | `models/conversation.py:21-32` |
| `Document` | `user_id`, `conversation_id`, `filename`, `doc_type` (enum values `"10-K"`, `"10-Q"`, …; `values_callable` at `models/document.py:49`). `status` defaults to `pending` | `models/document.py:33-63` |
| `Document` (recommended) | `ticker` and `filing_date`. They feed `doc_ticker` and `doc_filing_date` in chunk metadata (`retrieval.py:61,63`), `available_documents` (`chat.py:622-631`), and `document_finder`'s duplicate check (`document_finder.py:108-126`) | — |

**What scopes chunks:** `DocumentChunk.user_id` and `DocumentChunk.conversation_id`. Both the vector and FTS queries filter on them (`retrieval.py:112-116,224-229`), plus the optional `document_id IN doc_ids`.
- The golden set must therefore know the `(user_id, conversation_id)` that holds each question's filing. Either all 10 filings go in one conversation, or there is one conversation per filing or company and each question carries its `conversation_id`. This choice changes difficulty: retrieval over 10 filings at once is much harder than over 1.
- `seed_corpus.py` must also pass a `conversation_id` to `ingest_document` equal to `Document.conversation_id`. Ingestion does not check this (`ingestion.py:301`).

---

## C. Agent (run_answers.py)

### C10. Initial state built by chat.py, field by field

`chat.py:220-243` builds `initial_state` and invokes it with `config = RunnableConfig(run_id=uuid4())` (`:245-246,258`).

| Field | Value in chat.py | Used by |
|---|---|---|
| `user_id` | `str(user_id)` | executor injects it into retrieval input (`executor.py:44`) |
| `conversation_id` | `str(conversation_id)` | same (`executor.py:45`) |
| `query` | the raw message | router (`router.py:94,107`), tool selector/planner, synthesizer (`synthesizer.py:177,209`) |
| `model` | `Form("gpt-4o")` default (`chat.py:512`) | synthesizer model (`synthesizer.py:190`) |
| `classification` | `"simple"` (overwritten by the router) | `tool_selector.py:71`, `planner.py:85` |
| `plan` | `[]` | — |
| `tool_results` | `{}` | — |
| `retrieved_chunks`, `reranked_chunks` | `[]` | — |
| `retrieval_quality_score` | `1.0` | unused in the current graph (no evaluator node, `graph.py:55-103`) |
| `rag_used` | `False` | — |
| `relevance_score` | `None` | unused in the graph |
| `retry_count` | `0` | unused in the graph |
| `conversation_summary` | from `MemoryManager.load_memory` (`chat.py:601`) | router context (`router.py:98-99`), synthesizer (`synthesizer.py:195-196`) |
| `recent_messages` | the last 3 messages, **including the just-saved user message** (`chat.py:573-584` then `:601`) | router context (`router.py:100-102`), synthesizer (`synthesizer.py:198-202`) |
| `final_output` | `""` | — |
| `error` | `None` | routing (`graph.py:26,38,44,50`) |
| `analyst_profile` | `load_user_memories` (`chat.py:603-608`) | synthesizer (`synthesizer.py:204-207`) |
| `has_uploaded_documents` | `len(ready_docs) > 0` (`chat.py:621`), or True if files were uploaded (`:648-649`) | router hint (`router.py:96-97`), tool selector (`tool_selector.py:75`), planner (`planner.py:88-90`) |
| `available_documents` | up to 20 ready docs: `{id, filename, doc_type, ticker, filing_date}` (`chat.py:610-631`) | tool selector/planner prompt context; executor `doc_ids` validation (`executor.py:53`) |
| `portfolio_data`, `chart_data` | `None` | — |

**Needed for the document-retrieval path:**
- `user_id` and `conversation_id` as strings. `AgentState` must hold only JSON primitives (`state.py:4-10`).
- `query`.
- `has_uploaded_documents=True`. Without it the tool selector is not told to prefer `document_retrieval` (`tool_selector.py:43`) and may return `null`, which takes the LLM-only path.
- `available_documents` populated. Otherwise any LLM-emitted `doc_ids` are dropped (`executor.py:52-63`), and targeted retrieval cannot happen.

Nodes index `state["query"]`, `state["classification"]`, `state["user_id"]` and `state["conversation_id"]` directly, so those keys must be present. Mirroring the full dict above is safest. Headless runs should use empty `recent_messages` and `conversation_summary`, and `analyst_profile={}`, to avoid contamination between questions.

### C11. What the graph needs to run headless

- **Stream-queue contextvar: not needed.** `_event_queue` defaults to `None`, and `emit_event` does nothing then (`stream_context.py:6,13-16`). If a queue *is* set and never drained, `put_nowait` on an unbounded `asyncio.Queue` never blocks; it only grows.
- **No SSE consumer:** nothing in the graph waits on one. The synthesizer streams from OpenAI and collects tokens itself (`synthesizer.py:233-250`).
- **DB sessions:** the tools open their own `AsyncSessionFactory()` sessions (`document_retrieval.py:24`). Requirements are the same as A1: one event loop, the Windows selector policy, `.env`/`DATABASE_URL`, and models imported.
- **Redis: not needed for router → tool_selector/planner → document_retrieval → synthesizer.** It *is* needed by `document_finder` (`document_finder.py:38-39,78,298`), `sec_filing` (`sec_filing.py:34-35,72`) and the EDGAR rate limiter (`rate_limiter.py:26-33`).
- **Blocking hazard: `document_finder` waits for confirmation.**
  - It emits a `confirmation_required` event, then polls Redis for `confirm:{token}` for `_CONFIRM_TTL = 120` s before returning `cancelled` (`document_finder.py:27,46-99`). Headless, nobody answers, so each such step stalls for 120 s. Without Redis, `redis_conn.set` raises, which is caught as a tool error (`executor.py:97-106`).
  - Before that, it makes live EDGAR calls (`:138-143`), which require `SEC_EDGAR_CONTACT_EMAIL`.
  - It is reachable on golden questions because the router's keyword override uses substring matching (`router.py:107-112`). "get" appears in "tar**get**" and "bud**get**"; "sec" appears in "**sec**ond", "**sec**tor" and "**sec**urities"; "filing" and "10-k" are common. Any such question becomes `complex`, and the planner may add a `document_finder` step.
  - It short-circuits to `duplicate` if a ready `Document` with the same `ticker` and `doc_type` (and year, if given) exists in the conversation (`:108-126`). That is one more reason to set `ticker` and `filing_date` in the seed. But `scalar_one_or_none()` (`:119`) raises if two rows match, for example two AAPL 10-Ks.
  - On `ready`/`duplicate`, the executor runs an extra default retrieval with the raw query (`executor.py:159-176`), which adds chunks.
- **Auth:** none inside the graph. `clerk_auth` applies only at the HTTP layer. The `User` row is needed only for foreign keys.
- **LangGraph config:** no checkpointer, no `thread_id`, no `interrupt` (`graph.py:108`). The graph is acyclic, so the default recursion limit is fine. `chat.py` passes only `run_id` (`:245-246`), and uses it to fetch the LangSmith trace URL (`:359-370`).
- **Work done outside the graph, in chat.py, which a headless `ainvoke` skips:** persisting the user and assistant messages, `extract_memories.delay` (which would need the broker, `chat.py:349-357`), the trace-URL update, and summary regeneration. None of it is needed for scoring.

### C12. Where answer, chunks and sources live in the final state

| What | Where | Notes |
|---|---|---|
| Final answer | `final_state["final_output"]` (`synthesizer.py:250,270`) | Also the fixed no-docs message (`:178-180`). Missing when a node failed: `error` is set and routing ends the graph (`graph.py:49-52`; `synthesizer.py:272-274`) |
| Chunks given to the synthesizer | `final_state["reranked_chunks"][:10]` (`synthesizer.py:171,224-229`) | `reranked_chunks is all_chunks` (`executor.py:185`). `retrieved_chunks` is the same list (`executor.py:199-200`). Each is a `ChunkDict` `{content, metadata, score}`; `metadata` has `chunk_id`, `document_id`, `document_filename`, `page_numbers`, `doc_ticker`, etc. (`executor.py:214-224`) |
| What the synthesizer prompt also contains | `tool_results` envelopes, JSON-dumped and **truncated to 4000 characters** (`synthesizer.py:212-221`) | In the RAG path the retrieval envelope counts as `successful`, so the prompt holds the chunks twice: a truncated JSON copy and the labelled `[N]` copy. A faithfulness judge should use the `[N]` list as its context |
| Cited sources | **No state field.** Only inline `[N]` markers in `final_output`, where `[N]` refers to `reranked_chunks[N-1]` for N ≤ 10 (`synthesizer.py:19,226-228`) | The `sources` SSE event carries the whole `reranked_chunks` list, not the cited subset (`executor.py:188-189`) and only when a queue is set. Evaluators must parse `\[(\d+)\]` |
| Path taken | `classification`, `plan` (with the LLM's retrieval `query`, `doc_ids`, filters), `tool_results`, `rag_used` (`executor.py:186,201`) | Use these to tell RAG answers apart from LLM-only or tool-only answers |

### C13. Existing "not found" or abstention instructions

- RAG prompt, rule 5: *"If the documents do not contain enough information to answer the query, say so explicitly."* (`synthesizer.py:21`). Rule 1: *"Base your answer ONLY on the document chunks provided. Do not use outside knowledge."* (`:17`).
- Tools prompt, rule 5: *"If tool data is insufficient to answer, say so explicitly."* (`:33`).
- LLM-only prompt, rule 4: *"If the question is outside your knowledge, say so honestly."* (`:44`).
- Hard-coded guard: *"No documents uploaded yet. Please attach a file to get started."* (`synthesizer.py:178`). It fires only when there are no chunks, **no successful tool**, and the query has a document keyword (`:50-60,177`). A successful retrieval with zero chunks still counts as `successful`, so the guard does not fire then.
- **No fixed wording is produced.** Abstention is free text from the LLM at temperature 0.2 (`synthesizer.py:240`). Retrieval has no similarity threshold, so any conversation with chunks always returns `top_k` of them (`retrieval.py:120-128`), and the RAG prompt is always chosen (`synthesizer.py:183-184`). Detecting correct abstention needs an LLM judge, or a phrase list checked against observed outputs.
- If the tool selector returns `null`, the LLM-only prompt answers from the model's own knowledge (`synthesizer.py:187-188`). For well-known 10-K figures this can pass a figure-match check without any retrieval. Gate scoring on `rag_used`.

---

## D. Tracing and tests

### D14. LangSmith tracing today

- **How it is enabled.** The FastAPI `lifespan` copies settings into environment variables: `LANGCHAIN_API_KEY`, `LANGCHAIN_TRACING_V2` and `LANGCHAIN_PROJECT` (`main.py:20-22`). The sources are `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT="fincopilot-dev"` and `LANGCHAIN_TRACING_V2=True`, all defaults (`config.py:20-22`). LangGraph/langchain-core then trace graph and node runs automatically.
- **A standalone script gets no traces by default.** pydantic-settings reads `.env` into `settings` but does not export to `os.environ`, and the lifespan never runs outside uvicorn. The `httpx.ASGITransport` used in tests does not run the lifespan either. A script must set the same variables itself, or the shell must have them, before any tracing call. langsmith caches some environment lookups, so set them early. Celery workers do not set them either (`celery_app.py` has no such code).
- **`@traceable` / `langsmith.trace`:** not found anywhere in `backend/app` or `backend/tests`. The only langsmith use is `langsmith.Client().read_run(...)` in `chat.py:363-364`.
- **OpenAI calls do not appear as LLM runs.** `openai_client` is a plain `AsyncOpenAI` (`openai_client.py:10`), not `wrap_openai`. Retrieval builds its own client (`retrieval.py:100`). Traces show node spans only.
- **Version:** `langsmith>=0.1.0`, unpinned (`pyproject.toml:33`; `requirements.txt:26`). Installed in `backend/venv`: **0.8.5** (`venv/Lib/site-packages/langsmith-0.8.5.dist-info`). `langchain-core==1.4.0` and `langgraph==1.2.1` are pinned (`pyproject.toml:34-35`).

### D15. How retrieval tests mock embeddings and set up pgvector

- **Embedding mock.** `patch("app.services.retrieval.openai.AsyncOpenAI", return_value=_mock_openai(vec))`. `_mock_openai` returns a `MagicMock` whose `embeddings.create` is an `AsyncMock` returning `.data[0].embedding = vec` (`test_retrieval_service.py:114-119,128`). The target resolves to the `openai` module object, so this patches `openai.AsyncOpenAI` globally for the duration of the `with` block.
- **Test database.** `fincopilot_test`, made by replacing the last path segment of `DATABASE_URL` (`tests/conftest.py:24-25`; again in `test_retrieval_service.py:17-18`), with `NullPool` (`conftest.py:30`).
- **Schema setup.** A session-scoped autouse fixture runs `DROP SCHEMA public CASCADE`, `CREATE EXTENSION IF NOT EXISTS vector`, creates the enum types, then `Base.metadata.create_all` (`conftest.py:36-58`). **There is no Alembic**, so the HNSW index (migrations `0006`/`0007`) and the GIN index on `content_tsv` (migration `0011`) **do not exist in tests**. `content_tsv` does exist, as a `Computed` column on the model. Tests therefore always run exact vector and FTS scans.
- **Session fixtures.** The retrieval tests override `db` with a fresh NullPool engine per session (`test_retrieval_service.py:21-38`). Fixtures run on the function loop (`pytest.ini:2-3`). Helpers `make_conversation`, `make_document` and `make_chunk` are defined locally in the test module (`:67-111`). `make_chunk` sets no `chunk_metadata`, so test chunks have no `page_numbers`.
- **Agent tests** override `setup_test_db` with a no-op (`tests/agent/conftest.py:4-7`). They are pure unit tests with no database.
- **Can a span test reuse this? Yes.** Use the same `_fresh_session`, the `make_*` helpers (copy them: they are private to the test module) and the `AsyncOpenAI` patch, plus a mocked or captured LangSmith client with tracing explicitly enabled, since the environment variables are not set in tests. Span tests will exercise only the exact-scan path, never HNSW.

### D16. Risks: forced production changes and ownership breaks

1. **T4 spans change production I/O.** `LANGCHAIN_TRACING_V2` defaults to `True` (`config.py:22`) and the lifespan exports it (`main.py:21`). Spans added to `retrieval.py` will therefore be sent from the production API process inside the existing graph traces. This changes observability only: no control flow or results change, provided spans wrap without altering the early return (`retrieval.py:130-140`) or the exception swallowing (`152-153`, `264-266`). The spec should state this is accepted. It must also forbid tracing `db`, the query vector and full chunk contents.
2. **T1 needs stage-level data only T4 can expose.** `retrieve()` returns only the final list. Any per-stage metric (vector-only recall, FTS-only recall, pre-rerank pool recall) needs either T4 to put candidate IDs on span outputs, or a hook in `retrieval.py`. T1 does not own `retrieval.py`. If Phase 0 wants stage metrics, the spec must assign that interface to T4. Otherwise T1 reports final-list metrics only.
3. **T1/T2/T3 interface not owned.** `run_retrieval.py` (T1) and `run_answers.py` (T3) both need T2's `user_id`, `conversation_id` and `document_id` mapping per filing. That manifest is not in the ownership list. Put it under `backend/evals/golden/` (T2) with a fixed schema.
4. **Fixing the filter-key mismatch would be a production change** (A4) in `document_retrieval.py`, which nobody owns in Phase 0. Phase 0 must measure around it, not fix it.
5. **The headless `document_finder` stall** (C11) can be avoided only in the harness: stub `TOOL_REGISTRY["document_finder"]`, or rely on the `duplicate` short-circuit by seeding `ticker`/`doc_type`/`filing_date`. Changing the router or the tool would be a production change.
6. **`run_retrieval` uses the raw question; production uses an LLM-rewritten query** (A3). Phase 0's retrieval numbers will not equal in-agent retrieval quality. `run_answers.py` can record `plan[*].input.query` to measure in-agent recall without any production change.
7. **Ingestion fidelity.** `seed_corpus.py` must call the production `ingest_document`, not reimplement chunking, so later phases compare against real chunks. Calling it in-process changes nothing in production.
8. **Config drift.** Results depend on the local `.env` (`HYBRID_SEARCH_ALPHA`, `RERANK_ENABLED`). The deployed values are not visible in this repo. Write them into every run's output.
9. **Existing `EvalRun` model** (`models/eval.py:12-24`; table `eval_runs`, with faithfulness, answer-relevancy, context-recall and context-precision columns) is registered in `models/__init__.py:4`. Nothing in Phase 0's plan writes to it. Writing to it from `backend/evals/` would be a database side effect, so decide explicitly (see open questions).

---

## Findings

| ID | Severity | File:line | Finding | Phase 0 impact |
|---|---|---|---|---|
| F1 | blocker | `app/tasks/ingestion.py:143` | HTML is parsed into one page, so every chunk has `page_numbers == [0]` | The "overlaps `answer_pages`" rule is meaningless for an EDGAR HTML corpus. Spec must restrict relevance to `answer_quote` for HTML, or ingest PDF |
| F2 | design input | `app/tasks/ingestion.py:57` | PDF `page_numbers` are 0-based pypdf indices, not printed 10-K page numbers | T2 must label `answer_pages` in the same 0-based index convention |
| F3 | design input | `app/services/retrieval.py:108,172-187` | The candidate pool is `3·top_k`; min-max normalisation and missing-side zeros depend on the pool; truncation happens after the merge | `top_k=50`[:5] ≠ `top_k=5`. T1 must call once per k, with `top_k=5` matching production |
| F4 | design input | `alembic/versions/0007_hnsw_index.py:29-32`; `retrieval.py:120-126` | HNSW index with default `ef_search` and post-filtering (pgvector behaviour) may cap the vector pool below `LIMIT 150` | Recall@50 may be capped by the ANN stage. Check with `EXPLAIN` on the seeded DB |
| F5 | design input | `app/tasks/ingestion.py:139-142` | `find_all` over nested `div`/`p`/`table` emits the same text several times | Many chunks per question will be "relevant". Recall (multi-relevant) is pushed down. Prefer Hit@k/MRR, or collapse duplicates by quote |
| F6 | design input | `app/tools/document_retrieval.py:58-62` vs `app/services/retrieval.py:58-64` | Filters read `ticker`/`fiscal_year`/`doc_type`; chunks carry `doc_ticker`/`doc_filing_date`/`doc_type` | Any ticker or fiscal_year filter returns 0 chunks. `run_answers` should flag plans that contain filters. Not fixable in Phase 0 |
| F7 | note | `tests/tools/test_document_retrieval.py:15-20,56-64` | The unit test builds chunks with a `ticker` metadata key, so it hides F6 | — |
| F8 | design input | `app/tasks/ingestion.py:341-353,242-246` | The task swallows every failure and returns silently if the `Document` row is missing | `seed_corpus.py` must re-read `status`, `chunk_count` and `error_message` and fail loudly |
| F9 | note | `app/tasks/ingestion.py:42-49,224` | Redis publish errors are caught; direct calls run without a broker | In-process seeding is viable; no Redis or Celery needed |
| F10 | design input | `app/services/retrieval.py:112-116`; `ingestion.py:301,306` | Chunks are scoped by `user_id` and `conversation_id`; the chunk's conversation comes from the task argument | The spec must pick one conversation for the whole corpus or one per filing, and T2 must emit a manifest |
| F11 | design input | `app/tools/document_finder.py:27,46-99`; `app/agent/router.py:107-112` | `document_finder` polls Redis for 120 s for a human "yes"; the router's substring override sends many 10-K questions to `complex` | Headless runs can stall 120 s per occurrence and make live EDGAR calls. Stub the tool in the harness, or seed `ticker`/`doc_type` so `duplicate` short-circuits |
| F12 | design input | `app/agent/executor.py:49-51`; `tool_selector.py:33,55` | Production retrieval uses an LLM-rewritten query, truncated to 500 characters, with default `top_k=5` | `run_retrieval` results ≠ in-agent retrieval. Capture `plan[*].input.query` in `run_answers` |
| F13 | design input | `app/agent/synthesizer.py:224-229`; `executor.py:185-189` | No cited-sources field; citations are inline `[N]` pointing to `reranked_chunks[N-1]` (N ≤ 10) | Evaluators must parse `[N]` and map it to chunks to score faithfulness and citations |
| F14 | design input | `app/agent/synthesizer.py:21,177-180`; `retrieval.py:120-128` | Abstention is free text; there is no retrieval score threshold, so chunks always come back | Correct-abstention scoring needs an LLM judge; unanswerable questions still go down the RAG path |
| F15 | design input | `app/agent/synthesizer.py:183-188` | When no tool is selected, the LLM-only prompt answers from model knowledge | Figure match can pass with no retrieval. Gate on `rag_used` and record `plan` |
| F16 | design input | `app/main.py:20-22`; `config.py:20-22` | Tracing environment variables are exported only in the FastAPI lifespan | Standalone eval scripts get no traces unless they set the variables themselves |
| F17 | design input | `app/config.py:22`; `main.py:21` | Tracing is on by default in production | T4 spans add LangSmith payloads to production traces. The spec must accept this and forbid logging `db`, vectors and full content |
| F18 | design input | `app/services/retrieval.py:71-79,198` | `retrieve()` returns only the final list | Stage-level metrics for T1 need T4 to expose candidate IDs. This interface must be assigned in the spec |
| F19 | note | `app/config.py:31,35`; `retrieval.py:178,252` | `HYBRID_SEARCH_ALPHA` and `RERANK_ENABLED` are read at call time from `.env`; rerank is off by default | Record both values in every eval run's output |
| F20 | note | `app/tools/document_finder.py:189-200` | The SEC download extracts only `<TYPE>10-K`; a 10-Q falls back to the full submission `.txt` | `seed_corpus` should fetch the primary `.htm` directly, not reuse this path |
| F21 | note | `app/agent/synthesizer.py:212-221` | The RAG prompt also includes the retrieval JSON, truncated to 4000 characters | The faithfulness judge's context should be the `[N]` chunk list |
| F22 | note | `tests/conftest.py:36-58` | The test schema comes from `create_all`, with no HNSW or GIN indexes | Span and metric tests run exact scans only |
| F23 | note | `pyproject.toml:33`; `venv/.../langsmith-0.8.5.dist-info` | langsmith is unpinned; 0.8.5 is installed. `openai_client` is not wrapped (`openai_client.py:10`) | Pin langsmith if T3 relies on `evaluate`/`aevaluate` APIs. LLM calls will not appear as LLM runs |
| F24 | note | `tests/conftest.py:19-21`; `config.py:44` | asyncpg on Windows needs the selector loop; `.env` is resolved relative to the working directory | Eval scripts must set the loop policy and run from `backend/` |
| F25 | note | `app/tasks/ingestion.py:169-176,195` | Token-to-character offset fallback and token-boundary decoding can produce `�` and shift page edges | Quote matching must tolerate edge artefacts; page edges may be off by one |
| F26 | note | `app/models/eval.py:12-24` | An `EvalRun` table already exists with faithfulness and recall columns | Decide whether Phase 0 writes to it; it is not in the current plan |
| F27 | note | `docs/specs/hybrid-search.md:118-129` | The spec's `retrieve` signature lacks `doc_ids` | The spec is out of date; the code is the source of truth |

---

## Open questions for the spec

1. **Corpus format.** Production-faithful EDGAR HTML (labels by `answer_quote` only), or rendered PDF (usable 0-based page labels, but not what production ingests)? If HTML, should `answer_pages` be dropped from the relevance rule entirely?
2. **Conversation layout.** All 10 filings in one conversation, or one per filing or company? This sets retrieval difficulty, and decides whether `doc_ids` targeting is tested.
3. **The k protocol.** Separate `retrieve` calls per k (`top_k=5/10/50`), or one `top_k=50` call sliced, with the known deviation (F3) documented? Is `top_k=5` @5 the headline metric?
4. **Recall definition with duplicated HTML text (F5).** Should chunks be counted per distinct quote occurrence, or should Hit@k/MRR be the primary retrieval metrics?
5. **Stage metrics.** Does Phase 0 need vector-only, FTS-only and pre-rerank recall? If so, the spec must assign T4 to expose candidate IDs in span outputs (F18), which affects the production trace payload (F17).
6. **Headless `document_finder`.** Stub it in `run_answers.py`, or seed `ticker`/`doc_type`/`filing_date` and rely on the `duplicate` short-circuit? What should happen when the planner emits a year that does not match?
7. **Filter bug (F6).** Record it as a known production defect for a later phase. Should golden questions avoid wording that tempts the LLM into `ticker` or `fiscal_year` filters, or deliberately include some to measure the damage?
8. **Abstention.** Which judge prompt and phrase list? Is there a target rate for unanswerable questions, given that retrieval never returns empty?
9. **Answer-eval query capture.** Should `run_answers.py` re-score retrieval using the in-agent rewritten query (`plan[*].input.query`) and the chunks returned, to report in-situ Recall@5 next to `run_retrieval`?
10. **Config capture.** Which settings are frozen for the Phase 0 baseline: `HYBRID_SEARCH_ALPHA`, `RERANK_ENABLED`, `SYNTHESIZER_MODEL`/`model` (`gpt-4o` in chat), `ROUTER_MODEL`, `TOOL_SELECTOR_MODEL`? Does `RERANK_ENABLED` match the deployed container?
11. **`EvalRun` table.** Write Phase 0 results to `eval_runs`, or keep them file-only and in LangSmith?
12. **Pin langsmith.** Should `pyproject.toml` pin langsmith (0.8.5 is installed) before T3 builds on `evaluate`/`aevaluate`? That is a dependency change outside T1–T4's listed files.
