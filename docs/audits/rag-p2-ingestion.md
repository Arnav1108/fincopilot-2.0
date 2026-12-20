# Audit: ingestion before RAG v2 Phase 2

- **Status:** report only. No code, test or setting was changed. No live call was made (no OpenAI, EDGAR, Voyage, GitHub Models), no database was used, and nothing was run.
- **Scope:** `backend/app/tasks/ingestion.py` and everything that feeds or reads its output: the four callers, the `Document`/`DocumentChunk` models, the Alembic chain, `retrieval.py`'s use of chunk text, and the eval harness (`seed_corpus`, `golden/`, `metrics`).
- **Code state:** worktree `fincopilot-p2`, branch `rag/p2-ingestion`, base `da80202` (Phase 0 harness, `gpt-6-luna` migration, Phase 1 retrieval v2). Line numbers are for that tree.
- **Method:** reading only. Where a claim needs a real filing, a database or a vendor, it is marked **unverified** and listed in "Not verifiable here". The EDGAR cache (`backend/evals/golden/cache/`) is gitignored and absent from this worktree.
- **IDs:** `F-P2-n` are this audit's findings. `F1`–`F13` are the Phase 0 findings (`docs/audits/rag-p0-eval.md`); `F-P1-n` are the Phase 1 findings.
- **Severity:** *blocker* (Phase 2 cannot be built correctly without dealing with it), *design input* (shapes the spec), *defect* (wrong behaviour today), *note*.

## Summary

| ID | Sev | One line |
|---|---|---|
| F-P2-01 | design input | HTML parser: nested `find_all` duplicates text (Phase 0 F5 is still true) |
| F-P2-02 | blocker | HTML tables are flattened to one run of text; row and column structure is lost |
| F-P2-03 | design input | Every HTML chunk has `page_numbers=[0]`; there is no section or Item concept |
| F-P2-04 | design input | The chunker is fixed 800/100 token windows with hard-coded constants; it cuts tables and sentences |
| F-P2-05 | design input | Chunk text has four consumers (embedding, FTS, reranker, synthesizer); there is no header and no place for one |
| F-P2-06 | design input | Chunk metadata holds only page, index, filename and file type; no section, type or period |
| F-P2-07 | blocker | No fiscal year or period exists anywhere, and the three `filing_date` writers disagree on what the date means |
| F-P2-08 | design input | No chunker version is stored, and no code can tell which chunker produced a row |
| F-P2-09 | blocker | The source file is deleted after ingestion; uploads keep no copy and no URL, so they cannot be re-ingested |
| F-P2-10 | blocker | Re-running ingestion for a document is not idempotent: it appends chunks and nothing prevents duplicates |
| F-P2-11 | defect | F8 is still true: the task never raises, five paths return silently, and a failure to record failure leaves `processing` |
| F-P2-12 | design input | A chunk's `conversation_id` comes from a task argument, not from the document |
| F-P2-13 | design input | Embedding batches are counted in chunks, not tokens; there is no guard for a large chunk |
| F-P2-14 | design input | PDF: 0-based page numbers (F2), text only, no tables, a weak "no text" guard |
| F-P2-15 | note | DOCX: tables are appended after all paragraphs; pages are synthetic |
| F-P2-16 | design input | `fiscal_year` is accepted by the tool and ignored (Phase 1 D7); the data to support it does not exist |
| F-P2-17 | design input | The golden quotes were taken from the v1 flattened text; whether they survive v2 depends on three serialisation rules |
| F-P2-18 | design input | The eval seed path calls the production task in-process with `"html"` hard-coded and one conversation for the corpus |
| F-P2-19 | note | v1 chunking tests pin v1 behaviour; the v1 path must stay byte-identical |
| F-P2-20 | design input | q001 and the known retrieval weaknesses: what chunking can and cannot explain |
| F-P2-21 | note | Migration and deployment facts that constrain Phase 2 (head, indexes, single worker) |

---

## Findings

### F-P2-01. HTML parsing duplicates text (Phase 0 F5, still true)
`_parse_html` (`ingestion.py:132-143`) calls `soup.find_all(["p","div","h1".."h6","table"])` and appends `el.get_text(separator=" ", strip=True)` for every match (`:139-142`). `find_all` returns nested elements, so a `<p>` inside a `<div>` inside a `<table>` is emitted once for each ancestor in the list, and a table is emitted once as a whole and again through every `div`/`p` in its cells. Nothing deduplicates (`:138-143`).
- **Effect:** more chunks than the filing needs (the JPM 10-K produced 1,145 chunks and MSFT's 297, `docs/evals/baseline.md:65-74`), several chunks relevant to one quote (`baseline.md:273`), and ranking slots wasted on copies of one passage.
- **Phase 2 consequence:** removing the duplication changes how many chunks are "relevant" per quote and therefore the metrics' denominators and top-k competition. It is a legitimate part of the v1-versus-v2 difference. It must not leak into v1: the v1 path stays byte-identical (F-P2-19).

### F-P2-02. Tables lose their structure
For a `<table>`, `get_text(separator=" ", strip=True)` (`ingestion.py:140`) joins every cell with one space. Rows, columns, header rows and spanning cells are not marked. The golden quotes show the result: `"Greater China 82,378 28 % 64,377 (4) % 66,952"` (q002), `"Net income $ 120,067 $ 72,880 Up 65% …"` (q025). A `$` or `%` sits in its own cell and becomes its own token.
- **Effect:** a model or reranker reading such a chunk cannot tell which number belongs to which period column. This is the likely cause of the weak figure_table (Hit@5 0.583, `baseline.md:99`) and cross_company results.
- **Effect:** a table is cut by the fixed windows (F-P2-04), so its header row and its data rows can land in different chunks.
- **Unverified here:** the exact cell markup of the pinned filings (inline XBRL, `<td>` splitting of `$`, `%`, `(`, `)`) needs a cached filing.

### F-P2-03. No pages for HTML and no section structure
`_parse_html` returns `[(0, text)]` (`ingestion.py:143`), so `page_numbers` is `[0]` for every HTML chunk (via `:199-205`). SEC filings are HTML in production (`sec_filing.py:200`, `document_finder.py:296`) and in the eval corpus (`seed_corpus.py:566`). No code recognises "Item 1A", "Part II", the table of contents or the notes to the financial statements. A chunk cannot say where it came from in the filing.
- **Hazards for any Item detector (all unverified without a filing, each needs a fixture):** the table of contents lists every Item before the body, so a naive match lands in it; 10-Q Part I and Part II reuse item numbers (Item 1, Item 2); the text contains cross-references such as "see Item 7"; and some filers use non-breaking spaces or line breaks inside "Item 1A.".

### F-P2-04. Fixed windows with hard-coded constants
`_build_chunks` (`ingestion.py:162-219`) tokenises the whole text with `cl100k_base` and cuts 800-token windows with 100 tokens of overlap (`MAX_TOKENS = 800`, `OVERLAP = 100`, local constants at `:187-188`). It knows nothing about paragraphs, headings or tables, so it cuts anywhere. Constants are not in `app/config.py`, and no setting selects a chunker.
- **Also:** `page_numbers` per chunk comes from character overlap with page ranges (`:178-205`), correct for PDF and meaningless for HTML (F-P2-03).
- **Also:** `decode_single_token_bytes` is called once per token (`:169-176`); acceptable at filing size, noted for the larger-table case.

### F-P2-05. One `content` string feeds four consumers
There is a single text column, `DocumentChunk.content`, and four places read it:
1. **Embedding input:** `ingestion.py:282-283` (`input=[c["content"] for c in batch]`).
2. **Full-text search:** `content_tsv` is a stored generated column, `to_tsvector('english', content)` (`models/document.py:95-100`, migration `0011`), GIN-indexed.
3. **Reranker input:** `retrieval.py:878`, `RerankDoc(c.chunk_id, c.content)`.
4. **Synthesizer:** `synthesizer.py:230` renders `[N] [Source: <label>] <content>`. The label is `doc_filename[:60]` only (`synthesizer.py:78-90`).

Consequences for a context header:
- Anything written into `content` reaches all four. A header that should be embedded but not FTS-indexed cannot be done with today's schema.
- The synthesizer's only source label is the filename. For SEC filings the filename is `{ticker}_{filing_type}.{ext}` (`document_finder.py:284`, `sec_filing.py:187`) with no period, so two 10-Qs of one company are indistinguishable to the model unless the text says which quarter. This is the strongest argument for a display header.
- Phase 1's OR-mode stoplist (retrieval-v2 req 53) removes tickers, form names, "fiscal", years and company words from the FTS query. A header that carries exactly those words, if FTS-indexed, would match almost every chunk of a filing under `FTS_MODE=and` (`websearch_to_tsquery` ANDs company and year terms) and would be dead weight under `or`. This is evidence for keeping the header out of FTS by default.
- Changing the generated expression of `content_tsv` rewrites the table and rebuilds the GIN index. A header-aware tsvector is therefore expensive to add later and should be decided now.

### F-P2-06. Chunk metadata is minimal
Chunk metadata is `{page_numbers, chunk_index, source_filename, file_type}` (`ingestion.py:317-322`), stored in `document_chunks.metadata` (JSONB). `retrieval.py:286-300` spreads it into `ChunkResult.metadata`, then adds `doc_filename`, `doc_ticker`, `doc_type`, `doc_filing_date` from the joined `documents` row. The executor spreads it again (`executor.py:216-220`). New metadata keys therefore flow to the agent and the UI with no further code, which is a benefit and a surface to watch (key names become API).
- No `section`, `chunk_type`, fiscal period or chunker version exists.

### F-P2-07. Fiscal year and period do not exist, and `filing_date` means three different things
`Document` has `ticker`, `doc_type` and `filing_date` only (`models/document.py:46-63`). There is no fiscal year, fiscal period or period-end column on `documents` or `document_chunks`. The writers of `filing_date` disagree:
| Writer | Value stored |
|---|---|
| `sec_filing.py:161-166,192` | EDGAR *filed* date (`filed_date`) |
| `document_finder.py:173,275,288` | EDGAR *report* date (`period`, `reportDate`), i.e. the period end |
| `seed_corpus.py:538-542` | `corpus.json` `filing_date`, the *filed* date (for example AAPL 10-K: filed 2026-11-03, period 2026-09-26) |
| `documents.py:77` (upload endpoint) | whatever the caller sends |
| `chat.py:113-119` (chat upload) | not set; `doc_type=other`, no ticker, no date |
- **Effect:** fiscal year cannot be derived from `filing_date`. It also cannot be derived as `year(period_end)`: the golden set treats MSFT's 10-Q for the quarter ended 2026-09-30 as fiscal 2027 (q019) and NVIDIA's 10-Q for the quarter ended 2026-07-26 as fiscal 2027 (q029). Fiscal calendars differ per company (Apple ends in September, Microsoft in June, NVIDIA in January).
- **Candidate source (unverified):** inline-XBRL `dei:` facts on the filing's cover page (document type, period end date, fiscal year focus, fiscal period focus, trading symbol). They exist in modern EDGAR primary documents but must be checked on a cached filing. `corpus.json` also carries `period_of_report`, `form` and `ticker` for the eval corpus (`evals/golden/corpus.json`), which gives an independent cross-check but is not available to production ingestion.
- Existing rows cannot be backfilled from the database alone.

### F-P2-08. No chunker version
Nothing records how a chunk was made. `chunk_metadata` has no version, and there is no column. After Phase 2 the table can hold chunks from two chunkers; without a marker the end-of-project comparison (Phase 1 exit "Input to Phase 2", `phase1-exit.md:109-115`) and selective re-ingestion cannot be done, and `verify_manifest` (`evals/common.py:124-188`) checks only counts. `config_snapshot` (`evals/common.py:396`) records no chunker setting.
- Retrieval has no chunker filter either: all chunks of a conversation are candidates. If one conversation ever holds both versions of a document, results mix them. This must be excluded by construction (see spec).

### F-P2-09. The source file is gone after ingestion
`ingest_document` deletes the file on every exit except a scheduled retry (`ingestion.py:239-241,345-347,363-371`; plan A31/F1). Where the bytes came from:
| Entry point | Source kept? |
|---|---|
| `sec_filing.py:185-200`, `document_finder.py:281-296` | `source_url` is stored, so the filing can be fetched again |
| `documents.py:71-88` (API upload) | no `source_url`; file written to `/tmp/<id>.<type>` and deleted |
| `chat.py:113-128` (chat upload) | no `source_url`; file written to `/app/uploads/<id>.<type>` and deleted |
- **Effect:** an upload ingested under v1 cannot be re-ingested under v2 from anything the system keeps. The stored chunks are 800-token windows with a 100-token overlap; the text could be approximately reassembled, but sections, tables and pages cannot be recovered from it. A re-ingestion path is therefore possible only for documents with a `source_url`, unless the system starts to keep raw bytes. Which of those two to do is a product and storage decision (open question).
- **Deployment fact (memory and `docker-compose.yml:20-31`):** the task reads the file from the local disk of whichever worker takes it. In production exactly one worker, inside the API container, may consume the queue; a second worker service that does not share the filesystem raises `FileNotFoundError`. `docker-compose.yml` defines a separate `celery-worker` service that shares the `uploads` volume and `./backend`, which works locally for `chat.py`'s `/app/uploads/<id>` files (that path is on the shared `uploads` volume). `documents.py:84` writes to `/tmp/<id>`, which is local to the API container and not on that volume, so a separate worker would not find those files at all; whether production routes uploads through this endpoint is unverified. Compose is not the production topology. Any re-ingestion task must either run on that single worker with a locally fetched file or take its bytes from shared storage. This was read from project memory and the compose file; the production topology itself is not verifiable here.

### F-P2-10. Re-ingestion is not idempotent
`ingest_document` takes only `document_id`, `file_path`, `file_type`, `conversation_id` (`ingestion.py:225-231`). It never queries or deletes existing chunks: step 7 is `db.add_all(chunks); db.flush()` (`:327-329`). No migration adds a unique `(document_id, chunk_index)`: the only unique constraints in the chain are on `users` (`alembic/versions/0001:56,88`, `1cfb79155de6:37`), and the chunk indexes are non-unique (`1cfb79155de6:27,54`; `0006`; `0012`). Running the task twice for one document leaves 2N chunks and `chunk_count=N`. A Celery retry after a partial failure is safe only because everything is one transaction (`:327-335`), which commits at the end.
- **Good property to keep:** embeddings are computed before any row is written (`:273-301`), and chunks plus `doc.chunk_count` plus `status=ready` commit together (`:327-335`). A replacement that embeds first and then does delete-and-insert in one transaction has no window in which the document has no chunks.
- **Hazard:** there is no row lock on the document, so two concurrent runs for one document can both insert.

### F-P2-11. F8 is still true, with new line numbers
Phase 0 F8 (`rag-p0-eval.md:334`) said the task swallows failures. At this commit:
- The task never raises. The broad `except Exception` (`ingestion.py:349-361`) rolls back, marks the document `failed`, publishes `failed` and returns normally. Celery therefore records every such failure as a success.
- Four paths end without an exception: `no extractable text` (`:260-267`, recorded as `failed`); the final-retry embedding failure (`:289-297`, recorded as `failed`); any other exception (`:349-361`, recorded as `failed`); and a missing `Document` row (`:245-246`: `doc` is `None`, `doc.status` raises `AttributeError`, `:349` catches it, the inner `db.get` returns `None` at `:353-354`, so nothing is recorded at all, only a log line).
- `except Exception: pass` (`:360-361`): if recording the failure itself fails (database down), the document stays in `processing` forever, with no log line for that second failure.
- `except (openai.APIError, openai.RateLimitError)` (`:287`): `RateLimitError` is a subclass of `APIError`, so the second name is redundant; every `APIError` is retried up to 3 times with a 30 s, 60 s, 120 s back-off (`:299`), including non-transient 4xx errors such as a bad key.
- **Compensation that exists:** `seed_corpus` re-reads status, `chunk_count` and `error_message` after the call and exits non-zero (`seed_corpus.py:553-566,574-612`). No other caller does.
- **Effect on Phase 2:** a new parser will add new failure modes (a parse error, an oversize table). They will be recorded as `failed` with a message but not raised. The spec must define how `failed` is surfaced for re-ingestion, and that a failed re-ingestion never touches the document's existing chunks.

### F-P2-12. Chunk scope comes from a task argument
Chunks get `conversation_id=conv_uuid` from the task's fourth argument (`ingestion.py:304,311`), not from `doc.conversation_id` (Phase 0 F10). The two are equal at every call site today, but a re-ingestion job that passes a wrong or empty value would write chunks into another scope. Re-ingestion should read the scope from the document row.

### F-P2-13. Embedding batches are counted in chunks, not tokens
`EMBEDDING_BATCH_SIZE=200` chunks per request (`config.py`, used at `ingestion.py:274-286`). With 800-token chunks that is about 160k tokens per request; the Phase 1 plan already sets 80 for the GitHub Models endpoint (limit about 64k tokens per request, `retrieval-v2-plan.md:875,898`, unverified). A v2 chunker that emits larger table chunks breaks both numbers silently. There is also a per-input token limit on the embedding model (8,191 tokens for `text-embedding-3-small` as I recall it; **verify against vendor documentation at implementation**); today's 800-token windows can never reach it, and v2's whole-table chunks could.
- The same applies downstream: Phase 1 sized reranking as 50 chunks of about 800 tokens (about 40k tokens per request, `retrieval-v2.md` Risks). Larger chunks raise reranker cost and latency (`RERANK_TIMEOUT_S` is 1.5 s).

### F-P2-14. PDF
`_parse_pdf` returns one `(page_index, text)` per page using `pypdf` (`ingestion.py:55-57`). Page numbers are 0-based indices (Phase 0 F2) while a reader sees 1-based page labels, and printed page numbers differ again. `pypdf` returns running text without table layout, so PDF tables are as flat as HTML tables. The "no extractable text" guard is `len(full_text.strip()) < 50` over the whole document (`:261`), so a scanned PDF with a few text pages passes. `pdfplumber` and `lxml` are not dependencies (`pyproject.toml:27-38` lists `beautifulsoup4`, `pypdf`, `tiktoken`, `python-docx`).
- The eval corpus has no PDF, so no PDF behaviour has ever been measured.

### F-P2-15. DOCX
Paragraphs are emitted first, then every table, then text boxes (`ingestion.py:64-91`), so a table appears after the last paragraph rather than where it was. Tables are `" | "`-joined (`:81-85`), a row-preserving form already, but out of position. "Pages" are groups of 30 segments (`:93-100`), not real pages.

### F-P2-16. The `fiscal_year` filter has nothing to run on
Phase 1 ignores `fiscal_year` and logs `document_retrieval_filter_ignored` (retrieval-v2 req 58, D7); the replay path also ignores it (req 84). The SQL filter can return only when a column exists (F-P2-07). Existing chunks (v1) will have `NULL`. Strict equality on a mixed or v1 corpus would return zero rows, which is Phase 0's F6 again. Cross-period questions (8 in golden v1) need chunks from two different fiscal periods in one answer; one `fiscal_year` filter from the planner could exclude one of them.

### F-P2-17. The golden quotes and their dependence on v1 text
The golden set matches by quote, not by chunk id (`metrics.py:1-55`): a chunk is relevant when any 60-character window of the normalised `answer_quote` occurs in the normalised chunk text (`WINDOW = 60`, `metrics.py:15,29-41`). `normalise` applies NFKC, lower-cases, **deletes every punctuation (`P*`) and symbol (`S*`) character** and collapses whitespace (`metrics.py:18-25`). So `|`, `$`, `%`, `(`, `)`, `-` and line breaks are invisible to matching. Quotes shorter than 60 normalised characters must appear whole.
- **Quote matching is chunk-independent** (the property the brief asks to confirm), but not **text-independent**. This confirms the *relevance* rule only. `validate.check_corpus` has a second rule, the labelling rule 27a (`golden/validate.py:301-333`): a question with 2 or more evidence items fails when one chunk is relevant to every item. That rule does depend on chunking, because a larger chunk can hold two items. **Checked locally on `v1.jsonl` (no call):** 13 answerable questions have 2 evidence items (q010, q019, q029, q040, q050, q053–q060); in every one the two items name **different documents**, and a chunk belongs to one document, so v2's whole-table chunks cannot put both items in one chunk unless identical text occurs in both filings. The at-risk set for the labelling rule is empty for golden v1; it can be non-empty for a grown set whose questions use two items from one document (G-GROW). The quote-matching conclusion below is separate: the quotes were lifted from v1's flattened text. Table quotes such as q002, q006, q014, q025, q035, q036, q037, q045, q046, q054, q057–q059 are cell texts in reading order separated by single spaces.
- **A v2 table serialisation keeps them valid only if all of these hold:**
  1. cells are emitted in row-major order, in the same order as the HTML;
  2. nothing is injected between cells or rows (no per-cell column labels, no repeated header text, no "Row:" or "Column:" words);
  3. no quote straddles a chunk boundary: v2 never splits a table (except an oversize table, see spec), and a split between text paragraphs must not fall inside a quote sentence.
  Delimiters such as `|`, `---` header rules and newlines are safe because normalisation removes them.
- **Quotes that cross rows and are at risk if tables are ever split:** q014 (156 characters), q035 (98), q036 (92), q037 (91), q046 (111).
- **Sentence quotes** (q001, q003, q053, q055, q058, q059, q060) are matched inside prose; a section chunker that splits long paragraphs must not cut inside a sentence. Windows are tried at stride 1, so a quote of at least 60 normalised characters survives a cut as long as one 60-character window lies wholly on one side; quotes under 60 do not.
- **Text decoding:** v1 reads HTML with `errors="replace"` (`ingestion.py:133`), which produced `�` in q059's quote (`"ExxonMobil�s"`). U+FFFD is a symbol and is deleted by `normalise`, so a v2 reader that decodes the same bytes correctly (`’`, a punctuation mark, also deleted) gives the identical normalised text. Safe, but the check must be run.
- **Cannot be verified without the cached filings.** The spec makes an offline quote check, using `validate.check_corpus` on v2 chunks produced without embeddings or a database, a pre-measurement step.
- **Header text:** a context header that sits before the body cannot create or destroy a window match, because no quote spans a header and body. A header that repeats company words may create a *false* window match only if a quote consists entirely of such words; none does.

### F-P2-18. How the eval corpus is built today
`seed_corpus` creates one eval user, **one conversation** and a `pending` document per filing (`seed_corpus.py:504-550`), then calls the production `ingest_document` in-process on a fresh copy of the cached file, with file type `"html"` hard-coded (`:553-566`). It then verifies status, `chunk_count` and the absence of stray chunks (`:574-612`) and writes a manifest (`:615-625`) that records `chunk_counts`. `seed --reset` deletes the user and recreates everything (`:627-640`). `validate`'s `FULL_COUNTS` and the smoke rules are hard-coded (`golden/validate.py:42-66`); smoke lines must be byte-identical to `v1.jsonl` lines (`:256-270`). `corpus.json` lists 10 filings, all EDGAR HTML. There is no PDF and no non-EDGAR source.
- **Consequences for Phase 2:** (a) seeding already exercises the production ingestion path, so v2 is seeded by the same call with a different chunker argument; (b) one corpus per chunker is needed (one user, one conversation, one manifest each) so a conversation never mixes versions; (c) adding PDFs needs a different download path and a `file_type` per entry; (d) the manifest and `verify_manifest` have no chunker field.

### F-P2-19. v1 must not change
`tests/test_ingestion_task.py:33-57` pins the v1 chunker: 3 windows for 2,000 tokens, at most 800 tokens, chunk 1 starting at token 700, and `[]` for empty text. Phase 1's rule that defaults reproduce the previous behaviour (retrieval-v2 req 5) applies here too: with `CHUNKER=v1`, `_build_chunks`, `_parse_html` and every other v1 function must return the same bytes as today, F5 included. Fixing F5 in v1 would change the baseline the project compares against.

### F-P2-20. What the known weak spots say about chunking
- **q001** ("How many full-time equivalent employees did Apple have…"): its answer chunk ranks 38 of 50 on the full corpus (`baseline.md:108`). The brief gives 22 of 50 on the smoke corpus; **that number is in no committed file** (`phase1-exit.md:87-92` says the same and asks for it to be confirmed from the M1 result). The quote is a prose sentence (`"2026, the Company had approximately 167,000 full-time equivalent employees."`), not a table, so table handling does not explain it. A plausible, **untested** cause is that an 800-token window holding that sentence is dominated by other Human Capital text, so its embedding is not close to a one-sentence question. Section- and paragraph-aware chunks may help; this audit does not know.
- **figure_table / cross_company** (Hit@5 0.583 and 0.000, `baseline.md:99,102`): table flattening (F-P2-02) and cuts (F-P2-04) are plausible causes for figure_table. For cross_company, most of the 8 questions need chunks from two companies in the top 5 from one query; that is a retrieval and agent problem (per-entity queries, Phase 3). The spec must not promise that chunking fixes it.
- **Pool Recall@50 is 0.875 and vector coverage 0.962** (`baseline.md:88-89`): the relevant chunk is usually in the pool but ranked low; this points more at ranking and chunk quality than at missing recall.

### F-P2-21. Migration and deployment facts
- Alembic head is `0012` (`alembic/versions/0012_chunk_filter_columns.py:24`), chain `0001 … 0011 → 0012`. The next file is `0013`. `0012` is the pattern to follow: add columns, per-document backfill in `autocommit_block`, `CREATE INDEX CONCURRENTLY IF NOT EXISTS`, drop in reverse order, and a round-trip test on a name-guarded scratch database (`tests/test_migrations.py:23-48`: pattern `^fincopilot_migtest_[0-9a-f]{8}$`, `DATABASE_URL` passed explicitly to the Alembic subprocess, drop in `finally`).
- Indexes on `document_chunks`: HNSW on `embedding` (`1cfb79155de6:55`, restored by `0006`), GIN on `content_tsv` (`0011`), btree `(user_id, document_id)`, `(conversation_id, user_id)` (`0006`), and `(conversation_id, ticker, form_type)` (`0012`). At the eval corpus size (3,116 chunks) the planner chose an exact scan (`uses_hnsw=false`, `baseline.md:270`). A v2 corpus with different chunk counts may change that; the config snapshot records it.
- `celery_app.py:9` registers `app.tasks.ingestion`; `worker_concurrency=2` (`:21`). Two concurrent tasks on one document are possible (F-P2-10).

---

## Not verifiable here
1. The HTML structure of the pinned filings: table cell markup, inline-XBRL `dei:` facts, hidden header blocks (`display:none` divs that `get_text` would emit as text), how the Item headings are written, and whether the table of contents is a table. No cached filing is present in this worktree.
2. That v2 serialisation keeps every golden quote matchable (F-P2-17); only an offline run on the cached filings can show it.
3. The 22-of-50 smoke rank for q001.
4. The embedding model's per-input token limit and per-request limits, and any vendor price (all labelled unverified in the spec).
5. The production worker topology beyond what the memory notes and `docker-compose.yml` say.
6. Whether any upload route is used with HTML (the API upload endpoint accepts a `file_type`; the allowed extensions are in `documents.py` and `chat.py`).
