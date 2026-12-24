# Audit: the agent path before RAG v2 Phase 3

- **Status:** report only. No code, test, prompt or setting was changed. No live call was made (no OpenAI, EDGAR, Voyage, GitHub Models), no database was used, nothing was run (no pytest, alembic or app).
- **Scope:** `backend/app/agent/` (router, planner, tool selector, executor, synthesizer, state, graph), `backend/app/tools/document_retrieval.py` and its schema, the `model` field on the client path (`frontend/lib/api.ts`, `backend/app/api/v1/chat.py`), and the eval harness pieces that score the agent (`backend/evals/run_answers.py`, `evaluators.py`, `judge_external.py`, `rubrics/v1.json`, `common.py`).
- **Code state:** worktree `fincopilot-p2`, branch `rag/p3-query`, HEAD `41d4331` (merge of Phase 2 into `main`; contains Phase 0, the `gpt-6-luna` migration, Phase 1 retrieval v2 and Phase 2 ingestion v2). Line numbers are for that tree and were read per file.
- **Method:** reading only. A claim that needs a model call, a database or a filing is marked **unverified** and listed in "Not verifiable here".
- **IDs:** `F-P3-n` are this audit's findings. `F1`–`F13` are Phase 0 (`rag-p0-eval.md`), `F-P1-n` Phase 1, `F-P2-n` Phase 2. `AP-*` refers to rows of the older `docs/audits/agent-pipeline-audit.md` (written before the migration and Phases 1–2; some of its line numbers are stale). Where an `AP-*` row is still true, this audit points to it instead of repeating it.
- **Severity:** *blocker* (Phase 3 cannot be built correctly without dealing with it), *design input* (shapes the spec), *defect* (wrong behaviour today), *note*.

## Summary

| ID | Sev | One line |
|---|---|---|
| F-P3-01 | blocker | No node owns the form of the retrieval query: the raw question or whatever the model wrote reaches retrieval unchanged |
| F-P3-02 | design input | The simple path (tool selector) has no query-form guidance at all; the complex path has one sentence |
| F-P3-03 | design input | The planner and the selector never advertise `ticker`, `doc_type`, `fiscal_year` or `top_k`; `fiscal_year` does nothing today even if sent |
| F-P3-04 | blocker | Multi-step retrieval concatenates in plan order and the synthesizer cuts at 10: a later step (the second company) can be dropped |
| F-P3-05 | blocker | A cross-company question on the simple path gets exactly one retrieval; the selector cannot reroute or split |
| F-P3-06 | design input | Retrieval chunks reach the synthesizer twice: as JSON cut at 4,000 characters and as numbered chunks |
| F-P3-07 | design input | The synthesizer chunk cap (10) is hard-coded in the agent and again in the evals; nothing links them |
| F-P3-08 | defect | The `sources` event lists every chunk while the model sees and numbers only the first 10 |
| F-P3-09 | design input | No grounding check exists: citations are trust-the-prompt, figures are not compared with chunks |
| F-P3-10 | design input | Tokens are streamed as they arrive, so any post-hoc check cannot retract text |
| F-P3-11 | design input | The RAG prompt gives the model no rule for partial evidence, no fiscal-period discipline and no wording for "not in the retrieved excerpts"; false abstention is 13.5% |
| F-P3-12 | design input | A mixed plan (retrieval plus a data tool) loses the tool data to the RAG prompt (still `AP` High row 1) |
| F-P3-13 | defect | The router's keyword override is substring matching (`sec` in "second", `get` in "target") and is copied verbatim into the evals |
| F-P3-14 | note | The router's simple/complex split cannot be confirmed from committed files for `gpt-6-luna`; the record names the wrong node |
| F-P3-15 | design input | The document finder's follow-up retrieval uses the raw question and runs even when the plan retrieved |
| F-P3-16 | design input | Retrieval steps run one after another; one timeout cost 4 of 60 examples in Phase 0 |
| F-P3-17 | design input | The answers record keeps no Phase 2 or Phase 3 flags, and `--replay` reads queries from `plan` only |
| F-P3-18 | design input | `run_answers` has no query-embedding cache and rewritten queries would defeat a text-keyed one |
| F-P3-19 | defect | `DEFAULT_MODEL = "gpt-4o"` is sent by the frontend; the backend ignores it; it is imported in three files, not one |
| F-P3-20 | note | The `rerank` and `reranked_chunks` names in the executor describe a step that does not happen there |

## Evidence the rest of the audit uses

From `docs/evals/baseline.md` (Phase 0, 60 questions, `gpt-4o`/`gpt-4o-mini`, provisional answers run) and `docs/evals/model-migration-smoke.md` (5-question smoke on `gpt-6-luna`):

| Fact | Value | Source |
|---|---|---|
| Retrieval Hit@5 overall / cross_company | 0.558 / 0.000 | `baseline.md:82,102` |
| Pool Recall@50 overall / cross_company | 0.875 / 0.625 | `baseline.md:88,102` |
| q001 first gold rank at @50 (raw question, full corpus) | 38 | `baseline.md:108` |
| Answers figure_match / figure_recall / faithfulness_mean | 0.700 / 0.762 / 0.882 | `baseline.md:141-143` |
| false_abstention_rate overall / cross_company | 0.135 / 0.250 | `baseline.md:145,179` |
| retrieval_miss_rate (answers) / cross_company | 0.346 / 0.750 | `baseline.md:148,179` |
| Router on the smoke set (`gpt-4o-mini`) | every question `complex`, `router_override_hits` 0 | `baseline.md:292` |
| Smoke on `gpt-6-luna`: only drop is q001 (figure_match 0.667, false abstention 0.250) | retrieval miss, then a faithful decline | `model-migration-smoke.md:47-60` |

The answers baseline is provisional and cannot be re-run on `gpt-4o` after 2027-01-14. `phase1-exit.md:47-52` makes the final session's `gpt-6-luna` run the new baseline. No Phase 3 claim below rests on a number that is not in one of these files.

## Findings

### F-P3-01 · blocker · Nobody owns the form of the retrieval query

**Where.** `executor.py:50-51` (the only edit to a retrieval query is `query[:500]`, `_MAX_RETRIEVAL_QUERY_LEN` at `executor.py:19`); `planner.py:20` (one sentence of guidance); `tool_selector.py:33,55` (none, see F-P3-02); `executor.py:164` (finder follow-up, F-P3-15).

**What happens.** The string that retrieval embeds and full-text searches is whatever the planner or selector model wrote, cut to 500 characters. The dense leg embeds a question as a question and the FTS leg ANDs or ORs its words (`FTS_MODE`, Phase 1). Phase 0 measured the cost of the raw question on q001: its answer chunk ranks 38 of 50 (`baseline.md:108`), so it is in the pool but far from the top 5, and `phase1-exit.md:89-94` lists it as the case to watch.

**The keyword-query claim is unverified.** The brief says `gpt-4o-mini`'s planner reached q001 with the keyword query "full-time equivalent employees". That string, with those words as a query, is in no committed file: `grep` over `docs/` finds only the full question text (`baseline.md:108`, `model-migration-smoke.md:58`, `phase1-exit.md:89`, `rag-p2-ingestion.md:157`). Like the "22 of 50" in Q9 of `ingestion-v2.md`, it is treated as a hypothesis, not a measured fact. Phase 3's deferred measurement records the executed query for every question (spec requirement on `retrieval_trace`), so the claim can be confirmed or dropped.

**Direction.** One place, between the plan and the tool call, decides the query form, so it applies to both paths (spec R1–R6).

### F-P3-02 · design input · The simple path has no query guidance

**Where.** `tool_selector.py:33` describes `document_retrieval` as `{"query": str, "doc_ids": [...]}` and says only when to use it. The two retrieval examples are `{"query": "risks"}` (`:55`) and `{"query": "iPhone margins", "doc_ids": [...]}` (`:56`). Nothing says "keywords, not the question". The planner has "a focused search phrase (50-200 chars), not full instructions or file names" (`planner.py:20`).

**Why it matters for q001.** The brief says `gpt-6-luna` now classifies q001 as `simple`. If so, the query came from the tool selector, which has no query guidance, and `model-migration-smoke.md:59` ("The planner sent the question unchanged") names the wrong node. That sentence is also inconsistent with `baseline.md:292` only if the router changed with the model; neither file records q001's classification on `gpt-6-luna`. **Unverified:** the smoke result file (`answers-smoke-20261212T184703Z-0f13299.json`) is gitignored and not in this worktree. The classification for every golden question is in the answers record (`classification`, `run_answers.py:369`) and will be read from the first Phase 3 run.

### F-P3-03 · design input · Filters and `top_k` are not advertised; `fiscal_year` is inert

**Where.** `DocumentRetrievalInput` accepts `top_k` (default 5), `ticker`, `doc_type`, `fiscal_year`, `doc_ids` (`schemas/tools/document_retrieval.py:44-48`). The planner prompt lists only `query` and `doc_ids` (`planner.py:20`); the selector prompt the same (`tool_selector.py:33`). The agent therefore never sets `ticker`, `doc_type`, `fiscal_year` or `top_k`. The eval harness already records them (`FILTER_KEYS`, `run_answers.py:50`, and `filters_used`), and Phase 0 recorded `filters_used_count` 0 (`baseline.md` counters).

**`fiscal_year` is two steps from doing anything.** The tool drops it when `FISCAL_FILTER` is `off`, which is the default (`document_retrieval.py:27-32`, `config.py:100`). With `lenient` it keeps chunks of that year and chunks with no year (`retrieval.py:421-425`), and every v1 chunk has NULL `fiscal_year`. So on the v1 corpus even `lenient` removes nothing. Advertising `fiscal_year` can only pay off on a v2 corpus (`CHUNKER=v2`) with `FISCAL_FILTER=lenient`, which `ingestion-v2.md` Q10 defers to Phase 3 for the prompt change. A Phase 3 measurement that turns the prompt on against the v1 corpus will see no effect from `fiscal_year` and must say so.

**`ticker` and `doc_type` do work.** Chunks carry an upper-case `ticker` (`tasks/ingestion.py:550`) and `retrieve` upper-cases the filter (`retrieval.py:23,734`), so case is not a risk. Phase 1 made both filters SQL-side on both legs.

**`top_k` policy.** Default 5; the tool clamps to `TOOL_MAX_TOP_K = 10` (`document_retrieval.py:14,22-24`), equal to `RERANK_MAX` (`config.py:71`). Under `FUSION=linear` the candidate pool is `top_k × 3` (`retrieval.py` constants near `LINEAR_POOL_MULTIPLIER`), so `top_k` changes ranks, not only the cut (`baseline.md` notes, "@50 ranks are not @5 ranks"). Any `top_k` policy is a retrieval-affecting change and is measured, not assumed.

### F-P3-04 · blocker · Multi-step retrieval concatenates, then the synthesizer cuts at 10

**Where.** `executor.py:133-139` (retrieval steps run in plan order, `all_chunks.extend`), `executor.py:184-185` (content dedup, then `reranked_chunks = all_chunks`), `synthesizer.py:233` (`reranked_chunks[:10]`).

**What happens.** No re-sorting, no fusion, no per-step share. Each step returns up to its `top_k` (default 5), so two steps fill the cap of 10 exactly and a third step's chunks are never shown to the model. Chunk scores from different steps are not comparable (each is a cosine from a different query), so sorting by score would be wrong too. Dedup keys on `chunk["content"]` (`executor.py:252`), not `chunk_id`: identical text in two filings is one chunk, and the second filing's copy is lost.

**Cross-company effect.** For "which had more X, Apple or Microsoft" the right plan is one step per company; if the planner writes three steps (for example a data tool plus two retrievals the order is irrelevant, but two retrievals plus a third query) the last is cut. Phase 0 cross_company: Hit@5 0.000, retrieval_miss_rate 0.750 (`baseline.md:102,179`). Some of that is retrieval (Phase 1 targets it), but a single query for two companies cannot give each company its share of the top-k by construction.

### F-P3-05 · blocker · A cross-company question on the simple path gets one retrieval

**Where.** `tool_selector.py:33` ("If a comparison requires two targeted retrievals, do not select this tool — the query must be routed as complex"), `tool_selector.py:41` ("Select exactly ONE tool"), `graph.py:25-34` (routing is one-way: router → selector or planner).

**What happens.** The selector's output has no "reroute to complex" value. When the router wrongly says `simple` for a two-company question, the selector either picks `document_retrieval` once (one query for two companies) or returns `null`, after which the synthesizer answers with no chunks (and may take the no-documents guard, `synthesizer.py:182`, if the question has a document keyword). The prompt tells the model to avoid the tool; it gives it nowhere to go. The router prompt's own examples put multi-company comparisons in `complex` (`router.py:54,57`) but an LLM can still miss.

**Direction.** The split should not depend on the router at all: do it where the tool is called (spec R7–R9).

### F-P3-06 · design input · Retrieval chunks reach the synthesizer twice

**Where.** `synthesizer.py:219-225` prints every successful envelope, including `document_retrieval`, as `"{tool} result: {json}"` cut at 4,000 characters (`:222-224`), and `synthesizer.py:231-236` prints the same chunks again, numbered. `successful` (`:178`) is every `ok` envelope, and the executor stores `result.model_dump(mode="json")` for retrieval (`executor.py:83`), which includes full chunk text, metadata and scores.

**Effects.** (a) Up to 4,000 characters of the prompt are a second, unnumbered, mid-chunk-truncated copy that the RAG prompt never mentions ("Each chunk is labeled [N]", `synthesizer.py:20`). (b) The model can quote a figure from the cut copy and cite a number that does not map to a numbered chunk. (c) For non-retrieval tools the same cut applies: `financial_data` and `company_comparator` JSON longer than 4,000 characters is truncated mid-structure; `AP` row "No numeric grounding" (`agent-pipeline-audit.md:27`) flagged that a figure beyond the cut can be invented. (d) Prompt tokens cost money at `gpt-6-luna` rates (`model-migration-smoke.md` prices) and the duplicate is paid on every RAG turn.

### F-P3-07 · design input · The chunk cap lives in four places

**Where.** `synthesizer.py:233` (`[:10]`), `evaluators.py:191` (`SYNTH_CHUNK_LIMIT = 10`, used at `:216` by `build_judge_context` and `:399` by `retrieval_outcome`), `run_answers.py:294` (`synth_chunks`). `evaluators.py:190` states the link only in a comment ("The synthesizer numbers only the first 10 reranked chunks").

**Why it blocks a flag.** If the agent's cap becomes a setting, the judge context, the retrieval outcome and `synth_chunks` (the list `judge_external export` uses to rebuild the judged chunks, `judge_external.py:9-12,123-135`) must follow it, or the judge grades against different chunks than the synthesizer saw. `evaluators.py:212` already imports `_doc_label` from the synthesizer at call time, which is the pattern to extend.

### F-P3-08 · defect · `sources` lists chunks the model never saw

**Where.** `executor.py:188-189` emits `{"type": "sources", "chunks": reranked_chunks}`: all of them. The synthesizer numbers `[:10]`. With a plan of three retrieval steps the UI source list has 15 entries and the model's `[11]` to `[15]` do not exist. With the default single-target path (≤5 chunks) the two agree, so the defect shows only with F-P3-04's shape. `citations_out_of_range` (`run_answers.py:385`, `evaluators.py:200`) counts the model's out-of-range markers; it was 0 in Phase 0 (`baseline.md` counters), so the model has not cited beyond the cap, but nothing guarantees the UI's `[N]` mapping.

### F-P3-09 · design input · No grounding check exists

**Where.** `synthesizer.py:16-22` (RAG rules), the whole of `synthesizer_node` after the stream (`:256-266`). `AP` High rows 2–3 and Medium row on citations (`agent-pipeline-audit.md:27-39`) already record that nothing verifies a cited chunk supports a claim and that figures are not compared with chunks. This is still true.

**What exists to build on.** The evaluators already contain a scale-aware number extractor and matcher (`evaluators.py:43-158`: `extract_numbers`, `number_matches`, the A25/A20 rules for parenthetical units and implicit scales) used on the *key figure* side. The brief names "A24/A25"; `evaluators.py` cites A25 and A20 in comments and no A24, so the spec refers to the rules by their code, not by that label. These helpers live under `backend/evals` and `app/` must not import `evals` (`evaluators.py:4-5` states the import discipline in the other direction), so a Phase 3 grounding check needs them moved to `app/services/` with `evals` importing them (spec R20).

**Figure scale in filings.** A table cell reads "82,378" under a "(in millions)" header that is often not in the same chunk; the answer says "$82,378 million". The existing matcher solves the mirror image (an answer without a scale word against a key figure with one: `IMPLICIT_SCALES`, `evaluators.py:31-35`). The chunk-side check must try the same scale ladder on the chunk's bare numbers. `rubrics/v1.json` faithfulness already accepts "follows by simple arithmetic from figures in the chunks", so a figure check that rejects derived numbers would be stricter than the judge and would push false abstention up.

### F-P3-10 · design input · Tokens are streamed as they are produced

**Where.** `synthesizer.py:246-256`: `stream=True`, then `emit_event({"type": "token", ...})` per delta; `final_output` is the join. `chat.py` persists `final_state["final_output"]` (`chat.py:296,324`) while the client has already shown the streamed tokens. A check after the stream can log a violation but cannot unsay the text. Enforcing a check means buffering the text until it passes (no incremental display for those answers) or adding a correction event (a frontend change, outside this phase's scope). This is a product decision; the spec lists it as an open question and defines `observe` (no stream change) and `enforce` (buffered) separately.

**Eval harness is unaffected.** `emit_event` is a no-op when no queue is set (`stream_context.py:13-16`), and `run_answers` invokes the graph without one, so the answers measurement sees the final text only.

### F-P3-11 · design input · The RAG prompt and false abstention

**Where.** `synthesizer.py:14-23`. Rule 1 "Base your answer ONLY on the document chunks provided", rule 5 "If the documents do not contain enough information to answer the query, say so explicitly". There is no instruction for: partial evidence (one of two companies found), arithmetic from found figures, matching the period asked against the chunk's period, wording a miss as "not in the retrieved excerpts" (true) rather than "the documents do not state" (often false), or the order to prefer a figure over a decline.

**Evidence.** False abstention 0.135 overall and 0.250 on cross_company (`baseline.md:145,179`); on `gpt-6-luna` q001 is a false abstention after a retrieval miss (`model-migration-smoke.md:59`). The decline there was faithful, so it did not reduce faithfulness (`faithfulness_mean` 1.000) while it did lose the figure. Two causes are tangled in the data: the chunk was not retrieved (F-P3-01, 04, 05) or it was retrieved and not used. The answers record separates them: `retrieval_outcome` is `retrieval_miss` for the first and `retrieval_hit` with `abstained` true for the second (`run_answers.py:376-380`, `evaluators.py:381-403`). The share of false abstentions that are `retrieval_hit` is not in the committed baseline; it is read from the final session's answers file. **Unverified:** how many of the 13.5% are prompt-fixable.

**Header labels.** With `SYNTH_CHUNK_LABEL=header` a chunk with a context header is labelled by the header alone (`synthesizer.py:88-89`); the header holds company, form, period and section on v2 chunks. The RAG prompt does not tell the model what the label contains, so it cannot be told to check the period against it. `phase2-exit.md:124` leaves CH-9 (`header` vs `filename`) optional and unrun.

### F-P3-12 · design input · Mixed plans lose tool data

Still true as `AP` High row 1 (`agent-pipeline-audit.md:25`): `synthesizer.py:188-193` picks `_SYSTEM_PROMPT_RAG` when any chunk exists, and that prompt says "Base your answer ONLY on the document chunks". A plan with `document_retrieval` and `financial_data` therefore has its tool data under a prompt that tells the model to ignore it. Not a Phase 3 target (the golden set stubs the data tools, `baseline.md` config), listed so a Phase 3 prompt change does not make it worse: the v2 RAG prompt keeps a clause for "Tool Results" when present.

### F-P3-13 · defect · The router override is a substring match, copied into the evals

**Where.** `router.py:108-112`: `any(f in query_lower for f in {"fetch","get","download","retrieve","pull"}) and any(d in query_lower for d in {"10-k","10k","annual report","earnings transcript","sec","edgar","filing"})`. `"get"` is inside "target", "budget", "forget"; `"sec"` is inside "second", "section", "sector", "security". "What was the budget target for the second quarter?" forces `complex` with no model call. This is `AP` Medium row 1 (`agent-pipeline-audit.md:36`).

**Measured effect: none on the golden set.** Running the predicate over `v1.jsonl` matches 0 of 60 questions (done offline for this audit), and `baseline.md:292` records 0 override hits. It would matter on real chats and on a larger golden set (G-GROW).

**Coupling.** `evaluators.py:223-232` holds a verbatim copy, `router_override_predicate`, and a test fails if the copies diverge (docstring at `evaluators.py:226-228`). Any router fix changes both. Not in the Phase 3 scope list; listed as an open question.

### F-P3-14 · note · The simple/complex split on `gpt-6-luna` is not recorded

The router prompt's examples say "What was Apple's revenue in Q3 2023?" is simple (`router.py:33-34`), which is the closest example to q001 ("How many full-time equivalent employees did Apple have…"), and the brief says `gpt-6-luna` classifies q001 as simple "correct per the prompt". No committed file shows this: the smoke record (`model-migration-smoke.md`) lists metrics but not classifications, and the only recorded classification statistic is Phase 0's "all `complex`" (`baseline.md:292`). **Unverified.** The split matters because the two paths differ: the complex path has the planner (`planner.py:20` guidance, up to 6 steps, per-document steps) and the simple path has one tool call. The Phase 3 design applies query understanding at the executor, after both, so correctness of the split no longer decides query quality (F-P3-01, 05). The first Phase 3 answers run reports classification counts per category so the split is read, not assumed.

### F-P3-15 · design input · The finder follow-up retrieval

**Where.** `executor.py:159-176`. After a successful `document_finder`, a second retrieval runs with `query=state["query"][:500]`, default `top_k`, no filters, even when the plan already contains `document_retrieval`; chunks are appended and deduplicated by content. This is `AP` Medium row 4 (`agent-pipeline-audit.md:38`). Phase 3 only needs to route this call through the same query-understanding step as plan steps, so the "applied on both paths" requirement has no third path that skips it. The redundancy itself stays out of scope.

### F-P3-16 · design input · Retrieval is sequential

**Where.** `executor.py:131-139`: retrieval steps run one at a time "so RAG context is available before the synthesizer". Phase 0's provisional run lost 4 of 60 examples to a `document_retrieval` timeout (q009, q010, q012, q013; `baseline.md` "Why it is provisional"), and A23 now records a network error as an errored example, not as `routed_away` (`run_answers.py:277-289`). Multi-query and per-company retrieval multiply retrieval calls per turn (each call is one query embedding, one search and one rerank). Running them sequentially adds their latencies; running them concurrently adds concurrent embedding requests against a rate-limited endpoint (the Phase 2 record notes about 150 embedding requests a day on GitHub Models, `phase2-exit.md:88-89`). Both numbers are unmeasured. The spec bounds concurrency and the calls per turn.

### F-P3-17 · design input · The answers record cannot attribute a Phase 3 change

**Where.** `common.py:218-244` `RECORDED_SETTINGS` holds models, efforts and retrieval flags; `common.py:248-251` `CHUNKER_SETTINGS` is written to retrieval snapshots only and the comment says "the answers snapshot, and so `run_answers.SCHEMA_VERSION 2`, are unchanged" (`run_answers.py:49`). So an answers file does not say `CHUNKER`, `FISCAL_FILTER` or `SYNTH_CHUNK_LABEL`, and a Phase 3 file would not say its own flags. `check_results` could not tell two arms apart.

**Replay.** `retrieval_queries(plan)` (`run_answers.py:245-258`) reads `plan[].input` only, and `run_retrieval --replay` rejects a file that has none (`run_retrieval.py:695`). A query written inside the executor (a rewrite, a variant, a per-company sub-query) is not in `plan`, so replay would re-run the planner's query and report nothing about rewriting. The executed queries must be recorded where replay can read them.

### F-P3-18 · design input · No embedding cache for answers; rewrites defeat a text cache

`--embed-cache` exists on `run_retrieval` (`check_results.py:81,86` lists `embed_cache` in the retrieval config keys; EMB-3 fills it from M1). `run_answers` has no equivalent: every query an answers run sends is embedded live. A rewritten query is LLM-generated, differs between runs with the same prompt, and so would not hit a cache keyed by query text. Two consequences for the measurement plan: the rewriter's output should be cached per `(question, prompt hash, model)` for eval reproducibility, and the number of embedding requests of a Phase 3 run is a budget item (it is more than one per question when variants are on).

### F-P3-19 · defect · The frontend still sends `model`; the constant is imported in three files

**Where.** `frontend/lib/api.ts:7` `export const DEFAULT_MODEL = "gpt-4o"`, appended as the form field `model` in `frontend/hooks/useStream.ts:89` (import at `:4`) and `frontend/app/(shell)/chat/[id]/page.tsx:137` (import at `:16`). The backend field is optional (`chat.py:523` `model: str | None = Form(None)`) and ignored with a DEBUG log (`chat.py:508-515`; test `tests/test_chat_model_param.py`). So removing the field from the client cannot cause a 422.

**The brief says to remove `model: "gpt-4o"` from `lib/api.ts`.** There is no `model:` key there; the literal is the `DEFAULT_MODEL` constant. Removing only that line breaks the two importers at build time (`next build` and `tsc` fail on a missing export). A correct removal touches three files: delete the constant, delete the two imports and the two `body.append("model", ...)` lines. This widens the "frontend changes only `api.ts`" scope the brief implies; the spec states it and lists it as a question.

### F-P3-20 · note · Names that mislead

`executor.py:185` `reranked_chunks = all_chunks  # TODO: replace with real reranker` and the state key `reranked_chunks` (`state.py` AgentState): the real rerank runs inside `retrieve` (Phase 1). `AP` Low row 2 records this. A new merge step in the executor (spec R10) is the natural place to give the key a true meaning; the spec keeps the key name (state contract, `chat.py`, evals read it) and documents it.

## What is solid

- **Single place for model kwargs.** Every chat call spreads `**chat_params(step)` (`router.py:115`, `planner.py:103`, `tool_selector.py:88`, `synthesizer.py:196`), and tests pin the exact kwargs sets (`tests/agent/test_nodes.py:79-89`, `test_planner.py:223-233`). A new step follows the same pattern.
- **Filters and `doc_ids` are validated before use.** The executor drops `doc_ids` that are not in `available_documents` (`executor.py:52-63`); the tool clamps `top_k`; the retrieval service normalises `ticker`. The same discipline applies to filters the rewriter proposes.
- **Failures do not stop siblings.** `_run_step` never raises (`executor.py:31-106`), so a failed rewrite or variant can degrade to today's behaviour.
- **The graph is small and the state is plain JSON** (`state.py:1-12`); an additive key is cheap.
- **The judge sees what the synthesizer saw.** `build_judge_context` reuses `_doc_label` and the numbered format (`evaluators.py:205-218`), and the external export rebuilds chunks from `synth_chunks` ids (`judge_external.py:119-135`). Keeping that property is a requirement of any Phase 3 change to labels or the cap.
- **Retrieval outcome classification separates a retrieval miss from a prompt miss** (`evaluators.py:381-403`), which is what Phase 3 needs to attribute a gain.

## Not verifiable here

1. Whether `gpt-6-luna` routes q001 `simple` and which node wrote its query (F-P3-02, F-P3-14).
2. Whether any model sends the keyword query "full-time equivalent employees" and what rank it gives q001 (F-P3-01). Phase 1's M1 is also the first place the "22 of 50" smoke rank could be confirmed (`phase1-exit.md:89-94`).
3. The share of the 13.5% false abstention that is `retrieval_hit` (F-P3-11).
4. The rate at which a deterministic sentence/number check would flag correct answers (F-P3-09). Answers files hold chunk ids, never chunk text (`judge_external.py:12`), so the figure check cannot be replayed offline against Phase 0 files; only the citation-marker part can.
5. Latency and cost of one more LLM call per turn and of N retrievals per turn.
6. Whether `FISCAL_FILTER=lenient` helps on a v2 corpus (needs the v2 seed, `phase2-exit.md` CH-1).
