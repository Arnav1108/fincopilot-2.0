# Spec: Agent v2 (RAG v2 Phase 3, query understanding and grounded generation)

- **Status:** draft for review, 2026-12-20. Nothing is implemented. Open questions are listed at the end; none is guessed. Branch `rag/p3-query`, base `41d4331` (Phase 0, the `gpt-6-luna` migration, Phase 1 retrieval v2 and Phase 2 ingestion v2 are all merged).
- **Inputs:** `docs/audits/rag-p3-agent.md` (F-P3-01 to F-P3-20), `docs/audits/agent-pipeline-audit.md` (rows `AP`, older), `docs/evals/baseline.md`, `phase1-exit.md`, `phase2-exit.md`, `model-migration-smoke.md`, `docs/specs/retrieval-v2.md`, `ingestion-v2.md` (Decisions 2026-12-18), `model-migration.md` (D1–D9, R3–R6), `rag-eval-harness.md`.
- **Policy carried over:** D12 holds. No live OpenAI, EDGAR, Voyage or GitHub Models call, no seeding and no app run happen until the code of all phases is complete. Every behaviour change is behind a setting whose default reproduces `41d4331` (retrieval-v2 req 5; `phase1-exit.md` "Input to Phase 2"). One final measurement session turns each Phase 3 flag on and off against the same corpus.
- **Models:** every LLM call keeps going through `chat_params(step)` with the per-step settings (`gpt-6-luna`, effort `none`, temperature unset). Phase 3 adds one step, `rewriter`, with the same defaults. Nothing hard-codes a model.
- **Prices, limits and model facts** in this spec are marked *unverified* where they come from earlier documents. The final session's budget gate re-reads them.
- **A note on names.** The brief refers to rules "A24/A25" of `evaluators.py`. The file cites A25 and A20 in its comments and no A24. This spec refers to the rules by the code (`evaluators.py:31-35`, `:121-158`).

## Goal

Make the agent send retrieval the query that finds the passage, give each company its share of the evidence, and check that what it writes is supported by what it was shown, without raising false abstention. Concretely: rewrite the retrieval query into keyword form (with optional fusion of several forms) on both the simple and the complex path; advertise the filters the tool already supports; split a cross-company question into per-company retrievals with a quota; clean up what the synthesizer sees; check citations and figures after generation; and write a prompt that answers first when the excerpts allow it. Everything ships behind settings, so the final session can measure each part alone.

## Background

The problem in numbers (Phase 0, `gpt-4o`/`gpt-4o-mini`; `baseline.md`): Hit@5 0.558, pool Recall@50 0.875 (the answer is usually in the pool but ranked low); cross_company Hit@5 0.000 and answers retrieval_miss 0.750; false abstention 0.135 (0.250 on cross_company); faithfulness 0.882. q001's answer chunk ranks 38 of 50 for the raw question, and on `gpt-6-luna` the smoke run lost it (`model-migration-smoke.md:54-59`). Phase 1 attacks ranking inside retrieval; Phase 2 attacks chunk quality. Neither touches what the agent asks for or how the answer is checked (`ingestion-v2.md` says cross_company "is a query-planning problem (Phase 3)").

What the audit found, in one line each:
- No node owns the query form; the selector has no guidance on it at all (F-P3-01, 02).
- Filters and `top_k` exist in the tool and in the harness but are never advertised; `fiscal_year` does nothing on a v1 corpus (F-P3-03).
- Plans concatenate chunks in order and the synthesizer cuts at 10, so a later company can vanish; a cross-company question on the simple path gets one retrieval (F-P3-04, 05).
- The synthesizer sees every retrieval chunk twice, once cut at 4,000 characters (F-P3-06); the cap is hard-coded in four places (F-P3-07); the `sources` event can list more chunks than the model numbered (F-P3-08).
- Nothing checks citations or figures, and a check cannot retract streamed text (F-P3-09, 10); the RAG prompt has no rule for partial evidence (F-P3-11).
- The answers record carries no Phase 2 or Phase 3 flags and replays only the planner's query (F-P3-17).

**What this phase does not promise.** Rewriting and quotas can lift Hit@5 and cross_company. They cannot create a chunk Phase 2 did not cut well, and `fiscal_year` advertising has no effect on the v1 corpus. The grounding checks reduce unsupported figures; they do not detect a wrong direction ("rose" for "fell") or a wrong cited chunk for a right number. The measurement reports each category.

### Decisions (this spec; proposed, each reversible by a setting)

- **D-P3-1. One place decides the query: the executor.** Query understanding runs between the plan and the tool call, for every `document_retrieval` call, including the finder follow-up. The router, planner and selector keep their roles. This applies to both paths without touching the router's split, and the split no longer decides query quality (F-P3-14).
- **D-P3-2. Understanding is a separate LLM step (`rewriter`)**, one call per retrieval step, with its own model setting. The alternative, putting the same instructions into the planner and selector prompts, is listed as Option B below and as open question Q1.
- **D-P3-3. Retrieval is not changed.** Variants, fusion and quotas are done in the agent by calling the existing `document_retrieval` tool several times. `retrieval.py`, the rerankers, ingestion and the golden set are untouched (scope check, R3).
- **D-P3-4. Filters from the rewriter are hints, never fatal.** An understanding-derived filter that returns nothing is dropped and the call repeated once (R15). A planner-written `doc_ids` is never dropped by this rule.
- **D-P3-5. The default of every flag is today's behaviour**, including prompts (byte-identical constants), call kwargs, state keys and SSE events.
- **D-P3-6. Grounding has three modes.** `off` (today), `observe` (checks run, results are logged and recorded, the answer and the stream are untouched), `enforce` (the RAG answer is buffered, checked, repaired at most once, then emitted). `enforce` changes the user experience (no incremental text for RAG answers) and is open question Q2.
- **D-P3-7. The figure check allows simple arithmetic** between figures that are themselves grounded, as the faithfulness rubric does (`rubrics/v1.json`), so it is not stricter than the judge.
- **D-P3-8. No golden text in prompts.** The few-shot examples of every new prompt use companies and wording that are not in `golden/v1.jsonl` (R6c, tested).
- **D-P3-9. The judge does not change.** `rubrics/v1.json` (`rag-judge-v1`, SHA-256 of both prompts as recorded) stays byte-identical, so ANS-2 and the Phase 3 arms are judged by the same rubric.

## Scope

### In scope
- `backend/app/agent/`: new `query_understanding.py`, `grounding.py`; edits to `executor.py`, `synthesizer.py`, `planner.py`, `tool_selector.py` (v2 prompts as new constants), `state.py` (two optional keys).
- `backend/app/services/figures.py` (new, moved from `evals/evaluators.py`; R41).
- `backend/app/config.py` (settings, the `rewriter` step, validators); `backend/app/services/llm_params.py` unchanged in code (`STEPS` drives it).
- `backend/evals/` (`evaluators.py` imports from `figures`; cap from settings; `run_answers.py` schema 3; `check_results.py`; `common.py` recorded settings; `--rewrite-cache`).
- `frontend` removal of `DEFAULT_MODEL` (three files, R49; Q7).
- Tests (mocked only) and docs: `docs/evals/phase3-exit.md` at the end of implementation.

### Out of scope
- Retrieval, reranking, FTS, ingestion, chunking, the golden set, the judge rubric.
- The router prompt and its keyword override (Q6 lists the substring fix as a question; F-P3-13).
- Fixing mixed-plan prompt selection (F-P3-12, `AP` row 1) and the finder's redundant follow-up (F-P3-15, `AP`); Phase 3 only keeps them from getting worse.
- Corrective retrieval (retry when retrieval looks weak) and an answer-level abstention classifier: listed as options, not specified (Q12).
- Streaming a correction event to the UI (needs a frontend change; Q2).
- Production rollout (runbook comes after the final session).

## User flow

### Happy path: a single-company figure question (simple path)
1. Router: `simple`. Tool selector: `document_retrieval` with `query` = the question or a phrase (v1) or a keyword phrase plus optional filters (`AGENT_PROMPTS=v2`).
2. Executor, for the retrieval step: with any `QUERY_*` flag on, the rewriter returns a keyword query and zero or one entity. The executor builds one target. With `QUERY_REWRITE=keyword` it retrieves with the keyword query; with `multi` it retrieves with the original and the keyword query (and the hypothetical passage, if `QUERY_HYDE`), fuses the lists by reciprocal rank, and keeps the top `top_k`.
3. Synthesizer: numbered chunks, labels as `SYNTH_CHUNK_LABEL` says, the v2 prompt if `SYNTH_PROMPT=v2`. With `GROUNDING_CHECKS=observe` the answer is checked after streaming and the result is recorded.

### Happy path: a cross-company question (either path)
1. The planner (complex) or the selector (simple) produces one retrieval step, or one per company.
2. With `QUERY_ENTITY_SPLIT=on`, a step without `doc_ids` or `ticker` whose rewriter output names two or more companies in the conversation becomes one target per company, each with `ticker`, optional `fiscal_year`/`form_type` and that company's keyword query.
3. With `RETRIEVAL_MERGE=quota`, each target gets `floor(cap/G)` slots (the remainder to the first targets; unused slots go to targets that have more), so the 10 chunks the model sees hold both companies. Output order is group by group.
4. The synthesizer answers each company separately (v2 prompt rule 8) and compares only what both sides have (rule 6).

### Edge cases
- **Rewriter fails, times out, or returns invalid JSON or an unknown ticker:** the original query is used, no filter is added, a WARNING is logged, the turn goes on (R10).
- **A filter empties a target:** the target repeats without the understanding-derived filters and is marked `filters_relaxed` (R15).
- **The conversation has documents without tickers (uploads):** `Companies: none`; no ticker filter; no split.
- **One company named, or none:** one target.
- **Entities name companies with no document in the conversation:** those entities are dropped (a ticker not in the list becomes null; an entity with no usable ticker after validation is not split off). The answer prompt's rule 7 says what is missing.
- **More than 4 entities:** the first 4 are used; WARNING.
- **A plan with several retrieval steps already targeted by `doc_ids`/`ticker`:** no split; each step is rewritten alone and the merge is `concat` or `quota` over steps.
- **Total retrieval calls would exceed `RETRIEVAL_CALLS_MAX`:** variants are dropped in this order: `hyde`, then `original` when a keyword variant exists, then lowest-priority targets' variants; every target keeps at least one call.
- **`GROUNDING_CHECKS=enforce` and a non-RAG answer** (tool-only or general): the check does not run (no chunks); streaming is unchanged.
- **Enforce and repair fails (API error):** the draft is used with the on-fail rule applied to the first report; the error is logged (R38).
- **No-documents guard** (`synthesizer.py:182`): unchanged and runs before any Phase 3 logic.

## Detailed requirements

### A. Flags, gates and delivery order

**R1.** Every behaviour change in this spec is behind a setting listed under "Settings and defaults". With every setting at its default, the following are identical to `41d4331`: the six prompt constants (SHA-256 pinned in a test), every `chat.completions.create` kwargs set, the executor's returned dict keys and values, the synthesizer's user message, the SSE events, and the `AgentState` keys that nodes return.

**R2.** Settings are read at call time (`settings.X` inside the function), as `chat_params` does, so tests and env changes take effect without a reload.

**R3.** Scope: the diff against the plan's merge base must not touch `backend/app/services/retrieval.py`, `backend/app/services/rerankers/`, `backend/app/ingestion/`, `backend/app/tasks/`, `backend/alembic/`, `backend/evals/golden/`, `backend/evals/rubrics/`. `backend/app/config.py` and `backend/app/api/v1/chat.py` change only as stated (chat.py: not at all).

**R4.** New step `rewriter`: append `"rewriter"` to `STEPS` (`config.py:11`), settings `REWRITER_MODEL="gpt-6-luna"`, `REWRITER_REASONING_EFFORT="none"`, `REWRITER_TEMPERATURE=None`, and `STEP_OUTPUT_TOKEN_CAPS["rewriter"] = 400`. The cap is above the D3 threshold (256) so effort need not be forced, but the default is still `none`. Knock-on edits: the hard-coded step tuple in `evals/common.py:242` (`RECORDED_SETTINGS`, "same order as `app.config.STEPS`"), `tests/test_llm_params.py` (expects the step list) and the startup-validation tests. `docs/specs/model-migration.md` is history and is not edited; the new step is documented here only.

**R5. Delivery order.** Each step has a verification; none is skipped (CLAUDE.md).

| Step | Content | Verify (mocked, offline) |
|---|---|---|
| P3-1 | Settings, validators, `rewriter` step, `RECORDED_SETTINGS` | `test_llm_params`, new `test_agent_v2_settings`; defaults parity tests |
| P3-2 | `app/services/figures.py` move; `evaluators` imports it | existing `tests/evals/test_evaluators.py` unchanged and green; new parity test |
| P3-3 | Synthesizer context flags (cap, tool JSON, `sources`); evaluators follow the cap | cap parity test; default user message byte-identical |
| P3-4 | `query_understanding.py` + rewriter prompt | exact-kwargs test; validation table |
| P3-5 | Executor: targets, variants, fusion, merge, trace | unit tests of the pure functions; executor tests with a fake tool |
| P3-6 | Planner and selector v2 prompts | prompt SHA tests; exact-kwargs tests |
| P3-7 | RAG prompt v2 | prompt SHA; message-assembly tests |
| P3-8 | `grounding.py` and `observe` | table-driven rule tests; observe leaves output and stream unchanged |
| P3-9 | `enforce`, repair, on-fail | buffering and persisted==emitted tests |
| P3-10 | Eval harness: schema 3, trace to replay, rewrite cache, summary | harness tests; `check_results` on a synthetic file |
| P3-11 | Frontend `DEFAULT_MODEL` removal (if Q7 yes) | `npx tsc --noEmit`, `npm run build`, `npm run lint` |
| P3-12 | Docs and exit gate (`phase3-exit.md`) | G-END (section L) |

### B. Settings (`app/config.py`)

**R6.** The settings below, with their defaults, are added to `Settings` (table "Settings and defaults"). Validators: `QUERY_HYDE=True` requires `QUERY_REWRITE="multi"` (startup error naming both settings, as D3 does); `QUERY_VARIANT_DEPTH`, `AGENT_TOP_K` in 1..10; `QUERY_REWRITE_MAX_VARIANTS` in 1..4; `SYNTH_CHUNK_CAP` in 1..20; `GROUNDING_ON_FAIL` only matters with `enforce`.

**R6a.** `AGENT_TOP_K` default 5 equals the schema default of `DocumentRetrievalInput.top_k`, so the default is unchanged.

**R6b.** `SYNTH_CHUNK_CAP` default 10 equals `RERANK_MAX` and `TOOL_MAX_TOP_K`.

**R6c.** (Prompt hygiene.) No prompt added by this spec may contain a substring of 30 or more characters that appears in any `question` of `golden/v1.jsonl`, nor the name or ticker of a company in `golden/corpus.json` (AAPL, MSFT, NVDA, JPM, XOM and their names). A test enforces it for every new prompt constant.

### C. Query understanding (`app/agent/query_understanding.py`)

**R7. When it runs.** For each `document_retrieval` call the executor is about to make (plan steps and the finder follow-up), once per call, if `QUERY_REWRITE != "off"` or `QUERY_ENTITY_SPLIT == "on"`. With all three at default no rewriter call is made and no code path from this module runs.

**R8. Input.** One user message, exactly:

```
Question: {state["query"]}
Search text: {step input "query", or state["query"] for the finder follow-up}
Companies: {comma-separated distinct upper-case tickers of available_documents, or "none"}
Filing types: {comma-separated distinct doc_type values of available_documents, or "unknown"}
HyDE: {"yes" if QUERY_HYDE else "no"}
```

The message contains no document text and no chunk. (The question already goes to the planner and the selector, so this adds no new data to the provider.)

**R9. Output and validation.** The reply must be a JSON object. The module accepts the keys `keyword_query`, `hyde`, `entities`; other keys are ignored. Then, in order:
1. `keyword_query`: a non-empty string, trimmed, at most 200 characters (longer is cut at a word boundary); otherwise treated as absent.
2. `hyde`: used only if `QUERY_HYDE`; a string up to 400 characters; text that contains any digit is rejected (R12).
3. `entities`: a list; at most 4 are kept. For each: `ticker` is kept only if it equals, case-insensitively, a ticker in `available_documents` (stored upper-case, `normalise_ticker`), else null; `fiscal_year` is kept only if an int in 1990..2100; `form_type` goes through `normalise_doc_type` (`schemas/tools/document_retrieval.py:323`) and is null if not 10-K or 10-Q; `keyword_query` as in 1.
4. An entity with a null ticker is useful only as the single hint of a one-company question; for a split it must have a ticker (R13).

**R10. Failure.** Any exception, timeout (`QUERY_UNDERSTAND_TIMEOUT_S`), non-JSON, or non-object reply gives the empty result (no keyword query, no hyde, no entities). The executor then behaves as with all flags off for that call. `query_understanding_failed` is logged at WARNING with the error type, never with the query. The turn never fails because of this module.

**R11. No document or conversation content leaves the process in this call beyond R8.** The prior messages and the summary are not sent.

**R12. HyDE.** With `QUERY_HYDE` the rewriter also writes a short passage in filing style, words only, no number, amount, percentage or date (the prompt says so and R9.2 enforces it). The reason: a hypothetical answer with an invented figure pulls the embedding toward that figure's digits, which are exactly what a table chunk would not share. HyDE is one more variant (`kind="hyde"`) in `multi` mode; it is never used alone.

**R13. Targets.** A target is `{queries: [variant...], doc_ids, ticker, doc_type, fiscal_year}`. For one retrieval step:
- if the step has `doc_ids` or `ticker` set (by the planner or selector): one target, filters from the step, `QUERY_ENTITY_SPLIT` does not apply;
- else if `QUERY_ENTITY_SPLIT=on` and at least two entities with distinct non-null tickers remain after R9: one target per entity, with that entity's `ticker`, `fiscal_year`, `form_type` (as `doc_type`) and keyword query;
- else if exactly one entity remains (any ticker or period, on or off split): one target with its filters, unless the step already sets them (R14);
- else one target with no filters.
Filters from the rewriter (the single-entity case included) are applied only when `QUERY_ENTITY_SPLIT=on`; with it off the rewriter supplies query text only. This keeps the ablation clean: P3-B and P3-C change the query and nothing else.

**R14. Precedence.** A filter the planner or selector set wins over the rewriter's. The rewriter fills only missing keys.

**R15. Filter relaxation.** If a target that carries understanding-derived `ticker`, `fiscal_year` or `doc_type` returns zero chunks, it repeats once without those keys (the step's own `doc_ids` stay). The trace marks the repeat `filters_relaxed: true`. Cost: one extra retrieval call, counted against `RETRIEVAL_CALLS_MAX`.

**R16. Variants.** Per target, in this order: with `QUERY_REWRITE=keyword`, `[keyword_query]` (the original query if the keyword query is absent); with `multi`, `[original, keyword_query, hyde]`, each present, de-duplicated on lower-cased whitespace-normalised text, at most `QUERY_REWRITE_MAX_VARIANTS`. With `QUERY_REWRITE=off` (split only) the variants are `[original]`, and for a split target `[that entity's keyword_query or the original]`. "Original" is the step's `query` after the existing 500-character cut (`executor.py:51`).

**R17. Calls.** Every variant is one call of `TOOL_REGISTRY["document_retrieval"]` with a `DocumentRetrievalInput` built as `_run_step` builds it today (`user_id`, `conversation_id`, `doc_ids` validated against `available_documents`, `executor.py:43-65`). `top_k` of a variant call: the target's `k` when the target has one variant; `QUERY_VARIANT_DEPTH` (default 10, clamped by the tool) when it has several, so fusion has depth.

**R18. Fusion.** For targets with several variants: reciprocal rank fusion over the variants' lists keyed by `chunk_id`, `score = Σ 1/(60 + rank)` (rank 1-based; 60 is a constant of this module, not retrieval's `RRF_K`), ties broken by the best single rank, then by variant order. The target's result is the top `k` by fused score. A fused chunk keeps its first occurrence's content and metadata and its best-ranked occurrence's `similarity_score`; scores of different variants are not comparable, so the fused list order, not the score, is the signal. A pure function `fuse_ranked(lists, k) -> list[ChunkResult]`.

**R19. Concurrency and budget.** Variants of one target and the targets of one step run concurrently, bounded by `asyncio.Semaphore(QUERY_MAX_CONCURRENCY)` (default 3). Plan steps stay sequential as today (`executor.py:131-139`; F-P3-16). A turn makes at most `RETRIEVAL_CALLS_MAX` (default 8) retrieval calls including relaxations; over the budget, R-edge-case order applies. Each retrieval call is itself one query embedding (`retrieval.py` `_embed_query`), so the budget is also the embedding-request budget of the turn.

**R20. Merge across groups (`RETRIEVAL_MERGE`).** A group is one plan step's fused chunk list, or one entity target's list. `concat` (default) is today's behaviour exactly: extend in plan order, `_dedup_chunks` by content. `quota`:
1. G = number of groups with at least one chunk. If G ≤ 1, same as `concat`.
2. Slots `cap = SYNTH_CHUNK_CAP`; each group gets `cap // G`, the first `cap % G` groups one more.
3. A group with fewer chunks than its slots frees the rest; freed slots go round-robin to groups that still have chunks, in group order.
4. Selection is by rank within a group; duplicates (same `chunk_id`, else same content) are skipped, and the next chunk of that group is taken.
5. The result is ordered group by group (group 1's chunks in rank order, then group 2's), so `[N]` numbering is stable and the v2 prompt's per-company answer (rule 8) reads in order.
`retrieved_chunks` keeps every chunk (deduplicated as today); `reranked_chunks` is the quota-selected list (this gives the state key the meaning its name implies; F-P3-20).

**R21. Trace.** When any of `QUERY_REWRITE`, `QUERY_ENTITY_SPLIT`, `RETRIEVAL_MERGE`, `AGENT_TOP_K` differs from its default, the executor returns `retrieval_trace: list[dict]` in addition to today's keys. One dict per retrieval call: `step_key`, `target`, `variant_kind` (`original`, `keyword`, `hyde`, `entity`), `query`, `doc_ids`, `filters` (`ticker`, `doc_type`, `fiscal_year`), `filters_relaxed`, `top_k`, `chunk_ids`, `error`. The trace holds query text (in-process state only); it is never logged above DEBUG and never persisted by `chat.py`. At defaults the key is absent (R1).

**R22. Finder follow-up.** The call at `executor.py:159-176` goes through the same function (same understanding, variants, trace), with the finder's input unchanged and no extra filter (D-P3-3 scope). Behaviour at default flags is unchanged.

**R23. `AGENT_TOP_K`.** For a `document_retrieval` plan step with no `top_k`, the executor sets `top_k = AGENT_TOP_K` on the copy it validates (`raw_input`, `executor.py:40`). A `top_k` the planner or selector set (v2 prompts may) wins. Under `quota`, a group's own `k` is `min(10, ceil(cap / G))` when the group came from a split; plan-step groups keep their step `k`. The tool still clamps to 10.

### D. Planner and tool-selector prompts (`AGENT_PROMPTS`)

**R24.** `AGENT_PROMPTS=v1` (default) uses the existing `_SYSTEM_PROMPT` constants unchanged. `v2` uses new constants `_SYSTEM_PROMPT_V2` in `planner.py` and `tool_selector.py` (full text under "Prompts"). The v2 prompts advertise `ticker`, `doc_type`, `fiscal_year` and `top_k` on `document_retrieval`, ask for a keyword query, tell the planner to issue one step per company with `ticker` for a comparison, and tell the selector to select `document_retrieval` once for a comparison (the executor splits it; the v1 text "do not select this tool … routed as complex" is dropped, F-P3-05).

**R25.** Validation and normalisation of those inputs is unchanged and already exists: `DocumentRetrievalInput` upper-cases `ticker`, maps `doc_type` aliases, and accepts `fiscal_year`; the executor drops invalid `doc_ids`. An invalid value (a `doc_type` of "annual report") is ignored and logged by the existing `_doc_type_ignored` path, as today.

**R26.** The v2 prompts tell the model to set `fiscal_year` only when the question says "fiscal" or "FY" with a year. Reason: a wrong fiscal year is worse than none, because `strict` returns nothing and `lenient` drops only chunks of other years. On a v1 corpus (no fiscal data) the field has no effect (F-P3-03); the measurement plan therefore reads `fiscal_year` effects only on the v2 corpus.

**R27.** The router prompt and keyword override are unchanged. The answers record's `classification` is summarised per category in the Phase 3 report (R43).

### E. Synthesizer context (`synthesizer.py`)

**R28. `SYNTH_CHUNK_CAP`.** The slice `reranked_chunks[:10]` (`synthesizer.py:233`) becomes `[:settings.SYNTH_CHUNK_CAP]`. In `evals/evaluators.py`, `SYNTH_CHUNK_LIMIT` stays as the name of the default (10) for tests, and the three users (`build_judge_context` `:216`, `retrieval_outcome` `:399`, and `run_answers.synth_chunks` `:294`) call a function `synth_chunk_limit()` that reads `settings.SYNTH_CHUNK_CAP` at call time (lazy `app.config` import inside the function, as `evaluators.py` does for `_doc_label`). A test asserts that for caps 3, 10 and 12 the "Document chunks" block of the synthesizer's user message equals `build_judge_context(chunks)` and that `synth_chunks` returns the same count.

**R29. `SYNTH_RETRIEVAL_JSON`.** `include` (default) is today's behaviour. `omit` leaves `document_retrieval` envelopes out of the "Tool Results" lines (their chunks are in the numbered block). If nothing else is left, the "Tool Results:" block is not added (failed-tool lines still are). `successful`/`failed` and the prompt selection (`synthesizer.py:178-193`) are unchanged, so a retrieval-only plan still gets the RAG prompt.

**R30. `SYNTH_TOOL_JSON_MAX_CHARS`** (default 4000, `synthesizer.py:223-224`): the per-envelope cut. The marker stays `"..."`. Whenever a cut happens, an INFO event `synth_tool_json_truncated` records the tool name, original length and limit, in every mode (logging only).

**R31. `SOURCES_MATCH_SYNTH`** (default false). When true the `sources` event (`executor.py:188-189`) carries `reranked_chunks[:SYNTH_CHUNK_CAP]`, so the UI's source list matches the model's `[N]` numbers (F-P3-08). The `retrieved_chunks` state is unchanged.

**R32. Labels.** `_doc_label` and `SYNTH_CHUNK_LABEL` are unchanged (Phase 2). The v2 RAG prompt describes the label in terms that hold for both settings (R33). Whether `header` or `filename` is better remains CH-9 of `phase2-exit.md` (optional there); Q8 asks whether to make it required.

**R33. `SYNTH_PROMPT`.** `v1` (default) uses `_SYSTEM_PROMPT_RAG`. `v2` uses `_SYSTEM_PROMPT_RAG_V2` (full text below) for the RAG path only. `_SYSTEM_PROMPT_TOOLS` and `_SYSTEM_PROMPT_LLM_ONLY` are unchanged. The v2 prompt keeps the product rules of v1 (no recommendations, analyst profile, multi-document structure), adds a clause for a "Tool Results" block (F-P3-12), and adds the answer-first, exact-figure, citation and partial-evidence rules (D-P3 abstention policy, R40).

### F. Grounded generation

**R34. Module `app/agent/grounding.py`** (pure, no I/O, no model): `check_answer(answer, chunks, *, question, cap) -> GroundingReport`, `looks_like_abstention(answer) -> bool`, `annotate(answer, report) -> str`, `drop_ungrounded(answer, report) -> str`. It imports `app.services.figures` (R41) and nothing from `evals`.

**R35. Text units.** The answer is first cleaned: markdown emphasis characters removed; `[N]` markers located (R36) and then replaced by a space before any number is extracted (otherwise `[1]` parses as the number 1). Units are lines (bullets, table rows) and, inside a line, sentences split at `(?<=[.!?])\s+(?=[A-Z$(\[\d])` with a protected-token list (`U.S.`, `U.K.`, `Inc.`, `Corp.`, `Co.`, `Ltd.`, `vs.`, `approx.`, `No.`, `Mr.`, `Dr.`) and decimals never split.

**R36. Citations.**
1. Markers are `\[(\d+)\]` (the same regex as `evaluators._CITATION_RE`, `:192`). A marker `N` is *out of range* if `N < 1` or `N > number of chunks the model saw` (`min(len(reranked_chunks), cap)`).
2. A *claim sentence* is a unit that contains at least one *claim number* (R37). A claim sentence is *uncited* if neither it nor its line contains a marker. (A marker anywhere in the same bullet or table row counts; a marker in the next sentence of the same paragraph does not.)
3. Paragraph-level citation (one marker closing a paragraph of several sentences) is reported as uncited. Whether to relax this is decided from the `observe` data (Q9).

**R37. Claim numbers.** Numbers are extracted with `figures.extract_numbers` (the evaluator's regex and scale handling). A number is excluded from checks if it is: year-like (integer 1900..2100 without decimals, `YEAR_RANGE`); part of a date (a month name followed by a day, optional year, removed before extraction); part of a form or section token (`10-K`, `10-Q`, `Item 1A`, `Part II`, `Note 7`, `Q3`, `FY`, `fiscal 2026`); a list index at the start of a unit (`1.`, `(a)`, `2)`); or a number that also appears in the user's question (restated, given). Percentages, dollar amounts and counts all count.

**R38. Figures.** For each claim number `x` in a unit, let `C` be the chunks whose markers are in that unit (all chunks the model saw, if the unit has no marker; the citation rule already reports that case). `x` is *grounded* if some number `y` extracted from the text of a chunk in `C` matches it under `figures.chunk_number_matches(x, y)`:
1. A `%` number matches only a `%` number.
2. Compare absolute values (direction is not checked; documented limitation).
3. `x` is tried at its stated scale; if `x` has no scale word it is also tried at the implicit scales the evaluator uses for key figures (`IMPLICIT_SCALES`: 1e3, 1e6, 1e9), under the same eligibility rule (A25: not a year, at least 3 significant digits or a `$`). The chunk number `y` gets the same treatment, because a table cell ("82,378") carries its scale in a header that is often not in the chunk. A match is a match at any combination of these scales.
4. Tolerance is `max(0.005·|y|, 0.5·10^(−dx)·sx)`, with `dx` the decimals and `sx` the scale of `x`, i.e. the evaluator's rule with the answer number playing `x`. So "$82.4 billion" matches a chunk's "82,378" (millions): |82.4e9 − 82.378e9| = 2.2e7 ≤ 5e7.
5. *Derived:* `x` that is not grounded directly is grounded if it equals, within `max(0.01·|x|, half-unit)`, the sum, the absolute difference, the ratio, the percent change `(a−b)/b·100`, or the ratio times 100, of two *grounded* numbers `a`, `b` of the same answer. The operand pool is the answer's own grounded numbers, so the check is O(n²) in the answer, not in the chunks. One level only: derived numbers are not operands.
6. A number that is neither grounded nor derived is *ungrounded*.

**R39. Report.** `GroundingReport`: `n_chunks`, `citations` (sorted unique), `out_of_range`, `claim_sentences`, `uncited` (indices), `numbers_checked`, `ungrounded` (list of `{raw, sentence_index}`), `derived_count`, `ok` (no out-of-range, no uncited, no ungrounded). It holds no chunk text; answer fragments appear only in the problem list sent to the repair call (R43).

**R40. Abstention policy (reduce false abstention without raising unfaithful answers).** Three parts, each a flag:
1. *Prompt* (`SYNTH_PROMPT=v2`): answer first when an excerpt states the figure (rule 2); partial evidence is answered and the gap named (rule 6); a decline must say "the retrieved excerpts" and name what is missing (rule 7), which is true when retrieval missed and keeps the faithfulness rubric neutral (it ignores abstention statements, `rubrics/v1.json`).
2. *Retrieval* (`QUERY_*`, `RETRIEVAL_MERGE`): the cause of most declines in the Phase 0 data is a missed chunk (`retrieval_miss_rate` 0.346; F-P3-11 says the share of declines after a hit is unmeasured).
3. *Guard* (`GROUNDING_CHECKS`): the more the model is encouraged to answer, the more the figure check matters; `enforce` removes or flags figures no excerpt supports, so a gain in answers is not bought with unsupported ones.
No code changes the answer to or from an abstention except repair rule 5 of `_GROUNDING_REPAIR_PROMPT` (when nothing supported is left, the answer says so). `looks_like_abstention` (a phrase list: "do not contain", "not provided", "cannot find", "no information", "does not state", "not in the retrieved") is a logged diagnostic, never a control; the judged `abstained` stays the authority for metrics.

**R41. `enforce` flow** (RAG path only: `reranked_chunks` non-empty and the RAG prompt used; otherwise as today):
1. Generate with `stream=True` as today, but do not call `emit_event` for tokens; collect them.
2. `check_answer`. If `ok`: emit the whole draft as one `token` event and set `final_output = draft`.
3. If not `ok`: one repair call (R42), non-streamed, buffered; check again. If `ok`: emit the repaired text.
4. If still not `ok`, or the repair call errored: apply `GROUNDING_ON_FAIL` to the last text and its report: `annotate` (default) appends `"\n\nNote: these figures could not be matched to the cited excerpts: {list}. Check them against the sources."` (and, for uncited claims only, nothing); `drop` removes the units with ungrounded numbers and appends `"\n\nSome figures were removed because the cited excerpts do not support them."`; if `drop` leaves nothing, `annotate` is used.
5. The text emitted is exactly the text stored in `final_output` (tested). The `grounding` record says what happened (`draft_ok`, `repaired`, `on_fail_applied`).
6. Latency: the user sees no text until generation ends, plus up to one more generation. This is the cost Q2 asks about.
`observe` follows step 1 of today's flow (tokens are streamed as they arrive), then runs `check_answer` on the final text and records the report; output and events are unchanged (tested with a recording queue).

**R42. Repair call.** `chat_params("synthesizer")` plus `messages` only (no `stream`, no `response_format`); system prompt `_GROUNDING_REPAIR_PROMPT` (below); user message built from the question, the numbered excerpts exactly as in the synthesizer's message, the draft and the problem list. Problems are generated by code, one per line, from the report: `- the figure "{raw}" in "{first 160 characters of the sentence}" is not in the cited excerpt(s) [{ns}]`, `- "{sentence start}" states a figure and has no citation`, `- the marker [{N}] does not exist (excerpts are numbered 1 to {n})`. One attempt only. The repair text replaces the draft; it is not shown with the draft.

**R43. State and record.** `AgentState` gains optional `retrieval_trace: list[dict]` and `grounding: dict`. `grounding` (when mode is not `off`): `mode`, `ok`, `n_chunks`, `out_of_range`, `uncited`, `numbers_checked`, `ungrounded` (count and the raw tokens), `derived_count`, `abstained_heuristic`, `repaired`, `on_fail_applied`, `repair_error`. No answer text.

### G. Shared figure code (`app/services/figures.py`)

**R44.** Move, without behaviour change, from `evals/evaluators.py` to `app/services/figures.py`: `SCALE_WORDS`, `IMPLICIT_SCALES`, `YEAR_RANGE`, `IMPLICIT_SCALE_MIN_SIG_DIGITS`, `RELATIVE_TOLERANCE`, `_NUMBER_RE`, `ExtractedNumber`, `extract_numbers`, `_is_year_like`, `_implicit_scale_eligible`, `number_matches`. `evaluators.py` imports and re-exports every public name, so `evaluators.extract_numbers`, `evaluators.number_matches`, `evaluators.ExtractedNumber` and the private helpers existing tests use keep working. `figures.py` imports nothing from `app.*` or `evals` (`app/__init__.py` and `app/services/__init__.py` are empty, so the import has no side effect and `evaluators.py` may import it at module level without breaking its "no app import before bootstrap" rule). New in `figures.py`: `chunk_number_matches` (R38.3–4) and `derives(x, a, b)` (R38.5).

**R45. Parity.** A test runs every number-extraction and matching fixture of `tests/evals/test_evaluators.py` through both `evaluators.*` and `figures.*` and asserts the same results, and asserts `evaluators.extract_numbers is figures.extract_numbers`. The Phase 0 A25 re-score claim ("0 of 40 flips", `baseline.md:154`) is not re-run; the move changes no code path.

### H. Eval harness (`backend/evals/`)

**R46. Schema 3.** `run_answers.SCHEMA_VERSION = 3`. The answers `config` records, in addition to today's keys, every setting in a new tuple `PHASE3_SETTINGS` (all settings of the table below that are not models) and `CHUNKER_SETTINGS` (Phase 2's tuple, which today goes to retrieval snapshots only, `common.py:246-251`), plus the `rewriter` step's three settings (R4). `check_results.ANSWERS_SCHEMA_CONFIG_KEYS` gets `3: ("judge", *PHASE3 keys)`; schema 2 files remain valid; a schema 3 file missing a key fails. This is what lets a later reader tell two arms apart.

**R47. Queries recorded for replay.** `run_answers.retrieval_queries` reads `final["retrieval_trace"]` when present, one `{query, doc_ids, filters, variant_kind, target}` per executed call, else the plan as today. `run_retrieval --replay` (`load_replay`, `run_replay`) reads `query`, `doc_ids`, `filters` and ignores the extra keys (a test pins this). Replay therefore re-ranks each executed query on its own; the fused, merged, answer-level effect is read from the answers file's `retrieval_outcome`, not from replay.

**R48. Per-example and summary fields.** Per example: `grounding` (R43), `retrieval_calls` (len of trace, or the count of ok retrieval tools). Summary (answerable): `classification_counts` by category, `uncited_claim_rate`, `ungrounded_figure_rate`, `out_of_range_rate`, `repair_rate`, `abstained_heuristic_rate` (diagnostic), `retrieval_calls_mean/max`, `filters_relaxed_count`, `understanding_failed_count`. These are recorded, not gated.

*Formulas (amended 2026-12-24, as implemented in `run_answers.phase3_summary`; `phase3-exit.md` deviation 16).* Every summary field is over the answerable, non-errored examples. The grounding rates read only full reports (an observe or enforce `check_error` record is skipped); under `enforce` they count the draft.
- `uncited_claim_rate` = Σ uncited claim sentences / Σ claim sentences;
- `ungrounded_figure_rate` = Σ ungrounded figures / Σ figures checked (`numbers_checked`);
- `out_of_range_rate` and `abstained_heuristic_rate` = the share of examples with a full report that have any out-of-range citation, or the abstention heuristic true;
- `repair_rate` = the share of `enforce` examples whose draft failed the check, so a repair call was made (errored repairs included);
- a rate or ratio over zero examples or a zero denominator is null;
- `classification_counts` = examples per category and classification (`none` when absent);
- `retrieval_calls_mean/max` over the examples that have `retrieval_calls`;
- `filters_relaxed_count` = Σ of a per-example `filters_relaxed_calls` (trace entries with `filters_relaxed`);
- `understanding_failed_count` = Σ of a per-example `understanding_failed`. The harness counts that at the rewriter call (`watch_understanding`), because the trace cannot tell a failure from a reply without keyword queries;
- `latency_ms_p50` and `latency_ms_p95` are also recorded (nearest rank).

**R49. `--rewrite-cache PATH`** on `run_answers` (eval only). `query_understanding` has a module-level hook `_cache` (default `None`, as `retrieval._embed_query` is an injection point). With the flag, the harness installs a dict-like cache loaded from PATH, keyed by `sha256(question \x1f search_text \x1f tickers \x1f prompt_sha \x1f REWRITER_MODEL \x1f effort \x1f hyde)`. A hit skips the LLM call; a miss calls and, after the run, writes PATH. This makes an ablation reproducible (the rewrite is the same text across arms and reruns) and gives the embedding cache of `run_retrieval --embed-cache` something to hit (F-P3-18). The PATH's SHA-256 is recorded in the config. Production never sets the hook.

**R50.** `judge_external export` and the rubric are unchanged (D-P3-9). The judged chunk list comes from `synth_chunks`, which follows `SYNTH_CHUNK_CAP` (R28), and from `final_output`, which is the enforced text under `enforce`.

**R51.** `evals/fakes.py` gets no new fake; unit tests inject the OpenAI client.

### I. Frontend backlog

**R52.** Remove `DEFAULT_MODEL` and its two uses (Q7): delete `export const DEFAULT_MODEL = "gpt-4o"` (`frontend/lib/api.ts:7`), its import and `body.append("model", DEFAULT_MODEL)` in `frontend/hooks/useStream.ts:4,89` and `frontend/app/(shell)/chat/[id]/page.tsx:16,137`. The backend field is optional (`chat.py:523`) and ignored (`chat.py:508-515`), so no 422 can result. A test in `tests/test_chat_model_param.py` pins "request without `model` is accepted" if it does not already exist (read first; add only if missing). Verified with `npx tsc --noEmit`, `npm run lint`, `npm run build`. The brief names `lib/api.ts` only; removing just that line would fail the build (F-P3-19).

### J. Logging

**R53.** New events, metadata only (counts, kinds, durations, never query or document text): `query_understanding_started`/`_completed`/`_failed` (`entity_count`, `has_keyword`, `has_hyde`, `latency_ms`, `error_type`), `retrieval_variants` (`step_key`, `target_count`, `variant_count`), `filter_relaxed` (`step_key`, `dropped_keys`), `retrieval_merge` (`mode`, `groups`, `quota`, `selected`), `retrieval_budget_exceeded`, `grounding_checked` (the counts of R43), `grounding_repair` (`ok_after`, `error_type`), `synth_tool_json_truncated` (R30). The existing events keep their names and fields.

### K. Exit gate (G-END)

**R54.** Phase 3 is code-complete when, on the final SHA with a clean tree and dummy keys (the harness of `phase2-exit.md`): the full suite fails exactly `known_failures.txt` (14 entries today; 1492 passed at Phase 2's gate, plus the new tests); the mocked end-to-end test T28 passes; `npx tsc --noEmit`, `npm run lint`, `npm run build` pass (if P3-11 is in); and the scope checks hold against `$BASE = git merge-base HEAD origin/main`:
- `git diff $BASE -- backend/app/services/retrieval.py backend/app/services/rerankers backend/app/ingestion backend/app/tasks backend/alembic backend/evals/golden backend/evals/rubrics` is empty;
- `git diff $BASE --stat -- backend/app/agent backend/app/config.py backend/app/services/figures.py backend/evals` touches only the files listed under "Component and file structure";
- `git diff $BASE -- frontend` touches only the three files of R52 (or is empty if Q7 is no);
- `git grep -n "OpenAI(\|requests\.\|httpx\." -- backend/app/agent` has no match other than the existing `openai_client` use.
The result is recorded in `docs/evals/phase3-exit.md` with the deferred-measurement checklist below.

## Settings and defaults

All in `app/config.py`, all read at call time. Default = today.

| Setting | Type | Default | Meaning |
|---|---|---|---|
| `QUERY_REWRITE` | `off` \| `keyword` \| `multi` | `off` | `keyword`: retrieve with the keyword query. `multi`: original + keyword (+ hyde), fused |
| `QUERY_HYDE` | bool | `false` | add a hypothetical-passage variant (requires `multi`) |
| `QUERY_ENTITY_SPLIT` | `off` \| `on` | `off` | per-company targets and rewriter-derived filters |
| `QUERY_REWRITE_MAX_VARIANTS` | int 1..4 | `3` | variants per target |
| `QUERY_VARIANT_DEPTH` | int 1..10 | `10` | list depth of each variant when fusing |
| `QUERY_UNDERSTAND_TIMEOUT_S` | float | `8.0` | rewriter call deadline |
| `QUERY_MAX_CONCURRENCY` | int | `3` | concurrent retrieval calls inside one step |
| `RETRIEVAL_CALLS_MAX` | int | `8` | retrieval calls per turn, relaxations included |
| `RETRIEVAL_MERGE` | `concat` \| `quota` | `concat` | cross-group merge (R20) |
| `AGENT_TOP_K` | int 1..10 | `5` | `top_k` for retrieval steps that set none |
| `AGENT_PROMPTS` | `v1` \| `v2` | `v1` | planner and selector prompts |
| `SYNTH_PROMPT` | `v1` \| `v2` | `v1` | RAG synthesizer prompt |
| `SYNTH_CHUNK_CAP` | int 1..20 | `10` | chunks numbered for the model (and the judge) |
| `SYNTH_RETRIEVAL_JSON` | `include` \| `omit` | `include` | retrieval envelopes in "Tool Results" |
| `SYNTH_TOOL_JSON_MAX_CHARS` | int | `4000` | per-envelope cut |
| `SOURCES_MATCH_SYNTH` | bool | `false` | `sources` event carries only the numbered chunks |
| `GROUNDING_CHECKS` | `off` \| `observe` \| `enforce` | `off` | R36–R43 |
| `GROUNDING_ON_FAIL` | `annotate` \| `drop` | `annotate` | after a failed repair (enforce only) |
| `REWRITER_MODEL` | str | `gpt-6-luna` | per-step model |
| `REWRITER_REASONING_EFFORT` | str | `none` | per-step effort |
| `REWRITER_TEMPERATURE` | float \| None | `None` | not sent when unset |

Existing and unchanged: `FISCAL_FILTER` (`off`), `SYNTH_CHUNK_LABEL` (`filename`), `CHUNKER` (`v1`), `FUSION`, `FTS_MODE`, `RERANK_*`.

**Interactions to record in the measurement.** `QUERY_ENTITY_SPLIT=on` without `RETRIEVAL_MERGE=quota` splits but then concatenates and cuts, which defeats the point; the validator warns (logs) and does not refuse. `AGENT_PROMPTS=v2` with `QUERY_ENTITY_SPLIT=off` sends a comparison as one retrieval (v2 selector text) and relies on the single query. `fiscal_year` has an effect only with `FISCAL_FILTER != off` on a v2 corpus.

## Prompts (full text)

All new prompts are constants next to the v1 ones. The v1 constants are not edited. A test computes each new constant's SHA-256 and pins it; changing a prompt later changes the pin and the recorded `prompt_sha` in the config.

### `_SYSTEM_PROMPT_REWRITER` (`app/agent/query_understanding.py`)

```
You are the query-understanding step of a search engine over financial filings (10-K and 10-Q). You receive a user's question, the search text the system would use today, and the companies that have documents in this conversation. You return better search text and filters. You never answer the question.

The input has these lines:
Question: the user's question
Search text: the text that would be searched today
Companies: comma-separated tickers that have documents here, or "none"
Filing types: comma-separated form types here, or "unknown"
HyDE: yes or no

Return one JSON object with exactly these keys:
{"keyword_query": string, "hyde": string or null, "entities": [{"ticker": string or null, "fiscal_year": integer or null, "form_type": "10-K" or "10-Q" or null, "keyword_query": string}]}

Rules:
1. keyword_query: 3 to 12 words that would appear in the passage that answers the question. Use the filing's own vocabulary: line-item names and section words (for example "net sales", "provision for credit losses", "diluted earnings per share", "Item 1A risk factors"). Drop question words ("how many", "what was"), company names, tickers, years and period names, because filters handle them. Keep every word that tells one metric from another: "diluted earnings per share" must not become "earnings". Never copy more than 12 words from the question.
2. hyde: null unless the input says "HyDE: yes". When it does, write one or two sentences in the style of a 10-K or 10-Q passage that would answer the question. Use the filing's vocabulary. Do not write any digit, amount, percentage or date: use words only.
3. entities: one entry per distinct company the question asks about, in the order the question mentions them; an empty list when no company is named.
   - ticker: copy it from the Companies list; if the company is not in that list, use null. Never invent or guess a ticker.
   - fiscal_year: set it only when the question states a fiscal year explicitly ("fiscal 2025", "FY2025"). For a calendar period ("the quarter ended March 31", "full-year 2024", "in 2024") or no period, use null. Never work out a company's fiscal calendar yourself.
   - form_type: "10-K" only when the question says 10-K, annual report or "for the year"; "10-Q" only when it says 10-Q, quarterly report or "for the quarter"; otherwise null.
   - keyword_query: the keyword query for this company alone (apply rule 1, leave out the other companies).
4. When the question compares companies, give one entity per company, each with the same metric words.
5. Output the JSON object only.

Example 1
Question: What was Walmart's operating income in fiscal 2025?
Search text: What was Walmart's operating income in fiscal 2025?
Companies: WMT, AMZN
Filing types: 10-K, 10-Q
HyDE: no
{"keyword_query":"operating income consolidated statements of income","hyde":null,"entities":[{"ticker":"WMT","fiscal_year":2025,"form_type":null,"keyword_query":"operating income consolidated statements of income"}]}

Example 2
Question: Which had higher total revenue in the quarter ended March 31, 2026, Amazon or Intel?
Search text: total revenue quarter ended March 31, 2026 Amazon Intel
Companies: AMZN, INTC
Filing types: 10-Q
HyDE: no
{"keyword_query":"total net sales revenue quarter","hyde":null,"entities":[{"ticker":"AMZN","fiscal_year":null,"form_type":null,"keyword_query":"total net sales quarter"},{"ticker":"INTC","fiscal_year":null,"form_type":null,"keyword_query":"net revenue quarter"}]}

Example 3
Question: What does the filing say about supply chain disruption?
Search text: supply chain disruption
Companies: none
Filing types: unknown
HyDE: no
{"keyword_query":"supply chain disruption suppliers risk factors","hyde":null,"entities":[]}

Example 4
Question: What was Walmart's inventory balance at the end of fiscal 2025?
Search text: Walmart inventory balance fiscal 2025
Companies: WMT
Filing types: 10-K
HyDE: yes
{"keyword_query":"merchandise inventories balance sheet","hyde":"The consolidated balance sheet reports merchandise inventories at the lower of cost or net realizable value, and inventories increased compared with the prior fiscal year.","entities":[{"ticker":"WMT","fiscal_year":2025,"form_type":null,"keyword_query":"merchandise inventories balance sheet"}]}
```

Call kwargs: `{**chat_params("rewriter"), "messages": [system, user], "response_format": {"type": "json_object"}}`, nothing else.

### `_SYSTEM_PROMPT_V2` (planner, `app/agent/planner.py`)

Identical to `_SYSTEM_PROMPT` except these edits (the whole constant is stored; the text is shown here in full):

```
You are a research planner for a financial analysis assistant. Decompose the user's query into an ordered list of independent tool calls.

Available tools:
- document_retrieval: Search the user's ingested documents (filings and uploads). Input: {"query": str, "doc_ids": ["<uuid>"] (optional), "ticker": str (optional), "doc_type": "10-K"|"10-Q" (optional), "fiscal_year": int (optional), "top_k": int (optional, 1-10, default 5)}.
  - "query" is a keyword search phrase of 3-12 words in the vocabulary of the filing (line-item and section names such as "net sales", "full-time equivalent employees", "provision for credit losses"). It is not the question, not an instruction, and not a file name. Leave out company names, tickers and years: use the filter fields for them.
  - "ticker": upper-case, and only a ticker that appears in [available_documents]. Use it when the question is about one company and several companies have documents.
  - "doc_type": only when the question names the form (10-K, 10-Q, annual report, quarterly report).
  - "fiscal_year": only when the question says "fiscal" or "FY" with a year. For a calendar period such as "the quarter ended September 30, 2026" or "in 2025", leave it out. Never work out a company's fiscal calendar.
  - "top_k": leave it out, except for a question that needs several passages (a list or a breakdown): then 8.
  - "doc_ids": use it to target one specific document named in the question, as before.
- financial_data: Fetch live stock price, income statement, balance sheet, and cash flow for a single ticker. Input: {"ticker": str} (uppercase, e.g. "AAPL").
- web_search: Search the web for current news, market data, or analyst commentary. Input: {"query": str, "search_type": "news"|"general"|"financial", "max_results": int (1-10, default 5)}.
- company_comparator: Compare financial metrics side-by-side for multiple tickers. Input: {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue", "pe_ratio", "debt_to_equity"]}.
- document_finder: Fetch and ingest an SEC filing or web document into this conversation. Input: {"ticker": str, "filing_type": "10-K"|"10-Q"|"transcript"|"presentation"|"other", "year": int (optional, e.g. 2021 — omit for latest)}. Note: user_id and conversation_id are injected automatically.
- portfolio_analysis: Fetch the user's portfolio holdings and current prices. Input: {} (user_id is injected automatically — never include it). Use when the user asks about their portfolio performance or holdings.

IMPORTANT rules:
- All tools are independent data-fetchers. No tool depends on another tool's output. Do not reference other steps.
- Use the fewest steps needed to answer the query. Maximum 6 steps.
- Do NOT include financial_calculator — it does not exist.
- Do NOT use id, dependencies, or input_template fields — they do not exist in this format.
- When [has_documents: true] is in the context, include document_retrieval as the FIRST step in the plan.
- Do NOT include user_id or conversation_id in any input — they are injected automatically.
- When [available_documents: ...] lists multiple documents and the query compares two of them by name or period, issue one document_retrieval step per document, each with the matching "doc_ids": ["<uuid>"].
- When the query asks about or compares two or more companies, issue one document_retrieval step per company, each with that company's "ticker" and the same metric words in "query". Do not put two companies in one step.

Return a JSON object with a single key "steps" whose value is an ordered list of tool call objects.
Each object must have exactly two keys:
- "tool_name": one of the six tool names listed above
- "input": the structured input object for that tool

Example for "Compare Apple and Microsoft revenue and latest news":
{
  "steps": [
    {"tool_name": "company_comparator", "input": {"tickers": ["AAPL", "MSFT"], "metrics": ["revenue"]}},
    {"tool_name": "web_search", "input": {"query": "Apple Microsoft revenue comparison analyst views", "search_type": "news", "max_results": 5}}
  ]
}

Example for "How did revenue guidance change between Q2 and Q3?" with [available_documents: [{"id":"uuid-q2","filename":"apple_q2_2024.pdf",...},{"id":"uuid-q3","filename":"apple_q3_2024.pdf",...}]]:
{
  "steps": [
    {"tool_name": "document_retrieval", "input": {"query": "revenue guidance", "doc_ids": ["uuid-q2"]}},
    {"tool_name": "document_retrieval", "input": {"query": "revenue guidance", "doc_ids": ["uuid-q3"]}}
  ]
}

Example for "Which of Amazon and Walmart reported higher operating income in fiscal 2025?" with [available_documents: [{"id":"u1","filename":"AMZN_10-K.htm","ticker":"AMZN",...},{"id":"u2","filename":"WMT_10-K.htm","ticker":"WMT",...}]]:
{
  "steps": [
    {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income", "ticker": "AMZN", "fiscal_year": 2025}},
    {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income", "ticker": "WMT", "fiscal_year": 2025}}
  ]
}
```

(The v1 examples are kept verbatim; the third example is new. The v1 text "Provide a focused search phrase (50-200 chars)" is replaced by the keyword rule.)

### `_SYSTEM_PROMPT_V2` (tool selector, `app/agent/tool_selector.py`)

Identical to the v1 constant except the `document_retrieval` tool line, one rule, and two examples. Tool line:

```
- document_retrieval: Search through the user's ingested documents. Input: {"query": str, "doc_ids": ["<uuid>"] (optional), "ticker": str (optional), "doc_type": "10-K"|"10-Q" (optional), "fiscal_year": int (optional), "top_k": int (optional, 1-10, default 5)}. Use this when the user asks about content in their uploaded or ingested documents. "query" is a keyword search phrase of 3-12 words in the vocabulary of the filing (line-item and section names such as "net sales" or "full-time equivalent employees"), not the question; leave company names, tickers and years out of it. "doc_ids" targets one document named in the question from [available_documents]. "ticker" (upper-case, only a ticker listed in [available_documents]) restricts the search to one company. "doc_type" only when the question names the form. "fiscal_year" only when the question says "fiscal" or "FY" with a year; never for a calendar period; never work out a company's fiscal calendar. Leave "top_k" out.
```

The v1 sentence "If a comparison requires two targeted retrievals, do not select this tool — the query must be routed as complex." is replaced by:

```
If the question compares two or more companies, still select document_retrieval once, with the metric words in "query" and no "ticker"; the system searches each company separately.
```

New examples appended to the example list (v1 examples kept):

```
Query: "[has_documents: true]\n[available_documents: [{\"id\":\"u1\",\"filename\":\"WMT_10-K.htm\",\"ticker\":\"WMT\",...},{\"id\":\"u2\",\"filename\":\"AMZN_10-K.htm\",\"ticker\":\"AMZN\",...}]]\nWhat was Walmart's inventory balance at the end of fiscal 2025?" → {"tool_name": "document_retrieval", "input": {"query": "merchandise inventories balance sheet", "ticker": "WMT", "fiscal_year": 2025}}
Query: "[has_documents: true]\n[available_documents: [...]]\nWhich had higher operating income, Walmart or Amazon?" → {"tool_name": "document_retrieval", "input": {"query": "operating income consolidated statements of income"}}
```

### `_SYSTEM_PROMPT_RAG_V2` (`app/agent/synthesizer.py`)

```
You are a financial research assistant. Answer the user's question from the numbered document excerpts below.

Each excerpt is shown as [N] [Source: <label>] followed by its text. The label names the document; for filings it can also name the company, the form (10-K annual report or 10-Q quarterly report), the period and the section. Use the label to check that an excerpt is about the company and the period the question asks about. Do not use an excerpt about another company or period as if it answered the question.

Rules:
1. Use only the excerpts and, if present, the "Tool Results" block. No outside knowledge and no figures from memory.
2. Answer first. If an excerpt states the figure or fact asked for, put it in the first sentence with its unit and period, and cite it. Do not decline when an excerpt contains the answer.
3. Copy figures exactly as the excerpt gives them: same digits, same unit or scale word. Do not convert units or restate a table value in other units. If the unit of a table value is not visible in the excerpt, give the number as written and say the unit is not shown in the excerpt.
4. Put the citation [N] of the excerpt a statement comes from in the same sentence, for every sentence that contains a figure, a date or a comparison. A figure that no excerpt states does not belong in the answer.
5. You may add, subtract, divide or compare figures that excerpts state. Show the two figures you used, each cited, then the result. Do not combine figures of different periods or companies unless the question asks for that comparison.
6. If the excerpts hold only part of what was asked (one of two companies, one of two periods), give the part you can support, cite it, and say exactly which part is not in the retrieved excerpts. Do not compute a comparison with a missing side.
7. If no excerpt contains the answer, say that the retrieved excerpts do not contain it and name what is missing (the metric, the company, the period). Say "the retrieved excerpts", never "the document does not say". Add nothing else about it.
8. When excerpts come from more than one company or document, answer each separately under a short label, then state the comparison.
9. Do NOT provide buy, sell, or hold recommendations. If asked, state clearly that your output does not constitute financial advice and describe only what the excerpts say.
10. Tailor tone and depth to the analyst's profile when one is given. Keep the answer short: the answer, its figures and their citations, without preamble.
11. If a "Tool Results" block is present, treat it as data too: use it for facts the excerpts do not hold and name the tool as the source.
```

### `_GROUNDING_REPAIR_PROMPT` (`app/agent/grounding.py`)

```
You are revising a draft answer from a financial research assistant so that every statement is supported by the numbered excerpts.

You are given the question, the numbered excerpts, the draft, and a list of problems found by an automatic check. Return only the corrected answer text.

Rules:
1. Keep every statement that the excerpts support, with its figures exactly as written.
2. Fix each problem in one of two ways. Add the [N] citation of the excerpt that states the figure. Or, if no excerpt states the figure and it does not follow by simple arithmetic from cited figures, delete the figure and its sentence, or rewrite the sentence to say that the retrieved excerpts do not give it.
3. Do not add new facts, figures or sources. Do not use outside knowledge. Do not mention the check or this revision.
4. A citation marker [N] must name an excerpt that exists in the list.
5. If nothing is left that the excerpts support, say that the retrieved excerpts do not contain the answer and name what is missing.
```

User message of the repair call: `Question:\n{query}\n\nExcerpts:\n{the synthesizer's "Document chunks" block}\n\nDraft:\n{draft}\n\nProblems:\n{problem lines}`.

## Component and file structure

### Created
- `backend/app/agent/query_understanding.py` (R7–R12, prompt, validation, cache hook)
- `backend/app/agent/retrieval_plan.py` (targets, variants, `fuse_ranked`, `merge_groups`; pure functions)
- `backend/app/agent/grounding.py` (R34–R43)
- `backend/app/services/figures.py` (R44)
- `docs/evals/phase3-exit.md` (at P3-12)
- Tests: `tests/agent/test_query_understanding.py`, `test_retrieval_plan.py`, `test_executor_v2.py`, `test_grounding.py`, `test_synthesizer_v2.py`, `test_prompts_v2.py`, `test_agent_v2_settings.py`, `test_agent_v2_graph.py`; `tests/test_figures.py`; `tests/evals/test_run_answers_v3.py`

### Modified
- `backend/app/config.py` (settings, `STEPS`, caps, validators)
- `backend/app/agent/executor.py`, `synthesizer.py`, `planner.py`, `tool_selector.py`, `state.py`
- `backend/evals/evaluators.py`, `run_answers.py`, `check_results.py`, `common.py`
- `frontend/lib/api.ts`, `frontend/hooks/useStream.ts`, `frontend/app/(shell)/chat/[id]/page.tsx` (if Q7)
- `docs/evals/phase3-exit.md`; `CLAUDE.md` only if a command changes (none expected)

### Not modified
Router, retrieval, rerankers, ingestion, tasks, migrations, golden, rubrics, `chat.py`.

## Testing plan (mocked LLM calls only; no network, no live call, no seeding)

All LLM calls use the existing mock pattern (`_mock_openai_client`, `patch("app.agent.X.openai_client")`). The suite's conftest already blocks non-loopback connections. Retrieval is faked at `TOOL_REGISTRY["document_retrieval"]` (executor tests) or `AsyncSessionFactory`/`retrieval_service` (tool tests), as `tests/agent/test_executor.py` does.

### Default parity (R1)
- **T1.** SHA-256 of the six v1 prompt constants (router, planner, tool selector, RAG, TOOLS, LLM-only) equals the value recorded from `41d4331`.
- **T2.** With all settings default: for each node the `chat.completions.create` kwargs equal today's exact sets (`test_nodes.py:79-89` pattern: `set(kwargs) == {...}`, model, effort, cap) and no `rewriter` call happens (the mock's `await_count` for the rewriter path is 0).
- **T3.** Executor at defaults returns exactly `{"tool_results", "retrieved_chunks", "reranked_chunks", "rag_used"}` and the tool is called with the same inputs as before for a 1-step and a 3-step plan; the finder follow-up call is unchanged.
- **T4.** Synthesizer at defaults builds a user message identical to a stored fixture (text of today's message for a RAG, a tools, and a mixed case) and emits the same token events.

### Settings and steps (R4, R6)
- **T5.** `STEPS` ends with `rewriter`; `chat_params("rewriter")` returns `{"model": "gpt-6-luna", "reasoning_effort": "none", "max_completion_tokens": 400}`; temperature appears only when set; `tests/test_llm_params.py` iterates all steps. `QUERY_HYDE=True` with `QUERY_REWRITE != "multi"` raises at settings load; range checks raise; defaults load.
- **T6.** `RECORDED_SETTINGS` includes the rewriter's three settings; a test compares its step tuple with `app.config.STEPS`.

### Query understanding (R7–R12)
- **T7.** Exact kwargs of the rewriter call: `set(kwargs) == {"model","reasoning_effort","max_completion_tokens","messages","response_format"}`, `response_format == {"type": "json_object"}`, `FORBIDDEN_KWARGS` empty intersection, the user message equals the R8 template for a fixture (with and without documents, with HyDE yes and no).
- **T8.** Validation table: ticker not in the list becomes null; ticker case folded; `fiscal_year` 1850 and "2025" (string) rejected, 2025 kept; `form_type` "annual" mapped to 10-K (an alias of `normalise_doc_type`, R9.3), "annual report" and "transcript" null, "10-K" kept (amended 2026-12-24; `phase3-exit.md` deviation 4); 5 entities cut to 4; `keyword_query` over 200 characters cut at a word; hyde with a digit rejected; non-object JSON, list JSON, empty string, `null`, invalid JSON, an exception and a timeout each give the empty result and one `query_understanding_failed` WARNING, with no query text in the log record.
- **T9.** Cache hook: with a dict installed, a hit makes zero LLM calls; a miss calls once and stores; the key changes with the prompt SHA, the model, the effort, the tickers and the HyDE flag.
- **T10.** Prompt hygiene (R6c): no ≥30-character substring of any `v1.jsonl` question and none of the corpus names or tickers appears in the rewriter, planner v2, selector v2, RAG v2 or repair prompts.

### Retrieval plan (R13–R23), pure functions
- **T11.** `fuse_ranked`: two lists with a shared chunk ranks it first; ties by best rank then variant order; `k` cut; the chunk's content/metadata come from the first occurrence, `similarity_score` from the best-ranked one; empty lists; one list equals itself.
- **T12.** `merge_groups` (`quota`): G=1 equals `concat`; G=2, cap 10 gives 5+5; G=3 gives 4+3+3; a group with 2 chunks frees 3 slots to the others; duplicates by `chunk_id` and by content are skipped and the next chunk fills; output is group-major; cap 3 with G=2 gives 2+1.
- **T13.** Targets: step with `doc_ids` is never split; step with `ticker` is never split; two distinct valid tickers split; two entities with the same ticker do not; one entity gives filters only with `QUERY_ENTITY_SPLIT=on`; precedence R14; variant lists per mode (keyword, multi, hyde, de-dup, max variants); budget truncation order (`hyde`, then `original`, then targets) with every target keeping one call.
- **T14.** Executor with a fake tool and a mocked rewriter: (a) `QUERY_REWRITE=keyword` calls the tool once with the keyword query; (b) `multi` calls it with original and keyword in `asyncio.gather` and returns the fused list; (c) a split plan makes one call per entity with `ticker` set and `top_k` = `ceil(cap/G)`; (d) a target that returns nothing with an understanding filter repeats once without it, trace `filters_relaxed: true`, and the retry counts against the budget; (e) a rewriter failure leaves the original query and the trace shows `variant_kind: original`; (f) `retrieval_trace` has the R21 keys and is absent at defaults; (g) `AGENT_TOP_K=8` reaches `DocumentRetrievalInput.top_k` for a step with none and not for a step that set 3; (h) the finder follow-up goes through understanding when a flag is on.
- **T15.** Both paths: a graph test with mocked router, selector, planner, rewriter and a fake retrieval tool, for `simple` and `complex` classifications, asserts the rewriter is called once per retrieval step on each path and that the keyword query reaches the tool on each.

### Synthesizer (R28–R33)
- **T16.** Cap parity: caps 3, 10, 12: the "Document chunks" block holds exactly `cap` numbered chunks and equals `build_judge_context(chunks)`; `synth_chunks` has `min(cap, n)` entries; `retrieval_outcome` looks only at the same window.
- **T17.** `SYNTH_RETRIEVAL_JSON=omit`: the message has no `document_retrieval result:` line; a mixed plan keeps the `financial_data result:` line; the "Tool Results:" header is absent when only retrieval ran; the RAG prompt is still chosen. `SYNTH_TOOL_JSON_MAX_CHARS` 100 cuts at 100 plus `"..."` and logs `synth_tool_json_truncated`. `SOURCES_MATCH_SYNTH=true` emits `cap` chunks.
- **T18.** `SYNTH_PROMPT=v2` sends `_SYSTEM_PROMPT_RAG_V2` on the RAG path and v1 on the tools and LLM-only paths; kwargs unchanged.
- **T19.** Planner and selector v2: `AGENT_PROMPTS=v2` selects the v2 constants; kwargs sets unchanged (`{"model","reasoning_effort","messages","response_format"}` for the planner; `+ "max_completion_tokens"` for the selector); the v2 selector with a comparison returns a `document_retrieval` plan (mock output) and validates; a v2 planner output with `ticker`/`fiscal_year`/`doc_type`/`top_k` validates through `DocumentRetrievalInput`.

### Grounding (R34–R43)
- **T20.** Table-driven `check_answer` cases, each a pair (answer, chunks) with the expected report: grounded exact figure; rounded figure ("$82.4 billion" vs "82,378"); percent vs bare number; scale word in the answer, none in the chunk and the reverse; thousands separators; negative in parentheses; derived difference, ratio and percent change from two grounded operands; a derived value whose operand is ungrounded (fails); a figure only in an uncited chunk (fails); a year, a date, "10-Q", "Item 1A", "Q3", a list index and a number from the question (all excluded); `[1]` markers not parsed as numbers; marker 11 with 10 chunks (out of range); uncited claim in a bullet whose marker is in the same bullet (ok); paragraph-final marker over three sentences (uncited, per R36.3); abbreviation "U.S." not split; an abstention with no number (ok).
- **T21.** Parity with the evaluator: for the evaluator fixtures, `figures.number_matches` results equal `evaluators.number_matches`; for any key-figure fixture the answer-side `chunk_number_matches` agrees with `number_matches` when the chunk number is the key figure (same tolerance rule).
- **T22.** `observe`: the same answer, same token events, same `final_output` as `off`; the `grounding` key is present and has no answer text; a checker exception is logged and swallowed.
- **T23.** `enforce`: no token event before the check; pass emits one token event equal to `final_output`; failure triggers exactly one repair call with `set(kwargs) == {"model","reasoning_effort","messages"}`, the repair system prompt and the R42 message; repaired-ok emits the repair text; still failing applies `annotate` and `drop` as specified (including `drop` leaving nothing); a repair API error falls back to the draft plus the on-fail rule; stored `final_output` equals the concatenated emitted tokens in every branch; a tool-only answer is not buffered.
- **T24.** `looks_like_abstention` on a phrase table (diagnostic only; asserts it never changes output).

### Figures module (R44–R45)
- **T25.** `tests/test_figures.py` plus the existing `tests/evals/test_evaluators.py` unchanged and green; `figures.py` has no `app`/`evals` import (checked with `ast`).

### Eval harness (R46–R51)
- **T26.** `run_answers` writes schema 3 with every `PHASE3_SETTINGS` key and the Phase 2 keys; `check_results` accepts a v2 file and a v3 file and rejects a v3 file missing a key; a trace-bearing final state yields `retrieval_queries` with `variant_kind`; `run_retrieval.load_replay` and `run_replay` accept those entries (extra keys ignored); the summary has the R48 fields; `--rewrite-cache` loads, hits, writes and records the file SHA.
- **T27.** The external judge export is unchanged: an export built from a cap-3 state lists 3 chunks, and the rubric file's SHA-256 values equal those in `rubrics/v1.json`.

### End to end (exit gate)
- **T28.** `tests/agent/test_agent_v2_graph.py`, mocked LLMs and a fake retrieval tool, through `compiled_graph`: (a) defaults reproduce a recorded trace of node outputs; (b) all flags on with a cross-company question on the simple path yields two targets, 5+5 chunks, a RAG v2 prompt, an `observe` report, and `rag_used` true; (c) `enforce` with a draft that has one ungrounded figure ends with the repaired text emitted once.

### Manual verification (no live call)
`python -c` import of every new module in a fresh interpreter; `npx tsc --noEmit`; `npm run lint`; `npm run build`; `git diff` scope checks of R54.

## Deferred measurements (final session; none run in Phase 3)

Rules (as in `phase2-exit.md`): one SHA with a clean tree, one process per run, flags by environment variables only, no `--offline`, `check_results` on every file, a written budget approved before any live call, Arnav's "go" before each item. The final SHA contains Phases 1–3, so the Phase 3-off arm is the same SHA with defaults.

**Prerequisites from earlier phases:** M6 retrieval config chosen; the chunker adopted or not (Q16 of Phase 2) and its corpus seeded; HC (fiscal facts confirmed) done if v2 and `FISCAL_FILTER` are to be read; embedding limits read at gate B.

**Arms.** All use `run_answers --judge external` on `gpt-6-luna`, the M6 retrieval config, the adopted corpus, `--rewrite-cache` pointing to one file shared by all arms that use the rewriter, then `judge_external export`, the external judge (`rubrics/v1.json`) and `ingest --label <label>`.

| Arm | Flags (all others default) | Isolates |
|---|---|---|
| **OFF** = ANS-2 | none (Phase 3 defaults) | baseline; run twice to get the first measured answers variance (Phase 0 had one run, `baseline.md:223-229`) |
| P3-A | `GROUNDING_CHECKS=observe` | the checks' precision and recall against the judge; output must equal OFF's per question (a sanity check of R1/R41) |
| P3-B | `QUERY_REWRITE=keyword` | keyword query, one call per step, both paths; q001 rank |
| P3-C | `QUERY_REWRITE=multi` | multi-query fusion over B |
| P3-D | `QUERY_REWRITE=multi`, `QUERY_HYDE=true` | HyDE over C (optional; run last) |
| P3-E | best of B/C, plus `QUERY_ENTITY_SPLIT=on`, `RETRIEVAL_MERGE=quota` | cross-company |
| P3-F | `AGENT_PROMPTS=v2` (and `AGENT_TOP_K` 5 and 8 as a pair) | advertised filters and top_k; `fiscal_year` read only on a v2 corpus with `FISCAL_FILTER=lenient` |
| P3-G | `SYNTH_PROMPT=v2`, `SYNTH_RETRIEVAL_JSON=omit` | synthesizer context and abstention prompt |
| P3-H | `SYNTH_CHUNK_CAP` 6 / 10 / 14 (optional) | the cap |
| **ALL** | the winners of B–G, with `GROUNDING_CHECKS=observe` | the combined effect |
| **ENF** | ALL with `GROUNDING_CHECKS=enforce` | what enforcement costs and buys |

Run order: OFF ×2, P3-A, then ALL; ablations B–G only where ALL differs from OFF enough to need attribution; ENF last; D and H optional. Observe is on in every Phase 3 arm so grounding data is collected without changing outputs (the check of P3-A makes this safe). Arms B–D and E need the rewrite cache filled by the first arm that uses them, so later arms replay the same rewrites.

**What each answers file is compared on** (OFF vs the arm, per question win/loss table first, then means): figure_match, figure_recall, faithfulness_mean, false_abstention_rate, correct_abstention_rate (must not fall), per category (figure_text, figure_table, narrative, cross_company, cross_period, unanswerable), retrieval outcome counts (`retrieval_miss` vs `retrieval_hit` with `abstained` true: the split F-P3-11 could not make), classification counts per category (the split question of F-P3-14), `retrieval_calls` and embedding requests per question, latency p50/p95 with the rewriter's and the repair's share, and, for P3-A/ALL, the grounding rates against the judge's unsupported claims per question.

**Replay for rewriting.** For OFF, B and C: `run_retrieval --replay <answers.json>` re-ranks each recorded query alone, giving Hit@5 and the first gold rank per executed query. q001 is recorded explicitly: the rank of its answer chunk for the raw question (expected 38 of 50 on the full corpus; `baseline.md:108`), for the planner's or selector's own query (OFF's trace), and for the keyword query. The brief's claim that `gpt-4o-mini` found it with "full-time equivalent employees" is confirmed or dropped from these, since it is in no committed file (F-P3-01).

**Cost (unverified; re-read at gate B).** Basis: `gpt-6-luna` $0.10 / $0.50 per 1M input / output tokens and `text-embedding-3-small` $0.02 per 1M (`model-migration-smoke.md`, read 2026-12-12); the smoke run's agent cost of about $0.025 for 5 questions (`model-migration-smoke.md`, itself an estimate); `phase1-exit.md:87` estimates $0.30–0.60 for two 60-question runs including the external judge, so one OFF run is about $0.15–0.30. Phase 3 adds per run: the rewriter (about 1,000 input and 120 output tokens per call, about $0.00016, about 70–120 calls, so about $0.01–0.02); the v2 prompts (a few hundred input tokens per question, under $0.005); extra embeddings (negligible in money); `enforce` adds a second generation for the questions it repairs (at most about $0.03 per run). So an ALL or ENF arm is about $0.20–0.40 and the 14-run matrix above (OFF ×2, A, B, C, D, E, F×2, G, H×3, ALL, ENF) is about $3–5 plus the external judge, which is outside the harness and not estimated here. These figures are estimates, not measurements, and are not approved until Arnav approves the written budget.

**Embedding requests, the binding limit.** Every retrieval call is one embedding request. OFF makes about one per retrieval step; `multi` makes up to `QUERY_REWRITE_MAX_VARIANTS` per target; the split multiplies by companies. Phase 2's record notes that GitHub Models allows about 150 embedding requests a day (unverified; `phase2-exit.md:88-89`), so an arm with 3 variants over 60 questions (about 180 to 360 requests) needs a second day or the OpenAI fallback (A26). The rewrite cache does not save embeddings (rewrites are cached, queries are still embedded); a query-embedding cache for `run_answers` would, and is not specified (Q10).

**Acceptance (proposed, open as Q4).** A flag is adopted when, against OFF, over the 60 questions: figure_match does not fall; false_abstention_rate does not rise; correct_abstention_rate does not fall; faithfulness_mean does not fall by more than the OFF-vs-OFF difference of the two OFF runs (the first measure of noise); per-question wins are at least losses; no category with 12 or more questions (figure_text, figure_table, narrative) falls by more than 0.05; and the arm's goal metric rises (retrieval_miss_rate for B–E, false_abstention for G, cross_company figure_match for E). cross_company and cross_period have 8 questions each (one question moves a category by 0.125), so they are reported per question, as Phase 2's Q16 rule does. `enforce` is adopted only if faithfulness_mean rises or ungrounded figures fall without figure_match falling, and Q2 is answered yes.

## Observability

The events of R53. The LangSmith rule of Phase 1 (retrieval spans carry metadata only) is unchanged; the rewriter call is an ordinary chat call traced like the planner's, and its input is the question and a ticker list. `retrieval_trace` and `grounding` live in the graph state only.

## Risks and open questions

### Risks
- **Rewriting can hurt.** A keyword query drops words the dense leg used (question context), and an LLM can change a metric ("diluted earnings per share" to "earnings"). `multi` keeps the original as a variant for that reason; the per-question win/loss table in the measurement shows losses.
- **HyDE can pull toward the wrong passage.** The no-digits rule (R12) avoids numeric bias; it does not make the passage right. Optional, measured last.
- **A wrong filter can silently remove the answer.** R15 repeats an empty target; it does not catch a filter that returns other chunks. Only `ticker` and `form_type` filters are SQL-side on v1; `fiscal_year` has no effect on v1.
- **Latency.** One more LLM call per retrieval step before retrieval starts, plus N retrieval calls, plus an optional repair generation and, under `enforce`, no streaming. All unmeasured (F-P3-16). The timeout (8 s) and call budget (8) are placeholders.
- **Embedding request limits** can stop a run mid-way (the Phase 0 B1 window lost two attempts to network errors and exhausted credit, `baseline.md` "Runs used").
- **The figure check can be wrong both ways.** It cannot see direction ("rose" for "fell"), a right number cited from the wrong chunk when both chunks contain it, or a number built from three operands. It can flag a correct figure that appears in a chunk only after an unlisted unit conversion. The `observe` data against the judge quantifies this before `enforce` is considered.
- **Sentence and unit splitting is heuristic.** Tables rendered as text and markdown bullets are the hard cases; R35's protected-token list is a start, not a guarantee.
- **Prompt v2 may raise unsupported answers.** "Answer first" and "partial answer" push the model to say more; the guard is the figure check and the faithfulness metric. If faithfulness falls, `SYNTH_PROMPT` goes back to `v1` and nothing else changes.
- **The cross-company set is 8 questions.** One question moves a category by 0.125; a real effect can hide in noise. G-GROW (`ingestion-v2.md`) is the fix and is not part of this plan (Q11).
- **Interaction effects.** The flags are not independent (split without quota; v2 selector without split; cap with quota). The matrix reads each alone and then all together; an interaction that only shows in ALL is attributed by removing one winner at a time.
- **Answers variance is unmeasured.** Phase 0 has one answers run; the model changed since. OFF ×2 is the first measurement; without it a small gain cannot be told from noise.
- **Late discovery (D12).** No live evidence exists until the final session. Mitigations: defaults reproduce today, every change is a flag, and all checks are offline-tested.
- **Rewriter prompt contamination.** Examples must not mirror golden questions (D-P3-8, T10); a future edit that adds one would inflate results.

### Options listed, not chosen
- **Option B: no separate rewriter step.** The planner and selector prompts carry the keyword rule and the entity logic and the executor reads their output. Pros: no extra LLM call, no new step. Cons: the simple path's selector and the complex path's planner each need the same logic (two prompts to keep equal); the rewrite cannot be ablated from the prompt change (P3-B and P3-F merge); the finder follow-up and the planner's fallback paths still send raw text; multi-variant output would lengthen the planner's JSON.
- **Corrective retrieval.** If retrieval looks weak (no chunk above a calibrated floor, or the answer abstains and an unused variant exists), retry once with the other variants or a larger `top_k`. Needs a weakness detector (M5's `RERANK_FLOOR` is the only calibrated number and is reranker-specific) and a latency decision (Q12).
- **A model-based grounding judge** in the loop (an extra call per answer): rejected for cost and latency here; the deterministic check is the first step.
- **Fusing in retrieval** (`retrieve_multi` in the service, one session, one embedding batch): cheaper per turn (one DB round trip, one batched embedding request) but touches Phase 1 code; rejected for D-P3-3.
- **A query-embedding cache for `run_answers`** (like `--embed-cache`): would save embedding requests across arms; not specified (Q10).
- **A correction SSE event** instead of buffering under `enforce`: needs a frontend change.

### Open questions (not guessed; each needs a decision)
- **Q1. Rewriter as its own step or inside the planner and selector prompts?** This spec proposes a separate `rewriter` step (D-P3-2) for coverage of both paths and a clean ablation; it costs one cheap call per retrieval step and one new `STEPS` entry. Option B is above.
- **Q2. Enforce and streaming.** `enforce` withholds a RAG answer until it is checked, and a repair adds a second generation. Accept that for production, or run `enforce` only in evals and keep `observe` in production, or add a correction event (a frontend change)? Persisted text equals emitted text in all cases.
- **Q3. On failure after one repair:** `annotate` (default, shows the figures flagged), `drop` (removes the sentences), or a plain refusal? Which is acceptable to show an analyst?
- **Q4. Acceptance rule and runs per arm.** The proposed rule above uses the OFF×2 difference as noise. Fix a tolerance and a number of runs per arm (the Phase 2 Q16 analogue) before any run? Answers variance has never been measured.
- **Q5. HyDE.** Build it behind the flag (proposed) or defer it to a later phase given the risk of a wrong passage?
- **Q6. Router keyword override.** Fix the substring match (`sec` in "second", `get` in "target") in Phase 3, with a flag and a matching change of `evaluators.router_override_predicate` (a test guards the copy), or leave it? It matches 0 of 60 golden questions (F-P3-13).
- **Q7. Frontend.** The brief says remove `model: "gpt-4o"` from `frontend/lib/api.ts`; the constant is imported by `useStream.ts` and `chat/[id]/page.tsx`. Touch all three files (proposed), or leave the frontend alone?
- **Q8. Header label.** CH-9 (`SYNTH_CHUNK_LABEL` `header` vs `filename`) is optional in Phase 2's list. The v2 prompt tells the model how to read the label and the figure check cites by label; make CH-9 required on the final SHA?
- **Q9. Citation scope.** A claim sentence needs a marker in the same sentence or line (R36). If `observe` shows many paragraph-final markers, relax to the paragraph? The data decides, but who sets the threshold?
- **Q10. Embedding budget.** A query-embedding cache for `run_answers`, or a second day / the OpenAI fallback (A26) for the multi-variant arms?
- **Q11. Golden growth.** G-GROW stays out of the plan (`ingestion-v2.md` Q7). cross_company has 8 questions; is a larger set wanted before the Phase 3 decision, and which golden file is authoritative?
- **Q12. Corrective retrieval or an abstention classifier:** in Phase 3, a later phase, or never?
- **Q13. `top_k` values to measure** (proposed: 5 and 8, with the planner asked for 8 only on list or breakdown questions). Is 10 also wanted?
- **Q14. Latency budget.** The rewriter timeout (8 s), the call budget (8) and the concurrency (3) are placeholders. Is there a production latency target for a chat turn, and is a hosted-reranker cost per extra retrieval call acceptable (each variant is one rerank call when `RERANK_PROVIDER` is a vendor)?
- **Q15. Uploads without a ticker.** No ticker filter and no split apply to them. Acceptable, or should a company-name list per document (not stored today) be added in a later phase?

## Decisions 2026-12-20
Answers to Q1–Q15. Where a decision changes a requirement, the decision wins; `agent-v2-plan.md` "Spec amendments" lists each change.
- **Q1.** The rewriter is a separate step (`rewriter`, `gpt-6-luna` via `chat_params`, effort `none`, output cap 400).
- **Q2.** `GROUNDING_CHECKS` defaults to `off`. `observe` streams as today and logs and records the checks. `enforce` buffers the RAG answer and sends a `status` event ("checking sources") first. The production default is decided by measurement.
- **Q3.** After a failed repair, unverified figures are annotated inline. There is no `drop` mode.
- **Q4.** Required arms: Phase 3 off ×2 and on ×2. The on arm is `QUERY_REWRITE=multi`, `QUERY_ENTITY_SPLIT=on`, `RETRIEVAL_MERGE=quota`, `AGENT_PROMPTS=v2`, `SYNTH_PROMPT=v2`, `SYNTH_RETRIEVAL_JSON=omit`, `SOURCES_MATCH_SYNTH=true`, `GROUNDING_CHECKS=observe`. Accept if the figure_match gain > max(2×|off1−off2|, 0.03), the faithfulness drop ≤ 0.02 and false_abstention is not higher, with a per-question win/loss table. Other arms, including `enforce`, are optional and chosen at the budget gate.
- **Q5.** HyDE is deferred and not built.
- **Q6.** The router keyword override is fixed with word boundaries (listed inflections allowed), unflagged, with tests; the eval copy changes with it.
- **Q7.** `DEFAULT_MODEL` is removed from `lib/api.ts`, `useStream.ts` and `chat/[id]/page.tsx`. The frontend typecheck and build run only if `node_modules` exists, with no installs; otherwise they are deferred.
- **Q8.** CH-9 is required in the combined final-session order.
- **Q9.** Citations are required for sentences with figures or filing claims; generic sentences are exempt.
- **Q10.** The rewriter returns at most 3 rewritten queries per sub-question (`QUERY_REWRITE_MAX_VARIANTS` default 2, max 3). Answers runs may use OpenAI embeddings.
- **Q11.** Golden growth is not in Phase 3.
- **Q12.** Corrective re-retrieval is deferred; one repair pass only.
- **Q13.** The tool cap stays 10; quota splits it across companies.
- **Q14.** Phase 3 should add at most 1.5 s p95 latency in `off`/`observe`; `enforce` is reported separately. Latency is not a veto: `compare_answers` exits 0 when all clauses pass, 1 when a quality clause fails, and 3 when quality passes but the added p95 is above 1.5 s; on exit 3 adoption needs Arnav's explicit decision. `QUERY_UNDERSTAND_TIMEOUT_S` defaults to 3.0.
- **Q15.** No ticker means a single retrieval target and no quota.
- **q001 (F-P3-01, 02, 14), verified 2026-12-20 from the result files.** B0 (`answers-smoke-20261209T153213Z-409b11b.json`, planner `gpt-4o-mini`): router `complex`, planner query "full-time equivalent employees", retrieval hit, answer correct. `gpt-6-luna` smoke (`answers-smoke-20261212T184703Z-0f13299.json`): router `simple` (all 5 smoke questions), the tool selector passed the question verbatim, retrieval miss, faithful decline. Both are smoke scope (one document). The full-corpus rank of the keyword query is still unmeasured.
- **Prompt hygiene.** The v2 prompts replace "full-time equivalent employees" (30 characters of q001, which fails R6c) and "the quarter ended September 30, 2026" (36 characters of golden questions). They also replace "provision for credit losses" and "diluted earnings per share" (golden metrics) with terms that are in no golden question (`agent-v2-plan.md` Appendix C).
