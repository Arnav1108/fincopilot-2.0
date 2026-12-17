# Spec: Ingestion v2 (RAG v2 Phase 2, structure-aware ingestion)

- **Status:** draft for review, 2026-12-18. Nothing is implemented. Open questions are listed at the end; none is guessed. Branch `rag/p2-ingestion`, base `da80202`.
- **Inputs:** `docs/audits/rag-p2-ingestion.md` (F-P2-01 to F-P2-21), `docs/specs/retrieval-v2.md` and `retrieval-v2-plan.md` (conventions, D1–D12, amendments A1–A37), `docs/evals/phase1-exit.md` ("Input to Phase 2"), `docs/evals/baseline.md`, `docs/specs/rag-eval-harness.md` and `-plan.md`, `docs/specs/model-migration.md`.
- **Policy carried over:** D12 holds. No live OpenAI, EDGAR, Voyage or GitHub Models call, no seeding and no app run happen until the code of all phases is complete. Every behaviour change is behind a setting whose default reproduces today (retrieval-v2 req 5). One final measurement session measures v1 against v2 with every other flag fixed.
- **Prices, limits and model facts** in this spec are marked *unverified* where they come from memory or from earlier documents. The final session's budget gate re-reads them (plan "Budget gate").

## Goal
Give the document Q&A agent chunks that follow the structure of the filing: sections instead of arbitrary windows, tables kept whole and readable, pages kept for PDFs, and enough context in each chunk (company, form, fiscal period, section) that the right passage is found and the right filing is cited. Add the fiscal year and period as columns so the `fiscal_year` filter that Phase 1 dropped can return. All of it ships behind a `CHUNKER` setting, with a per-chunk `chunker_version`, so the final session can compare v1 and v2 on the same questions.

## Background
Today `ingest_document` (`backend/app/tasks/ingestion.py`) parses a file into `(page, text)` pairs, cuts 800-token windows with a 100-token overlap, embeds them and stores them (audit F-P2-04). For SEC HTML it duplicates nested text (F-P2-01), flattens tables into one run of text (F-P2-02), reports page 0 for every chunk and knows no sections (F-P2-03). A chunk has one text column that feeds embeddings, full-text search, the reranker and the synthesizer (F-P2-05). No fiscal data and no chunker version exist (F-P2-07, F-P2-08). The task cannot be re-run for a document without duplicating its chunks (F-P2-10), and the source file is deleted afterwards (F-P2-09).

Known retrieval weaknesses that motivate this phase (audit F-P2-20): Hit@5 0.558 overall, figure_table 0.583, cross_company 0.000 (`baseline.md:82,99,102`); q001's answer chunk ranks 38 of 50 on the full corpus (`baseline.md:108`; the brief's 22 of 50 on the smoke corpus is in no committed file and is **unconfirmed**, to be recorded from M1, `phase1-exit.md:87-92`). Pool Recall@50 is 0.875, so the answer is usually in the pool but ranked low.

**What this phase does not promise.** Chunking may lift figure_table and some figure_text questions. It is not expected to fix cross_company, where one query must surface chunks of two companies; that is a query-planning problem (Phase 3). The measurement reports each category and the decision rule does not depend on cross_company.

### Decisions (this spec)
- **D-P2-1. v1 stays byte-identical.** The v1 parser, chunker and writer are not edited, F5 included. v2 is new code selected by `CHUNKER`. A parity test pins v1 output on a fixture recorded before any change (requirement 3).
- **D-P2-2. The body text and the header are stored separately.** `content` stays the body only. The context header is a separate column. The text sent to the embedder is `header + "\n" + content`. Full-text search indexes `content` only. This keeps `content_tsv`'s generated expression and GIN index untouched (rebuilding them rewrites the table) and keeps golden quote matching on the body.
- **D-P2-3. The header goes where it helps and not where it hurts** (table in "Context header").
- **D-P2-4. One corpus, one chunker.** Retrieval has no chunker filter, so one conversation must never hold both versions of one document. Eval uses a separate user, conversation and manifest per chunker. Production re-ingestion swaps a whole document atomically.
- **D-P2-5. Tables are whole, within a hard size cap.** An oversize table is split at row boundaries with its header rows repeated (requirement 24). The cap is an open question (Q3).
- **D-P2-6. v2 covers HTML and PDF.** DOCX, CSV and TXT keep the v1 chunker, and their chunks honestly record `chunker_version=1`.
- **D-P2-7. The chunker is a pure function.** Parsing and chunking take bytes and return chunk drafts, with no database, no embedding call and no network, so golden quote validity can be checked offline before any live run.
- **D-P2-8. The embedding model does not change.** `text-embedding-3-small` stays. A different model (for example `voyage-finance-2`) is listed as an option below only.

## Scope

### In scope
- **S0** parity fixture for v1 (requirement 3).
- **Migration `0013`**: chunk and document columns for chunker version, chunk type, section, fiscal year and period, context header; one index; round-trip test on a name-guarded scratch database.
- **Settings and dispatcher**: `CHUNKER`, `RERANK_WITH_HEADER`, `FISCAL_FILTER`, `EMBEDDING_BATCH_MAX_TOKENS`; `ingest_document` takes an optional `chunker_version`.
- **v2 HTML parser**: ordered leaf blocks (no nesting duplicates), tables kept as table blocks, hidden content dropped, Part/Item section detection, fiscal facts extraction.
- **v2 chunker**: section-bound packing, whole tables, oversize-table splitting, context header, PDF pages.
- **Retrieval**: the `fiscal_year` filter behind `FISCAL_FILTER`, the header in the rerank text behind `RERANK_WITH_HEADER`, new metadata keys on results.
- **Re-ingestion**: a task and a CLI for atomic per-document replacement, per conversation, idempotent, with a dry run.
- **Eval harness**: seeding per chunker, snapshot keys, manifest and `check_results` changes, an offline quote-validity tool, and a replay filter update (same commits, D2).
- **Logging only** in F8's paths (requirement 55).
- **Optional separate step G-GROW**: more filings (including PDFs) and questions, growing the golden set toward about 150.
- **Documentation:** this spec, an audit, a plan later; README and `docs/ARCHITECTURE.md` ingestion sections.

### Out of scope
- **Any live call or seeding** before the final session (D12).
- **Changing the embedding model**, the reranker, fusion, FTS or any Phase 1 default.
- **PDF table extraction.** `pypdf` returns running text; no table-aware PDF parser is added in Phase 2 unless Q5 says otherwise.
- **Making `ingest_document` raise** (F8 behaviour change). Q6.
- **Agent, planner, tool-selector or synthesizer changes**, including showing the header in the synthesizer's prompt (Q4). Frontend changes.
- **Retention of raw uploads** (Q1).
- **Abstention, query planning, per-company queries** (Phase 3).
- **A unique constraint on `(document_id, chunk_index)`.** Not added: production data may already hold duplicates (F-P2-10) and a failed unique build would block the migration. The replacement path locks the document row and deletes before inserting (requirement 41). Revisit after a duplicate count is taken on production.

## User flow

### Happy path: a filing is ingested under v2
1. `ingest_document(document_id, file_path, "html", conversation_id)` runs with `CHUNKER=v2` (the argument `chunker_version` is `None`, so the setting decides).
2. The document row is set to `processing`. The file is read as bytes and decoded once.
3. **Parse:** hidden elements are dropped; the body is walked once in document order into blocks: `heading`, `paragraph`, `table`. A block is the outermost block element, so nothing nests and nothing repeats.
4. **Facts:** the cover-page inline-XBRL facts (document type, period end, fiscal year focus, fiscal period focus, trading symbol) are read when present.
5. **Sections:** Part and Item headings split the body. The table of contents is recognised and skipped. Each block gets a section key and title.
6. **Chunk:** within a section, paragraphs are packed to the target size without cutting a paragraph; a table becomes one chunk; headings attach to the text that follows. Each chunk gets its context header.
7. **Embed:** `header + "\n" + content` is embedded in token-bounded batches.
8. **Write (one transaction):** chunks with `chunker_version=2`, `chunk_type`, `section`, `fiscal_year`, `fiscal_period`, `context_header`, and the filter columns from Phase 1; the document's own fiscal fields and `chunker_version=2`; `status=ready`.

### Happy path: re-ingest an existing conversation (after the final session chooses v2)
1. An operator runs the CLI in dry-run mode for one conversation. It lists each ready document at another chunker version, whether a source exists (`source_url`), and the estimated embedding tokens.
2. With `--apply`, each document is processed on the single worker: fetch to a temp file, build v2 chunks, embed, then in one transaction lock the document row, re-check its version, delete its old chunks, insert the new ones, update the document, commit.
3. A document without a source, or whose fetch, parse or embed fails, is reported and left exactly as it was.
4. Running the command again does nothing for documents already at v2.

### Edge cases
- **Section detection finds fewer than 3 sections** (an unusual filing, or a non-filing HTML page): the whole document is one unsectioned run; chunks have `section=NULL`; WARNING `section_detection_failed`. Ingestion still succeeds.
- **No fiscal facts found:** `fiscal_year`, `fiscal_period` and `period_end` stay NULL and INFO `fiscal_facts_missing` is logged; the document is not failed.
- **Table larger than the cap:** split at row boundaries; the header rows repeat at the top of each part; each part has `chunk_type="table"` and `table_part` = `i/n` in metadata.
- **Table with one row or one column, or only empty cells:** treated as text, not a table (layout tables).
- **Empty or text-free file:** unchanged: `no extractable text`, `failed`, no chunks.
- **PDF page without text:** skipped; page numbers of the other pages are kept.
- **File type DOCX, CSV or TXT with `CHUNKER=v2`:** v1 chunker; chunks have `chunker_version=1`.
- **`ingest_document` run twice for one document under v2:** the second run replaces the first run's chunks (requirement 41); it never leaves duplicates. Under v1 it appends, as today (Q14).
- **A re-ingestion fails after embedding:** nothing is written; the old chunks remain; the document stays `ready` at its old version.
- **Two re-ingestion jobs for one document:** the second waits on the row lock, sees the target version, and skips.
- **Retrieval during a swap:** a reader sees the old chunks until the swap commits and the new chunks after it (read committed). It never sees both, and never none.
- **`fiscal_year` given with `FISCAL_FILTER=off`:** ignored and logged, as in Phase 1.
- **`fiscal_year` given with `FISCAL_FILTER=lenient`:** chunks with that fiscal year, plus chunks whose `fiscal_year` is NULL (v1 chunks and unextractable documents), so a mixed corpus never goes empty.
- **`fiscal_year` given with `FISCAL_FILTER=strict`:** equality only; NULL rows are excluded. On a v1 corpus this returns nothing, and the setting exists to measure exactly that.

## Detailed requirements

### A. Delivery order, flags and gates
1. Phase 2 lands in this order, each step as one or more commits on `rag/p2-ingestion`, none making a live call:
   - **S0** v1 parity fixture and tests (requirement 3).
   - **S1** migration `0013`, ORM columns, v1 writes the new columns' defaults (requirements 30–35).
   - **S2** settings and the dispatcher (requirements 4–9).
   - **S3** v2 HTML parser: blocks, tables, hidden content, fiscal facts (requirements 10–18).
   - **S4** section detection (requirements 19–22).
   - **S5** v2 chunker, header, PDF pages (requirements 23–29).
   - **S6** ingestion integration, token-aware batching, the v2 locked write, F8 logging (requirements 36–41, 55).
   - **S7** retrieval and harness changes (requirements 42–54).
   - **S8** re-ingestion task and CLI (requirements 56–62; it reuses requirement 41's write).
   - **S9** code exit gate and documents.
   - **G-GROW** (optional, separate): requirements 66–71.
2. Under D2, a step that changes what `retrieve`, the trace, the manifest or the recorded settings do also changes `backend/evals/` and its tests in the same commit. After every step from S1, `python -m pytest -q` shows no failure outside `tests/known_failures.txt` with the network guard on, and the offline smoke (`run_retrieval --smoke --offline`) exits 0.
3. **S0** records, before any code change, the v1 output for a synthetic HTML fixture (nested divs and paragraphs, two tables, 2,500 tokens of text) and for a mocked 3-page PDF: the ordered `content` and `page_numbers` of every chunk, into `tests/fixtures/ingestion_v1_parity.json`. `test_v1_output_unchanged` asserts equality after every later step. With the defaults, `ingest_document` produces the same `content`, `embedding` inputs and `page_numbers` as before.
4. **The defaults reproduce today.** `CHUNKER=v1`, `RERANK_WITH_HEADER=false`, `FISCAL_FILTER=off`, `EMBEDDING_BATCH_MAX_TOKENS=0`. With them: chunk text, count and embedding inputs are unchanged; the new columns hold `chunker_version=1`, `chunk_type='text'` and NULL for the rest; retrieval ranks as Phase 1 with the same flags.
5. Every behaviour change is selected by settings alone, with no code change or checkout (Phase 1 req 6).

### B. Settings (`app/config.py`)
6. New settings, with these defaults:
   - `CHUNKER: Literal["v1", "v2"] = "v1"`.
   - `RERANK_WITH_HEADER: bool = False` (query time; no effect on v1 chunks, whose header is NULL).
   - `FISCAL_FILTER: Literal["off", "lenient", "strict"] = "off"` (query time).
   - `EMBEDDING_BATCH_MAX_TOKENS: int = 0` (0 = batch by chunk count only, as today; v2 ingestion uses `60_000` when this is 0).
7. v2 constants live in `app/ingestion/v2/constants.py`, not in settings, and are recorded in the eval snapshot: `TEXT_TARGET_TOKENS = 600`, `CHUNK_MAX_TOKENS = 800`, `TABLE_MAX_TOKENS = 3000`, `EMBED_INPUT_HARD_LIMIT = 8000`, `HEADER_FORMAT_VERSION = 1`. These values are proposals fixed **before** any measurement and are not tuned on golden results (Q3).
8. `ingest_document` gains an optional fifth parameter `chunker_version: int | None = None`. `None` means the setting. The value is validated (1 or 2). Existing callers are unchanged. The eval seeder passes it explicitly so one run can build both corpora.
9. Dispatcher: `chunker == 2` and `file_type` in `{html, pdf}` selects v2; every other case selects v1 and writes `chunker_version=1` on the chunks.

### C. v2 parsing (`app/ingestion/v2/`)
10. `parse_html(raw: bytes) -> ParsedDocument` is a pure function: no database, no network, no settings read. `ParsedDocument` holds `blocks`, `facts` (fiscal data), and `warnings`. v1's `_parse_html` is not modified or called.
11. **Leaf-only traversal.** Blocks are produced in document order from the outermost block element: a `table` is one table block and is not descended into for text; a block-level element (`p`, `div`, `li`, `h1`–`h6`) with no block-level child is one text block; a block-level element with block children is not itself a block. The same character range is never emitted twice. A test asserts that no text block's normalised text occurs inside another block's.
12. **Hidden content** (`display:none` styles, `ix:header` and its contents, `script`, `style`) is dropped. Whether the pinned filings carry such blocks is **unverified** until the cached filings are used (audit "Not verifiable"); the rule is cheap and tested on a synthetic fixture.
13. **Decoding.** The file is decoded once, UTF-8 first, with a replacement fallback, as v1 does. A decode change that alters `normalise` output must not occur (audit F-P2-17); the offline quote check proves it.
14. **Table serialisation** (the contract that keeps golden quotes valid):
    - one line per `<tr>`, in document order; cells in column order, joined by `" | "`;
    - cell text is `cell.get_text(" ", strip=True)` (v1's own joiner, so a number that inline XBRL splits across tags is joined exactly as v1 joins it), then whitespace-collapsed;
    - empty cells are dropped; a cell that holds only `$`, `%`, `(`, `)` or `—`-style filler is merged into its neighbouring numeric cell;
    - **the invariant:** `normalise(serialised_table) == normalise(v1_flatten(table))`, where `v1_flatten` is v1's `get_text(" ")` of the same table. Nothing is added or reordered; no per-cell column label, no repeated header, no caption words appear between cells. A test asserts the invariant on every table of the synthetic fixtures and, in the offline check, on every table of the cached filings.
15. **Header rows.** Rows inside `<thead>`, rows whose cells are `<th>`, and the first row when every non-empty cell is non-numeric and the next row is numeric, are recorded as the table's header rows (used only when splitting an oversize table, requirement 24).
16. **Table caption.** The nearest preceding short text block (at most 200 characters, not itself a heading of a section) is recorded as `table_title` in the chunk's metadata and in its header; it is **not** written into the table's `content`.
17. **Layout tables** (a single row, a single non-empty column, or fewer than 4 non-empty cells in total) are emitted as text blocks, not table blocks.
18. **Fiscal facts** (`facts`): from the inline-XBRL `dei` facts on the cover page, when present: document type, period end date, fiscal year focus, fiscal period focus (`FY`, `Q1`–`Q4`), trading symbol. Facts are read only from `ix:nonNumeric` elements with those names; anything else is NULL. The names and the markup are **unverified** and are checked on a cached filing at S3 (Q2). The facts never overwrite a caller-supplied `ticker` or `doc_type`; they fill `fiscal_year`, `fiscal_period` and `period_end` only. A mismatch between the document's caller-supplied ticker and the extracted trading symbol is logged (WARNING `fiscal_facts_ticker_mismatch`) and the facts are still used.

### D. Sections
19. `detect_sections(blocks) -> list[Section]` assigns each block a `section` key and `section_title`. Keys are `part{N}_item{ID}` (for example `part1_item1a`, `part2_item1a`) where the part is a Roman numeral and the item is a number with an optional letter; blocks before the first heading have `section=NULL`. The part is part of the key because 10-Q Parts I and II both contain "Item 1" and "Item 2".
20. **Heading rule.** A block is a section heading only if its text, after whitespace and non-breaking-space normalisation, matches `^(PART\s+(I{1,3}|IV))\b` or `^ITEM\s+(\d{1,2}[A-C]?)\s*[.:\-–—]?` case-insensitively **and** is at most 200 characters **and** is not inside a table cell **and** is not in the table of contents. A sentence that merely contains "see Item 7" is not a heading because the match is anchored at the start of a short block.
21. **Table of contents.** A cluster of at least 5 Item or Part lines within 60 consecutive blocks (including lines inside a table) before the first substantive section is the table of contents and produces no sections. The body heading is the first heading of each Item after the cluster. If one Item key appears twice after the cluster, the later one with at least 100 following tokens before the next heading wins and the earlier is a cross-reference or page header (WARNING `section_heading_duplicate`).
22. **Fixtures.** Tests cover the table of contents (as a table and as paragraphs), 10-Q Part I/II item reuse, an inline "see Item 7" cross-reference, "Item 1A." with a non-breaking space, a missing Item (Items 1B, 1C absent), and a filing with no recognisable Items (requirement: whole document one unsectioned run).

### E. v2 chunker and header
23. `chunk_v2(parsed, doc_meta, *, count_tokens) -> list[ChunkDraft]` is a pure function. `ChunkDraft` holds `content`, `chunk_type`, `section`, `section_title`, `page_numbers`, `page`, `context_header`, `table_title`, `table_part`.
24. **Tables.** One table block is one chunk (`chunk_type="table"`) when its serialised token count is at most `TABLE_MAX_TOKENS`. Above that it is split at row boundaries into parts, each at most `TABLE_MAX_TOKENS`, each starting with the repeated header rows (when header rows exist); a single row larger than the cap is split at cell boundaries and logged. A table is never merged with text and never cut inside a row except by that last rule.
25. **Text.** Within one section, consecutive text blocks (headings attached to the following text) are packed up to `TEXT_TARGET_TOKENS`; a block that would exceed `CHUNK_MAX_TOKENS` on its own is split at sentence boundaries with no overlap; paragraphs are never cut otherwise. A chunk never crosses a section boundary and never contains a table. Chunks of fewer than 20 tokens are merged into the previous chunk of the same section when one exists.
26. **Size accounting** counts the header: `header + content` must be at most `CHUNK_MAX_TOKENS` for text chunks. No chunk's embedding input exceeds `EMBED_INPUT_HARD_LIMIT`; an input that would is split, never truncated (the model's real per-input limit is **unverified** here, recalled as about 8,191 tokens for `text-embedding-3-small`; verify at S6).
27. **Pages.** For PDF, every block carries its 0-based page index. A chunk's `page_numbers` is the sorted set of its blocks' pages, in v1's 0-based convention (compatibility, audit F-P2-14). New metadata key `page` is the first page, 1-based. Blocks are packed within a section as for HTML; a chunk may span pages. For HTML `page_numbers` is `[0]` as in v1 and `page` is null.
28. **Context header** (`format_header`, `HEADER_FORMAT_VERSION = 1`): `"{ticker} | {form_type} | {fiscal} | {section_title}"` and, for tables, `" | Table: {table_title}"` when a title exists. `{fiscal}` is `FY2026` or `Q1 FY2027` when known and omitted when not; absent parts and their separators are omitted. The header is at most 200 characters. Its SHA-256 over a fixed set of example inputs is recorded in the snapshot.
29. **Where the header goes** (decided; reasons in this table):

| Consumer | Header | Reason |
|---|---|---|
| Embedding input | **Yes** (`header + "\n" + content`) | The same boilerplate appears in many filings (risk factors, accounting policies); the header lets the embedding separate company, form, period and section, which a body-only vector cannot |
| Full-text search (`content_tsv`) | **No** | `content_tsv` is generated from `content` and stays so (D-P2-2). Phase 1's OR stoplist removes tickers, form names, years and company words from queries; header words would match nearly every chunk of a filing under `FTS_MODE=and` and add nothing under `or` (audit F-P2-05). Changing the generated expression would also rewrite the table and rebuild the GIN index |
| Reranker input | **Optional**, `RERANK_WITH_HEADER`, default off | The reranker sees `content` today (`retrieval.py:878`). A header tells it which company and period a passage is from, which may help cross-period questions; this is a query-time switch, so it is measured without a reseed |
| Synthesizer prompt | **Not in Phase 2** | The synthesizer labels a chunk by filename only (`synthesizer.py:78-90,230`), and two 10-Qs of one company look alike to it. Showing the header would help, but it is an agent change (Q4). The header is returned in result metadata so the change is small later |
| Result metadata (UI, tool output) | **Yes**, `metadata.context_header` | Display and debugging |

### F. Data model (summary; full DDL under "Data model changes")
30. Migration `0013_chunker_v2_columns` (`down_revision = "0012"`) adds, on `document_chunks`: `chunker_version smallint NOT NULL DEFAULT 1`, `chunk_type text NOT NULL DEFAULT 'text'`, `section text NULL`, `fiscal_year smallint NULL`, `fiscal_period text NULL`, `context_header text NULL`; on `documents`: `fiscal_year smallint NULL`, `fiscal_period text NULL`, `period_end date NULL`, `chunker_version smallint NOT NULL DEFAULT 1`.
31. It creates `ix_document_chunks_conv_fiscal` on `(conversation_id, fiscal_year)` with `CREATE INDEX CONCURRENTLY IF NOT EXISTS` in an autocommit block (the 0012 pattern).
32. No backfill is needed: the defaults make every existing row v1 and text, and existing documents have no fiscal data to copy (audit F-P2-07). Fiscal data for existing documents appears only through re-ingestion.
33. No `CHECK` constraints are added. A check on an existing table scans it under a strong lock, and this cannot be measured here; values are validated in application code (`Literal` types and the writer). A `NOT VALID` constraint can be added later.
34. **Downgrade refuses to lose version information.** If any `document_chunks.chunker_version = 2` or `documents.chunker_version = 2` exists, `downgrade()` raises an error that names the counts and says to re-ingest those documents to v1 first. Otherwise it drops the index, then the chunk columns, then the document columns, in reverse order.
35. The ORM (`models/document.py`) gains the same columns; `chunk_type` and `fiscal_period` are `Text` with `Literal`-typed schema fields, and `__table_args__` declares the new index so `create_all` test schemas match.

### G. Ingestion integration
36. v2 writes, on every chunk: `chunker_version=2`, `chunk_type`, `section`, `fiscal_year`, `fiscal_period` (copied from the document's extracted facts), `context_header`, plus Phase 1's `ticker` and `form_type`; and in `metadata` JSONB: `page_numbers`, `chunk_index`, `source_filename`, `file_type` (as in v1) and `section_title`, `page`, `table_title`, `table_part`, `chunker_version`. v1 writes `chunker_version=1`, `chunk_type='text'`, and no other new value.
37. The document row gets `fiscal_year`, `fiscal_period`, `period_end` (v2 only, when extracted) and `chunker_version` (the version that produced its chunks), in the same transaction as the chunks.
38. **Token-aware batching.** v2 builds embedding batches that never exceed `EMBEDDING_BATCH_MAX_TOKENS` (or 60,000 when 0) and never exceed `EMBEDDING_BATCH_SIZE` chunks, using `cl100k_base` as a proxy (the embedding model uses the same tokenizer family; unverified margin: the cap sits below the 64k request limit documented for the GitHub Models endpoint, which is itself unverified, `retrieval-v2-plan.md:875,898`). v1 batching is unchanged.
39. `chunk_count` is the number of stored chunks. `verify_manifest` keeps working unchanged for both corpora.
40. The chunker choice and the per-chunk version are logged at INFO (`chunking_complete` gains `chunker_version`, `section_count`, `table_chunk_count`, `max_chunk_tokens`).
41. **Idempotent write, v2 path and re-ingestion only.** When the chunker is v2, and in re-ingestion (requirement 58), the final write step is: lock the document (`SELECT … FOR UPDATE`), delete the document's existing chunks, insert the new ones, update the document, commit, in one transaction. This closes the duplicate-on-rerun defect (F-P2-10) for v2 without a unique constraint. **The v1 write path is not changed:** with `CHUNKER=v1`, running `ingest_document` twice still appends a second set of chunks, as today (D-P2-1, requirement 4). Whether v1 also gets replace-on-rerun as an unflagged correctness fix is open question Q14.

### H. Retrieval and display (`app/services/retrieval.py`, tool, schemas)
42. `retrieve` gains `fiscal_year: int | None = None` (keyword-only). With `FISCAL_FILTER=lenient`, both legs add `(document_chunks.fiscal_year = :fy OR document_chunks.fiscal_year IS NULL)`; with `strict`, `document_chunks.fiscal_year = :fy`; with `off`, the argument is ignored and INFO `document_retrieval_filter_ignored` (`filter="fiscal_year"`, `reason="flag_off"`) is logged. `top_k`, fusion and tie-break rules are unchanged.
43. The `DocumentRetrievalTool` passes `fiscal_year` to `retrieve` when the flag is not `off`. The reason code `deferred_phase2` becomes `flag_off`. The planner and tool-selector prompts do not start advertising the field (Q10).
44. With `RERANK_WITH_HEADER=true`, the text sent to the reranker for a chunk with a non-NULL header is `header + "\n" + content`; otherwise `content`. `rerank_docs_sent` and the trace are unchanged. A new boolean `rerank_header_sent` is added to `RetrievalTrace`.
45. `_build_chunk_result` adds to `metadata`: `section`, `section_title` (from the JSONB), `chunk_type`, `context_header`, `fiscal_year`, `fiscal_period`, `chunker_version`, `page`. Absent values are null. Existing keys are unchanged. `ChunkResult`'s fields do not change.
46. The replay path passes captured `fiscal_year` to `retrieve` when the flag is not `off` (Phase 1 req 84 amended), and records `filters_applied`.
47. **Mixed versions in scope.** Retrieval does not filter on `chunker_version` (a version filter would hide valid chunks during a rolling re-ingestion). Instead the harness refuses to run on a mixed conversation (requirement 51).

### I. Eval harness (`backend/evals/`)
48. `seed_corpus seed` gains `--chunker {v1,v2}` (default `v1`). For `v2` it uses a separate clerk user id (`eval:rag-golden-v1-chunker-v2`, a constant), a separate conversation, and writes `manifest.v2.json` (and `manifest.smoke.v2.json` for `--smoke`). It passes `chunker_version` to `ingest_document` explicitly. `--reset` deletes only the user of the chosen chunker. The v1 corpus and `manifest.json` are never touched by a v2 seed.
49. `seed_corpus.schema_problems` also requires the `0013` columns and index. Without them it exits 2 with "run `alembic upgrade head`".
50. The manifest gains `chunker_version`. `verify_manifest` additionally checks that every chunk of the manifest conversation has that version and returns one message per violation.
51. `config_snapshot` records: `CHUNKER`, `chunker_versions_in_scope` (counts per version in the manifest conversation), `RERANK_WITH_HEADER`, `FISCAL_FILTER`, `EMBEDDING_BATCH_MAX_TOKENS`, the v2 constants, `header_format_sha256`, and corpus stats (`chunks`, `tokens_mean`, `tokens_p95`, `tokens_max`, `table_chunk_share`). `run_retrieval.SCHEMA_VERSION` increases by 1 (currently 5, `run_retrieval.py:47`); `check_results` keeps one key set per version, requires the new keys in the new version, and **rejects** a file whose `chunker_versions_in_scope` has more than one key. `run_answers.SCHEMA_VERSION` (currently 2) changes only if its snapshot changes.
52. **Offline quote check** (`python -m evals.check_chunker --chunker v2 --cache evals/golden/cache --golden evals/golden/v1.jsonl`): runs the pure parser and chunker on the cached filings (no database, no embedding, no network), then applies **both** rules of `golden.validate.check_corpus` to the chunk texts: the relevance rule (every evidence item matches a chunk of its own document) and the labelling rule 27a (a question with 2 or more items fails when one chunk is relevant to every item). It reports, per question and evidence item: the number of v1 chunks and v2 chunks relevant to it, zero-match items, and labelling-rule hits, in separate lists; it also reports the table invariant (requirement 14) for every table. It exits 1 on any zero-match item or invariant failure, 2 when the cache is missing. Labelling-rule hits are reported as exit 1 for golden v1 and as warnings for any other golden file (Q15). On golden v1 the labelling rule cannot fire from table size alone: all 13 two-item questions use two different documents (audit F-P2-17). It makes no call of any kind and is the first measurement of the final session (CH-0), runnable earlier on a developer machine once the gitignored cache is copied in (the A15 pattern for manifests).
53. `golden/validate.py` is unchanged for v1 (golden v1 stays byte-identical, smoke lines too). `validate` accepts a `--manifest` path so it can validate the v2 corpus against the same golden file.
54. Harness tests run offline with `fake_embed` and use no network (guard on).

### J. Logging and failure handling (F8)
55. **Logging only** in `ingest_document`, with no change to what it returns or raises (Q6): ERROR `document_row_missing` where `doc` is `None` (`ingestion.py:245-246` today swallows it silently); ERROR `failure_not_recorded` with the exception text in place of `except Exception: pass` (`:360-361`). `except (openai.APIError, openai.RateLimitError)` stays unchanged.

### K. Re-ingestion (`app/tasks/reingest.py`, `python -m app.maintenance.reingest`)
56. `reingest_document(document_id, target_chunker: int) -> ReingestResult` is the unit of work. `ReingestResult.status` is one of `replaced`, `skipped_current`, `skipped_no_source`, `skipped_unsupported_source`, `failed`, with a reason.
57. **Source.** Only documents with a non-empty `source_url` that points to `sec.gov` are fetched (using `edgar_user_agent()`; the same User-Agent contract as `sec_edgar.py`). Documents without a `source_url` (uploads, F-P2-09) are `skipped_no_source`; documents whose `source_url` is not on `sec.gov` (for example `document_finder` web-route documents) are `skipped_unsupported_source`. The fetch writes a temp file on the **single worker's own disk** and deletes it in `finally`. No second worker consumes the re-ingestion queue (project constraint, audit F-P2-09).
58. **Atomic swap.** Order: fetch → parse → chunk → embed, all with no database write; then one transaction: `SELECT … FOR UPDATE` on the document, re-check `documents.chunker_version != target` (else `skipped_current`), delete the document's chunks, insert the new ones with `conversation_id`, `user_id` and filter columns read **from the document row** (audit F-P2-12), update the document's fiscal fields and `chunker_version` and `chunk_count`, commit. Any exception before commit rolls back; the old chunks, `chunk_count`, `status` and `chunker_version` are untouched (`failed`).
59. **Idempotent and resumable.** A document already at the target is `skipped_current`. A killed run leaves every document either fully old or fully new. Re-running processes only the rest.
60. **Scope.** The CLI requires `--conversation <uuid>` (no global mode in Phase 2) and `--to {v1,v2}`. It is a dry run unless `--apply` is given. The dry run prints per document: filename, current version, source present, and estimated embedding tokens (the document's current `chunk_count × 800` as an upper bound, labelled an estimate); it prints no document text. `--limit N` bounds one run. Exit code is 0 only when no document is `failed`.
61. **Rollback to v1** is the same command with `--to v1`, which refetches and rebuilds with the v1 chunker. No chunk is ever edited in place.
62. **No data loss guarantee, tested:** chunk rows for a document are removed only in the transaction that inserts their replacements.

### L. Dependencies and compatibility
63. No new production dependency. `beautifulsoup4` with the `html.parser` backend (already used) parses the HTML; `lxml` is not added. `pypdf` stays for PDF.
64. `backend/Dockerfile` and the root `Dockerfile` are unchanged.
65. `app/agent/` and `frontend/` are unchanged (scope check against `git merge-base HEAD origin/main`, as in Phase 1).

## Data model changes

### Migration `0013_chunker_v2_columns` (after `0012`)

```sql
-- 0013 upgrade(), in order
ALTER TABLE document_chunks ADD COLUMN chunker_version smallint NOT NULL DEFAULT 1;
ALTER TABLE document_chunks ADD COLUMN chunk_type text NOT NULL DEFAULT 'text';
ALTER TABLE document_chunks ADD COLUMN section text;
ALTER TABLE document_chunks ADD COLUMN fiscal_year smallint;
ALTER TABLE document_chunks ADD COLUMN fiscal_period text;
ALTER TABLE document_chunks ADD COLUMN context_header text;
ALTER TABLE documents ADD COLUMN fiscal_year smallint;
ALTER TABLE documents ADD COLUMN fiscal_period text;
ALTER TABLE documents ADD COLUMN period_end date;
ALTER TABLE documents ADD COLUMN chunker_version smallint NOT NULL DEFAULT 1;
-- autocommit block:
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_document_chunks_conv_fiscal
    ON document_chunks (conversation_id, fiscal_year);

-- 0013 downgrade(), in order
-- guard: raise if any chunker_version = 2 exists on either table (requirement 34)
DROP INDEX IF EXISTS ix_document_chunks_conv_fiscal;
ALTER TABLE documents DROP COLUMN IF EXISTS chunker_version, DROP COLUMN IF EXISTS period_end,
    DROP COLUMN IF EXISTS fiscal_period, DROP COLUMN IF EXISTS fiscal_year;
ALTER TABLE document_chunks DROP COLUMN IF EXISTS context_header, DROP COLUMN IF EXISTS fiscal_period,
    DROP COLUMN IF EXISTS fiscal_year, DROP COLUMN IF EXISTS section,
    DROP COLUMN IF EXISTS chunk_type, DROP COLUMN IF EXISTS chunker_version;
```

| Column | Type | Null | Default | Written by |
|---|---|---|---|---|
| `document_chunks.chunker_version` | smallint | no | 1 | ingestion (1 or 2) |
| `document_chunks.chunk_type` | text (`text`, `table`) | no | `'text'` | v2 chunker |
| `document_chunks.section` | text (`part2_item1a`) | yes | none | v2 section detection |
| `document_chunks.fiscal_year` | smallint | yes | none | copy of the document's extracted fiscal year |
| `document_chunks.fiscal_period` | text (`FY`, `Q1`–`Q4`) | yes | none | copy of the document's |
| `document_chunks.context_header` | text | yes | none | v2 chunker |
| `documents.fiscal_year`, `fiscal_period`, `period_end` | smallint, text, date | yes | none | v2 fiscal facts |
| `documents.chunker_version` | smallint | no | 1 | ingestion and re-ingestion |

**Why these columns and not JSONB keys.** `fiscal_year` is filtered in SQL, `chunker_version` is counted per conversation and read by the harness, `chunk_type` and `section` are likely filters and breakdown keys, and `context_header` is read for the reranker without parsing JSON. Display-only values (`section_title`, `page`, `table_title`, `table_part`) stay in the existing `metadata` JSONB so a title change needs no migration.

**Why one index only.** `ix_document_chunks_conv_ticker_form` (0012) and the conversation indexes cover the other filters. The fiscal filter always carries `conversation_id`, so `(conversation_id, fiscal_year)` serves it. Counting chunks per version for one conversation uses the existing conversation index and a short scan; no index on `chunker_version`.

**Locking and rewrites.** Adding a column with a constant default is stored in the catalogue without rewriting the table on PostgreSQL 11 and later (production host and version: unverified; the test image is `pgvector/pgvector:pg15`). The round-trip test asserts it instead of assuming it: `pg_class.relfilenode` of `document_chunks` is the same before and after `upgrade 0013`. The nullable columns are likewise metadata-only. The `CONCURRENTLY` index build takes no long lock. `HNSW` and GIN indexes are not rebuilt because no indexed column changes.

**Chain:** `0001 → … → 0011 → 0012 → 0013`, one head.

**ORM:** the same columns on `Document` and `DocumentChunk`; the new index in `DocumentChunk.__table_args__`.

## Settings and defaults

| Setting | Values | Default | Effect | When read |
|---|---|---|---|---|
| `CHUNKER` | `v1`, `v2` | `v1` | which chunker `ingest_document` and re-ingestion use | ingestion |
| `RERANK_WITH_HEADER` | bool | `false` | rerank text = header + content | query |
| `FISCAL_FILTER` | `off`, `lenient`, `strict` | `off` | how a `fiscal_year` argument filters | query |
| `EMBEDDING_BATCH_MAX_TOKENS` | int | `0` | token cap per embedding request (0: count only; v2 uses 60,000) | ingestion |

The final session's v1-versus-v2 comparison fixes every Phase 1 flag (`FUSION`, `FTS_MODE`, `RERANK_*`) and varies only the corpus (which chunker built it). Query-time flags (`RERANK_WITH_HEADER`, `FISCAL_FILTER`) are separate, optional rungs on the v2 corpus.

## API contracts
No HTTP route changes. `POST /api/v1/documents/retrieve-debug` returns the same `ChunkResult` fields; `metadata` gains the keys of requirement 45 (an additive change). No new endpoint is exposed for re-ingestion; it is an operator CLI. Upload endpoints are unchanged; their `Document` rows get `chunker_version` and fiscal fields by ingestion. `DocumentRead` (the documents API schema) is unchanged in Phase 2.

## Component and file structure

### Created
- `backend/app/ingestion/__init__.py`, `backend/app/ingestion/v2/__init__.py`
- `backend/app/ingestion/v2/constants.py`: sizes, header format version.
- `backend/app/ingestion/v2/html_blocks.py`: leaf-only block walk, hidden content, table serialisation and header rows.
- `backend/app/ingestion/v2/facts.py`: inline-XBRL fiscal facts.
- `backend/app/ingestion/v2/sections.py`: Part/Item detection, table-of-contents handling.
- `backend/app/ingestion/v2/chunker.py`: `chunk_v2`, header formatting, oversize table split, PDF page tagging.
- `backend/app/ingestion/v2/pdf_blocks.py`: PDF text to blocks with page tags.
- `backend/app/tasks/reingest.py` and `backend/app/maintenance/reingest.py` (CLI).
- `backend/alembic/versions/0013_chunker_v2_columns.py`
- `backend/evals/check_chunker.py`: the offline quote and table-invariant check.
- `backend/tests/fixtures/ingestion_v1_parity.json`, `backend/tests/fixtures/sec_like_10k.html`, `sec_like_10q.html` (synthetic).

### Modified
- `backend/app/tasks/ingestion.py`: dispatcher, optional parameter, token-aware batching for v2, locked delete-and-insert write, logging additions. v1 functions untouched.
- `backend/app/models/document.py`, `backend/app/config.py`, `backend/app/services/retrieval.py` (fiscal filter, header in rerank, metadata keys, trace field), `backend/app/tools/document_retrieval.py` and its schema (fiscal pass-through).
- `backend/evals/seed_corpus.py` (`--chunker`, second user and manifest, schema check), `evals/common.py` (`verify_manifest`, snapshot), `evals/run_retrieval.py` (schema bump, replay filter), `evals/check_results.py`, `evals/golden/validate.py` (`--manifest`).
- `README.md`, `docs/ARCHITECTURE.md`, `docs/evals/phase1-exit.md` (a pointer only), `backend/.env.example`.

### Tests
- Created: `tests/test_ingestion_v2_html.py`, `test_ingestion_v2_sections.py`, `test_ingestion_v2_chunker.py`, `test_ingestion_v2_facts.py`, `test_reingest.py`, `tests/evals/test_check_chunker.py`; `tests/test_migrations.py` gains the 0013 cases.
- Modified: `tests/test_ingestion_task.py` (columns, dispatcher, locked write; the v1 chunker tests at `:33-57` are unchanged), `tests/test_retrieval_service.py` (fiscal filter, header in rerank), `tests/evals/test_seed_corpus.py`, `test_common.py`, `test_check_results.py`, `test_run_retrieval.py`.

## External dependencies

| Dependency | Use | If unavailable | Notes |
|---|---|---|---|
| OpenAI-compatible embeddings endpoint (existing) | Embedding of chunk text (ingestion) | Task retries as today (v1 behaviour kept) | No call in Phase 2 tests or code gates (D12). Per-request and per-input limits unverified |
| EDGAR (`sec.gov`) | Re-fetch for re-ingestion, and eval seeding (existing) | The document is `failed` in the re-ingestion result; old chunks kept | User-Agent contract and rate limits of `sec_edgar.py` and `seed_corpus.py` apply; none is called in Phase 2 |
| PostgreSQL 15 + pgvector | Storage; `FOR UPDATE` row lock | Errors propagate; transaction rolls back | Constant-default `ADD COLUMN` is metadata-only (asserted by test) |
| `beautifulsoup4`, `pypdf`, `tiktoken` (existing) | Parse, tokenise | — | No new package |

## Testing plan (mocked only; no network, no live calls, no seeding)

All tests run under the Phase 1 network guard with dummy keys. Embedding is `fake_embed` or a patched client; EDGAR fetches are patched.

### Unit tests
| Test file | Cases |
|---|---|
| `test_ingestion_v1_parity` (`test_ingestion_task.py`) | v1 `_parse_html`, `_build_chunks`, PDF mock: content and `page_numbers` equal `ingestion_v1_parity.json`; v1 still duplicates nested text (the fixture proves F5 is preserved) |
| `test_ingestion_v2_html.py` | No text emitted twice (nested div/p/table fixture); hidden `display:none` and `ix:header` dropped; a table is one block; layout tables become text; **table invariant** `normalise(v2 table) == normalise(v1 flatten)` for every table of both fixtures; `$`, `%`, `)` fragments merged; empty cells dropped; row-major order; decode of `’` and `\xa0` leaves `normalise` output unchanged against v1; header rows from `<thead>`, `<th>` and the numeric-row heuristic |
| `test_ingestion_v2_sections.py` | Each case of requirement 22; part-qualified keys (`part1_item2`, `part2_item2`); TOC as table and as paragraphs; cross-reference not a heading; duplicate heading warning; fewer than 3 sections falls back to unsectioned; chunks before the first heading have `section=NULL` |
| `test_ingestion_v2_chunker.py` | Table is one chunk under the cap; oversize table splits only at row boundaries, header rows repeat, `table_part` set, each part under the cap; one oversize row splits at cells and logs; text never crosses sections; paragraphs never cut except oversize ones at sentence boundaries; tiny chunks merge; header counted in size; `header` format cases (known and unknown fiscal data, table title, 200-char cap) and its SHA; PDF: `page_numbers` 0-based and `page` 1-based, a chunk spanning two pages lists both, an empty page is skipped but numbering holds; no embed input above the hard limit |
| `test_ingestion_v2_facts.py` | Facts from a synthetic cover page; absent facts give NULLs and no failure; a caller ticker is never overwritten; mismatch logs a WARNING |
| `test_reingest.py` | Result codes; dry run writes nothing and prints no text; no `source_url` → `skipped_no_source`; target equals current → `skipped_current` |
| `test_check_chunker.py` | Zero-match item exits 1; invariant failure exits 1; missing cache exits 2; per-item v1/v2 counts printed; a synthetic quote that spans two table rows stays matchable under v2 |
| harness tests | Seed with `--chunker v2` uses its own user and manifest and never touches the v1 manifest; `verify_manifest` flags a chunk of the wrong version; `check_results` rejects mixed `chunker_versions_in_scope` and accepts a Phase 1 (schema 5) file; snapshot keys present; `schema_problems` requires the 0013 columns |

### Integration tests (real PostgreSQL with pgvector; schema from `create_all`; embeddings faked)
| Test | Verifies |
|---|---|
| `test_ingest_v1_default_writes_defaults` | With defaults, chunks have `chunker_version=1`, `chunk_type='text'`, NULL for the rest; text and count equal the parity fixture |
| `test_ingest_v2_writes_columns` | v2 writes version, type, section, fiscal copies, header, JSONB keys; document row gets fiscal fields and version 2 |
| `test_embedding_input_is_header_plus_content` | The patched embedder receives `header + "\n" + content`; `content_tsv` of a stored row equals `to_tsvector('english', content)` (no header words) |
| `test_ingest_twice_replaces_v2` | Running v2 twice leaves exactly one set of chunks, `chunk_count` correct, chunk ids replaced |
| `test_ingest_twice_v1_unchanged` | Running v1 twice still appends (today's behaviour is pinned until Q14 is answered) |
| `test_reingest_swap_atomic` | After a forced failure at the embed step, and after a forced failure inside the transaction (patched insert), the old chunks, count, status and version are unchanged |
| `test_reingest_idempotent` | A second run is `skipped_current`; row counts and chunk ids unchanged |
| `test_reingest_concurrent_skips` | Two sessions: the second waits on the lock, then reports `skipped_current` |
| `test_reingest_scope_from_document` | New chunks carry the document's `conversation_id` and `user_id`, not an argument |
| `test_fiscal_filter_modes` | `off` ignores and logs; `lenient` returns matching and NULL-year chunks; `strict` returns matching only; both legs filtered |
| `test_rerank_with_header` | `RERANK_WITH_HEADER` true sends header + content to the fake reranker transport, false sends content; `rerank_header_sent` in the trace |
| `test_result_metadata_keys` | New metadata keys present; old keys unchanged |
| `test_batches_respect_token_cap` | No embedding request above the cap; an oversize input is split, never truncated |
| `test_e2e_mocked` (extended) | A synthetic two-filing corpus seeded under each chunker through `seed_corpus` with fake embeddings; `run_retrieval --smoke --offline` exits 0 for both manifests; the v2 file records `chunker_versions_in_scope={2: n}` |

### Alembic round trip (`tests/test_migrations.py`, name-guarded scratch database)
Same guards as 0012's test (`tests/test_migrations.py:23-48`): the database name must match `^fincopilot_migtest_[0-9a-f]{8}$` before any Alembic or `DROP` call; `DATABASE_URL` is passed to the subprocess explicitly (`alembic/env.py` otherwise falls back to the dev database); the scratch database is dropped in `finally`; without `CREATEDB` the test is skipped with that reason and the gate is a recorded manual round trip.
1. `upgrade 0012`; insert 2 documents and 4 chunks.
2. Record `relfilenode` of `document_chunks` and `documents`. `upgrade head`. Assert both columns sets exist with the expected types, nullability and defaults; the existing rows read `chunker_version=1`, `chunk_type='text'`, NULL elsewhere; the index exists; `relfilenode` unchanged (no rewrite).
3. `downgrade 0012`: columns and index gone; row counts equal. `upgrade head` again.
4. **Refusal case:** set one chunk to `chunker_version=2`; `downgrade 0012` fails with the message of requirement 34; the columns are still there (the failed downgrade changed nothing); reset the row; `downgrade` succeeds.
5. `alembic heads` prints one head, `0013`.

### Manual verification (no live calls)
1. **S1:** run `alembic upgrade head` on a scratch copy of the Phase 1 eval database copy only (never on the Phase 0 or dev databases; the Phase 1 rule 2a and plan's `EndsWith` check are kept).
2. **S3–S5:** run `python -m evals.check_chunker` on the cached filings after copying the gitignored cache into the worktree. This is read-only, offline, and is the earliest real evidence for requirements 12, 14, 18 and 21.
3. **S8:** CLI dry run on a scratch conversation made by tests.

## Deferred measurements (final session; none run in Phase 2)

Rules are Phase 1's: one SHA with a clean tree, one process per run, flags by environment variables only, no `--offline`, `check_results` on every file, written budget approved before any live call, a per-item "go". All prices below are **unverified** and re-read at the budget gate.

**Comparison design.** v1 and v2 differ only in the corpus (which chunker built it). Both corpora are seeded in the same session from the same cached filings, into separate users and manifests. The golden file is golden v1 (60 questions; 52 answerable) and does not change between arms. The query-embedding cache does not depend on the chunker and is reused by both arms (its key is query, model and host).

| ID | What | Configuration | Output | Rule | Cost (unverified) |
|---|---|---|---|---|---|
| CH-0 | Offline quote and table-invariant check | `check_chunker`, no calls | `docs/evals/chunker-v2-quotes.md` | Must exit 0 before any seed; any zero-match item is investigated before CH-1 | $0 |
| CH-1 | Seed the v2 corpus | `seed_corpus seed --chunker v2`, token-aware batches | manifest v2, chunk table | `golden.validate --manifest manifest.v2.json` exits 0 | v2 corpus about 1.5–2.5M tokens (v1's was about 2.2–2.5M, `retrieval-v2-plan.md:912`; v2 drops the duplicates but adds headers; the true number is read at CH-1). At $0.02 per 1M tokens (`model-migration-smoke.md:14`, re-read 2026-12-12) about $0.03–0.05; free on GitHub Models but request-limited (about 150 per day, unverified) |
| CH-2 | v1 arm | `FUSION`, `FTS_MODE`, `RERANK_*` as M11 chose, `RERANK_FLOOR` **unset**; v1 manifest; 3 fresh runs, run **after CH-1** and back to back with CH-3 | `docs/evals/chunker-compare.md` | the comparison baseline | Rerank tokens about 19M for three runs if a hosted reranker is chosen (the same order as M6's estimate, `retrieval-v2-plan.md:919`; unverified) |
| CH-3 | v2 arm | identical flags, floor unset; v2 manifest; 3 fresh runs | same file | compared with CH-2 | rerank tokens: 156 calls × 50 chunks × average v2 chunk tokens per run (unknown until CH-1; at 500 tokens about 3.9M per run, about 12M for three); within Voyage's free allowance only if its limit holds (A27, unverified) |
| CH-4 | Same two arms at the M1 flags (`linear`/`and`/`passthrough`) | 3 fresh runs each | same file | informational: isolates the chunker without fusion, FTS or reranking | $0 (cache) |
| CH-5 | Per-arm floor (optional) | `calibrate_floor` run separately on each corpus, then CH-2/CH-3 repeated with each arm's own floor | same file | informational; a floor calibrated on one corpus is never applied to the other | one extra `--include-unanswerable` run per arm |
| CH-6 | Corpus statistics and EXPLAIN | snapshots of the CH-2 and CH-3 runs, both taken with both corpora in the table | chunk count, tokens mean/p95/max, table share, `uses_hnsw`, `ann_truncated_count` per arm | **`uses_hnsw` must be equal in the two arms; a mismatch invalidates the pair** (exact scan in one arm and ANN in the other is a different retrieval condition) and the pair is re-run after a note of why | $0 |
| CH-7 | Header ablation (optional) | v2 manifest, CH-3 flags, `RERANK_WITH_HEADER` true vs false, 3 runs each | same file | informational | rerank tokens as CH-3 |
| CH-8 | Fiscal filter (optional, replay only) | `FISCAL_FILTER=lenient` and `strict` on both corpora with a replay file | same file | informational: strict on v1 must return nothing (F6 shape) | $0 plus replay embeddings from the cache |
| ANS-3 | Answers run on each arm (optional) | `run_answers --judge external`, `gpt-6-luna`, CH-2/CH-3 flags, one run per corpus | answers file | informational | about $0.15–0.30 per run (Phase 1's estimate for ANS-1 and ANS-2 together was $0.30–0.60, `phase1-exit.md:85`); the external judge is free |

**Why fresh runs.** Reusing M1 and M6 would break "every other flag fixed": M6 carries the M5 floor, which was calibrated on rerank scores of v1 chunks; M11 can fall back to the defaults when M6 or M7 fails; and M-runs happen before the v2 corpus shares the table, so planner statistics and `uses_hnsw` can differ. Both arms therefore run after CH-1, back to back, with identical flags and no floor.

**Decision rule (R3-style, fixed before any run; its tolerance is open, Q16).** Metric: `ndcg@10` on the answerable questions at the CH-2/CH-3 flags. v2 is adopted as the production chunker only if the **lowest** of the three CH-3 runs exceeds the **highest** of the three CH-2 runs. Guard: no category's mean `hit@5` in CH-3 may be lower than CH-2's by more than the larger of the two arms' run ranges for that category; a failed guard blocks adoption and is reported per category. Latency guard: retrieval-plus-rerank p95 (embedding excluded, the M7 formula) stays below 600 ms. cross_company is reported and is not part of the rule (see Background). If the rule or a guard fails, `CHUNKER` stays `v1`, and the v2 results are published as they are. Because relevance is by quote, the arms are comparable although chunk ids differ; `evidence_coverage` and `hit` are the primary comparisons, and the number of relevant chunks per quote is reported as a diagnostic only (v2 has fewer copies).

**Sequencing.** CH-0 and CH-1 can run on the same day as EMB-2 only if the request budget allows. Phase 1's plan already estimates about 200 embedding requests against a daily limit of about 150 (A26, unverified); CH-1 adds to that, so it moves to a second day or to the paid fallback with the approver's "go". The budget gate adds the CH items to the written total.

## Observability

| Event | Level | Fields |
|---|---|---|
| `chunking_complete` | INFO | `chunk_count`, `chunker_version`, `section_count`, `table_chunk_count`, `max_chunk_tokens` |
| `section_detection_failed` | WARNING | `document_id`, `sections_found` |
| `section_heading_duplicate` | WARNING | `document_id`, `section` |
| `fiscal_facts_missing` | INFO | `document_id` |
| `fiscal_facts_ticker_mismatch` | WARNING | `document_id` |
| `table_split` | INFO | `document_id`, `parts`, `rows` |
| `document_row_missing` | ERROR | `document_id` |
| `failure_not_recorded` | ERROR | `document_id`, `error` |
| `reingest_result` | INFO | `document_id`, `status`, `reason`, `old_version`, `new_version`, `chunk_count` |

No event carries document text, header text or query text. **Healthy:** `section_count` between 8 and 25 for a 10-K and 4 and 12 for a 10-Q (a proposed sanity range, unverified), `table_chunk_count` above zero for filings, `max_chunk_tokens` at most `TABLE_MAX_TOKENS`, `fiscal_facts_missing` rare. **Unhealthy:** `section_detection_failed` on most filings (the heading rule is wrong for them), repeated `table_split` (cap too low), `failure_not_recorded` (database trouble during failure handling).

## Risks and open questions

### Risks
- **Golden validity is unproven until the offline check runs on real filings.** The relevance rule is protected by three serialisation rules; the labelling rule (27a) is not at risk for golden v1 (no two-item question uses one document) but is for a grown set. Three rules protect quote matching (requirement 14 and audit F-P2-17), but the cell markup of the pinned filings is unverified. CH-0 can be run earlier on a developer machine; the spec makes it the first gate.
- **Larger chunks raise embedding and rerank cost and latency.** A whole table up to `TABLE_MAX_TOKENS` (3,000 proposed) is about 4 times a v1 chunk. Fifty such chunks per rerank call may exceed the 1.5 s deadline or a vendor's per-request limit; Phase 1 handles the limit by sending fewer documents and tracing it (retrieval-v2 req 16). The latency guard in the decision rule catches it. A rerank-side per-chunk token cap is not specified here (Q3).
- **Section detection depends on filing markup.** Filers differ. The fallback (unsectioned run, WARNING) keeps ingestion working; the risk is silent partial detection (a few Items found). The health range and the log counts are the check.
- **Header effect is unmeasured and could hurt.** A header that names the company in every chunk may make dense scores for company-matching chunks uniformly high and so reduce discrimination within a company. CH-3 against CH-2 includes the header's effect; CH-7 separates it only for the reranker. A header on/off embedding comparison needs a third seed (not planned; Q4).
- **Fiscal facts may be absent or wrong.** If the `dei` facts are not in the pinned filings, `fiscal_year` is NULL everywhere and the filter has nothing to do; CH-8 would then be empty. The eval cross-check against `corpus.json` `period_of_report` catches a wrong period end; fiscal year and period have no independent source in the repo (Q2).
- **Mixed-version windows in production.** During a rolling re-ingestion a conversation holds both versions across different documents. This is accepted for production and prevented for eval by the harness check (requirement 51).
- **Re-ingestion cost and source gaps.** Uploads cannot be re-ingested (Q1). Re-fetching from EDGAR for many documents is rate-limited and slow, and the temp file lives on the single worker's disk.
- **The single-worker constraint.** Re-ingestion tasks must run on the one worker that shares the API container's filesystem; routing them to another consumer would repeat the `FileNotFoundError` failure recorded in project notes.
- **Delete-then-insert holds a row lock and a long transaction** while many chunks are inserted. The embedding work is done before the transaction opens, so the lock window covers only the delete and insert.
- **Late discovery (D12).** As in Phase 1, no live evidence exists until the final session. Mitigations: defaults reproduce today, every change is a flag or a per-document version, and CH-0 is free.
- **A third corpus doubles seed work.** v1 and v2 corpora both need live embeddings in one session (A26).

### Options listed, not chosen
- **Embedding model change** (`voyage-finance-2`, or another): would require re-embedding both corpora and a new parity check (`evals.embed_parity`); it confounds the chunker comparison unless done as its own later experiment. Not in Phase 2.
- **Table-aware PDF extraction** (for example `pdfplumber`): adds a production dependency and image size; deferred (Q5).
- **Parent-child chunks** (small chunks for retrieval, their section for the answer): a bigger design change; not in Phase 2.
- **Header in full-text search:** rejected with reasons (requirement 29); would need a generated-column change and a GIN rebuild.
- **Unique `(document_id, chunk_index)` constraint:** deferred until production duplicates are counted.

### Optional step G-GROW: a larger golden set (separate, not part of the code gate)
Purpose: a more reliable comparison, especially for cross_company (8 questions today; one question moves its Hit@5 by 0.125).
- **Shape.** A new file `evals/golden/v2.jsonl`; `v1.jsonl` and `smoke.jsonl` stay byte-identical (the smoke byte-identity rule applies to v1 only). Target about 150 questions, with the extra weight on cross_company and cross_period, and a handful of questions over PDF filings. `validate.py` must take expected category counts from the file's own metadata, not the hard-coded `FULL_COUNTS`.
- **Corpus.** `corpus.json` entries gain `file_type`; PDF filings come from a source decided by Q7 (EDGAR serves a few filings as PDF exhibits; other issuers publish investor PDFs). Each file is pinned by SHA-256 as the HTML filings are. `seed_corpus` stops hard-coding `"html"` (`seed_corpus.py:566`) and reads the type per entry.
- **Authoring rule.** Quotes are lifted from a neutral rendering of the source text (the same decoded text for HTML, the `pypdf` text for PDFs), never from v1 or v2 chunks, and each quote is checked against both chunkers by `check_chunker` before it is accepted, so the set does not favour either.
- **Consequences.** A grown set is a new baseline: Phase 0 and Phase 1 numbers (60 questions) are not directly comparable and are re-run on the grown set for both arms in the same session (the retrieval runs are $0 after the cache fills; new queries add embeddings). The chunker decision rule is evaluated on golden v1 first and on the grown set second; the spec does not choose which is authoritative (Q7).
- **Cost.** Authoring effort is the cost (about 90 new questions, each with a quote, key figures and a reference answer); filings are free. An LLM-assisted draft would need human review of every quote; no price is estimated here.
- **Requirements 66–71 (when taken; numbered after requirement 65):** 66 `v2.jsonl` and its validator parameterisation; 67 `file_type` per corpus entry and a PDF fetch/cache path; 68 per-category counts as data; 69 the authoring rule check in `check_chunker`; 70 manifest and smoke files for the grown set; 71 documentation of what changed from golden v1.

### Open questions (not guessed; each needs a decision)
- **Q1. Raw uploads.** Uploaded files are deleted after ingestion and have no `source_url` (audit F-P2-09), so they cannot be re-ingested to v2. Options: (a) leave uploads at v1 permanently; (b) keep raw bytes from now on (needs storage, retention and privacy decisions, and a data-processor note); (c) ask users to re-upload. Which?
- **Q2. Fiscal data source.** (a) Is extracting the inline-XBRL `dei` facts acceptable as the only source, with NULL when absent? (b) For the eval corpus, will you hand-confirm `fiscal_year` and `fiscal_period` per filing in `corpus.json` (the golden set implies MSFT 10-Q ended 2026-09-30 is fiscal 2027 and NVDA 10-Q ended 2026-07-26 is fiscal 2027) as an independent cross-check? (c) What should uploads without facts show: NULL (proposed)?
- **Q3. Sizes.** The proposed `TEXT_TARGET_TOKENS=600`, `CHUNK_MAX_TOKENS=800`, `TABLE_MAX_TOKENS=3000`, and 60,000 tokens per embedding batch are untuned proposals. Are they accepted as fixed before measurement? Should a per-chunk cap apply to the reranker input (a Phase 1 setting) if CH-3 shows latency trouble?
- **Q4. Header.** (a) Confirm the placement in requirement 29: embedded yes, FTS no, rerank optional, display in metadata only. (b) Is showing the header to the synthesizer part of Phase 2 (a small agent change that gives the model the period) or left to Phase 3? (c) Is a third seed (v2 without the header in embeddings) wanted to isolate the header's effect?
- **Q5. PDF tables.** Accept text-only PDF tables in Phase 2 (proposed), or add a table-aware PDF dependency?
- **Q6. F8.** F8 is still true (audit F-P2-11). Phase 2 only adds logging (requirement 55). Should `ingest_document` instead raise on failure, which changes Celery retry behaviour and several tests?
- **Q7. Golden growth.** Is G-GROW wanted, and how large? Which PDF filings, from which source, under what licence? Who writes and reviews the questions? Which golden file is authoritative for the adoption decision when both exist?
- **Q8. Production re-ingestion.** After the final session, is re-ingesting existing production conversations wanted, which conversations, and on which worker (the single worker constraint)? Or does v2 apply to new documents only?
- **Q9. q001's smoke rank.** The brief's 22 of 50 appears in no committed file; confirm the source, or record it from M1.
- **Q10. Fiscal filter semantics.** When the flag is turned on, `lenient` (proposed, never empties a mixed corpus) or `strict`? Should the planner and tool-selector prompts start advertising `fiscal_year` (a Phase 3 prompt change)?
- **Q11. Page numbers.** Keep v1's 0-based `page_numbers` and add a 1-based `page` (proposed), or change the convention for v2?
- **Q12. Document-level version for non-ready documents.** `documents.chunker_version` is NOT NULL with default 1, so a pending or failed document reads as version 1. Acceptable?
- **Q14. v1 replace-on-rerun.** Requirement 41 applies to v2 and re-ingestion only. Should `ingest_document` under v1 also replace instead of append when run twice for one document, as an unflagged correctness fix (the way Phase 1 listed F6 and the `chunk_id` tie-breaks outside the flags)? It would change v1 behaviour for repeated runs, never for first runs.
- **Q15. Labelling rule on non-v1 sets.** If v2 chunking puts two evidence items of one question into one chunk (possible only for questions with two items from one document, none in golden v1), is that a golden-set problem to re-label, or acceptable for a non-v1 manifest (`validate` would exempt the labelling rule there)?
- **Q16. Comparison tolerance.** With the query cache, runs are close to deterministic (`baseline.md` reports a run-to-run |Δ| of 0.000), so "lowest of 3 above highest of 3" and the range-based category guard reduce to single comparisons with zero tolerance. Fix a tolerance, or use a per-question win/loss table, before any run?
- **Q13. Embedding limits.** The per-input and per-request limits of the embedding endpoints are recalled, not verified. Who confirms them at S6, and against which endpoint (OpenAI or GitHub Models)?

## Decisions 2026-12-18
Answers to the open questions. Where a decision changes an earlier requirement, the decision wins and `ingestion-v2-plan.md` "Spec amendments" lists the change.
- **Q1.** Existing uploads stay at v1. Raw bytes of new uploads are retained from now on (`RETAIN_UPLOADS`, default on, with a size cap), stored as bytea in Postgres for now; object storage is a later hosting decision. Users are never asked to re-upload.
- **Q2.** Fiscal facts come from inline XBRL only; NULL when absent. Arnav hand-confirms fiscal year and period for the 10 `corpus.json` filings as a deferred task before the final session.
- **Q3.** The sizes are configurable starting values, not tuned before measurement. `RERANK_DOC_MAX_TOKENS` (default 1500) is added; truncation is logged.
- **Q4.** Header placement as specified. `SYNTH_CHUNK_LABEL=filename|header` (default `filename`) is added; it is the only agent-side change and sits behind the flag. No third seed by default.
- **Q5.** PDF tables are text only.
- **Q6.** On any exception the document is set to `failed` with an error message and the failure is logged. Only retryable errors (429, 5xx, timeouts, connection errors) are re-raised for Celery retry; 400, 401 and 404 fail the document at once. Each path has a test.
- **Q7.** G-GROW is a separate later step, not in this plan. `v1.jsonl` stays authoritative for adoption.
- **Q8.** v2 applies to new documents first. Production re-ingestion happens only after the final session shows v2 winning, as a one-off CLI job outside the worker.
- **Q9.** Closed. The reference is q001 at rank 38 of 50 on the full corpus (`baseline.md`).
- **Q10.** `lenient`. The planner advertising `fiscal_year` is Phase 3.
- **Q11.** Keep 0-based `page_numbers`, add 1-based `page`.
- **Q12.** The default `chunker_version` is 1.
- **Q13.** Endpoint limits are confirmed at the final session's budget step. Defaults are conservative and configurable.
- **Q14.** Replace-on-rerun applies to v1 as well, as an unflagged bug fix. v1 chunk content stays byte-identical (parity fixture).
- **Q15.** Two evidence items in one chunk are acceptable for non-v1 manifests.
- **Q16.** Adopt v2 if mean nDCG@10 improves by 0.02 or more, per-question wins are at least losses, and no category falls by more than 0.05. The category clause applies only to categories with at least 12 questions (figure_text, figure_table, narrative); the others are reported per question as information only, and p95 latency is printed only. Three runs per arm only where a hosted reranker adds variance; otherwise one.
