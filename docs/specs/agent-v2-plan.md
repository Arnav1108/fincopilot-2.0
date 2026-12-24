# Implementation plan: Agent v2 (RAG v2 Phase 3)

- **Status:** approved 2026-12-20, with the review answers folded in (see "Ambiguities", all resolved). Nothing is implemented. The Setup commits are done; implementation runs in a new session on Arnav's "go".
- **Spec:** `docs/specs/agent-v2.md` (spec `6f9ed64`, plus the "Decisions 2026-12-20" section that Setup 1 adds; text in Appendix A). **Audit:** `docs/audits/rag-p3-agent.md` (`94a098d`). **Format and standing rules:** `docs/specs/ingestion-v2-plan.md`, `docs/specs/retrieval-v2-plan.md`. **Exit records:** `docs/evals/phase1-exit.md`, `docs/evals/phase2-exit.md` (combined final-session order).
- **Saved as** `docs/specs/agent-v2-plan.md` at Setup 4.

## Context

Phase 0 measured the agent path at Hit@5 0.558, cross_company Hit@5 0.000, false abstention 0.135 and faithfulness 0.882. q001's answer chunk ranks 38 of 50 for the raw question. Phases 1 and 2 changed retrieval and chunking. Neither changed what the agent asks retrieval for, or how the answer is checked. Phase 3 adds four things to the agent:
- a rewriter step that turns the question into 1–3 keyword queries, on both the simple and the complex path;
- per-company retrievals with a chunk quota;
- a cleaner synthesizer context and a v2 answer prompt;
- a deterministic citation and figure check (`off`/`observe`/`enforce`).

Under D12 nothing calls a live service, nothing seeds and the app is not run. Every behaviour change is a setting whose default reproduces `41d4331`. There are two unflagged exceptions: the router word-boundary fix (Q6) and the frontend `DEFAULT_MODEL` removal (Q7). All quality evidence is deferred to the final session.

**Scope of this plan.** Spec R1–R54 and T1–T28, with the changes in "Spec amendments". HyDE (R12, `QUERY_HYDE`) is not built (Q5). Corrective re-retrieval is not built (Q12). Golden growth is not in Phase 3 (Q11). `v1.jsonl`, `smoke.jsonl`, `corpus.json` and `rubrics/v1.json` stay byte-identical. **In scope:** `backend/app/agent`, `backend/app/tools` (no change expected), `backend/app/services` (`figures.py` only), `backend/app/config.py`, `backend/evals` (not `golden/`, not `rubrics/`), and three frontend files. **Must not change:** retrieval (`services/retrieval.py`, `services/rerankers/`), ingestion (`app/ingestion/`, `app/tasks/`), `app/maintenance/`, `alembic/`, `app/api/` (including `chat.py`). No migration is expected. If one becomes necessary, a ⛔ STOP is added before it is applied to any non-scratch database.

## q001 facts, verified from the result files (read-only)

| File | Models | Router | Retrieval query (node) | Outcome |
|---|---|---|---|---|
| `..\fincopilot-rag\backend\evals\results\answers-smoke-20261209T153213Z-409b11b.json` (B0, run `1edc1c90…`) | router, planner, selector `gpt-4o-mini`; synthesizer `gpt-4o` | `complex` (5 of 5 smoke questions complex) | planner: `"full-time equivalent employees"`, `doc_ids` = the Apple 10-K | `retrieval_hit`; the answer was "approximately 167,000 … [1]"; figure_match 1 |
| `C:\Users\KIIT0001\Desktop\eval-archive\answers-smoke-20261212T184703Z-0f13299.json` (luna, run `e21e1dd2…`) | all `gpt-6-luna` | `simple` (5 of 5 simple) | tool selector: the question verbatim, with `doc_ids` set | `retrieval_miss`; faithful decline; figure_match 0 |

- **Confirmed:** the brief's claims (audit F-P3-01, F-P3-02, F-P3-14).
- **Wrong in the record:** `model-migration-smoke.md:59` names the planner. The tool selector wrote the luna query. The luna selector also passed q003 and q005 verbatim, and rephrased q002 and q004 with company and year words.
- **Still unverified:** both runs are smoke scope (1 document, 103 chunks). The rank of the keyword query on the full corpus has not been measured. It is recorded in the final session (replay).
- **Not in the brief's file list:** `phase1-exit.md:91` repeats the "planner" wording (A10).

## Spec amendments (decision → requirement)

| Decision | Requirements touched | What the plan does |
|---|---|---|
| Q1 separate rewriter | D-P3-2, R4 | As specified. `rewriter` is appended to `STEPS`, runs through `chat_params("rewriter")` on `gpt-6-luna` with effort `none`, and `STEP_OUTPUT_TOKEN_CAPS["rewriter"]=400`. |
| Q2 grounding modes | D-P3-6, R41, settings | `GROUNDING_CHECKS` default stays `off`. `observe` streams as today, then checks, logs and records. `enforce` buffers the answer and first emits `{"type":"status","stage":"checking_sources","message":"Checking sources"}`. That event passes through `chat.py:270-272` unchanged, and today's UI ignores it (`useStream.ts:140` has no default case). The default is decided by measurement. |
| Q3 after a failed repair | R34, R41.4, settings | Inline annotation only: ` (unverified)` goes right after each ungrounded figure in its own sentence. `drop`, `drop_ungrounded` and `GROUNDING_ON_FAIL` are **not built**. Uncited claims are left as they are. |
| Q4 arms and acceptance | Deferred measurements, acceptance | Required arms: OFF ×2 and ON ×2 (the ON flag set is under "Deferred measurements"). The rule is below. A new offline tool, `evals/compare_answers.py` (P3-14), computes it. All other arms are optional and chosen at gate B. |
| Q5 HyDE deferred | R6, R8, R9.2, R12, R16, R19, R49, settings, prompt, T5/T7/T8/T9/T13, arm P3-D | Not built. No `QUERY_HYDE` and no `HyDE:` input line. The rewriter prompt loses rule 2 and example 4 (Appendix B). The cache key has no hyde part. |
| Q6 router override | Out of scope list, R27, F-P3-13 | **Unflagged fix.** `router.py:107-110` and the copy in `evals/evaluators.py:223` both use one compiled regex: whole words plus listed inflections (A6). Tests cover it, and the new predicate still matches 0 of the 60 `v1.jsonl` questions. |
| Q7 frontend | R52, P3-11 | All three files change. `node_modules` is **absent**, so tsc, lint and build are not run and nothing is installed. They are recorded as deferred in `phase3-exit.md`. `test_chat_model_param.py::test_no_client_model_uses_setting_without_log` already pins "no `model` field is accepted", so no test is added. |
| Q8 CH-9 required | R32; `phase2-exit.md` items 13–14 | Setup 2 moves CH-9 out of the optional item 14 into the required combined order. |
| Q9 citation scope | R36.2–3, T20 | A claim sentence is a unit that has a claim number (R37) **or** a filing-claim cue (A7). Generic sentences are exempt. The marker must be in the same sentence or line, so R36.3 stays: a marker only at the end of a paragraph does not count. |
| Q10 rewrites, embeddings | R9, R16, R19, settings, Deferred | The rewriter returns `keyword_queries` (1–3, best first), both top-level and per entity. `QUERY_REWRITE_MAX_VARIANTS` is the number of rewritten queries used per target: range 1..3, **default 2** (A1). `multi` = the original plus those rewrites. Answers runs may use OpenAI embeddings. |
| Q11 | — | Golden growth is not in this plan. |
| Q12 | R42, Options | One repair pass. Corrective re-retrieval is not built. |
| Q13 top_k | R6b, R20, R23, arm P3-F | `TOOL_MAX_TOP_K` stays 10 and `SYNTH_CHUNK_CAP` defaults to 10. Quota splits the cap across companies. No `top_k=10` arm. |
| Q14 latency | Acceptance, settings | The ON arm (observe) should add at most 1.5 s to p95 latency over OFF (A3). This is not a veto: `compare_answers` exits 3 when the quality clauses pass and the latency limit fails, and adoption then needs Arnav's explicit decision (A14). `enforce` latency is reported separately. `QUERY_UNDERSTAND_TIMEOUT_S` defaults to **3.0**, not 8.0 (A4). |
| Q15 no ticker | R13, R20, T12/T13 | A step without a usable ticker gets one target (no split). `quota` applies only when at least 2 groups exist and **every** group carries a ticker; otherwise it falls back to `concat`. Variants still apply to a single target (A5). |
| Prompt hygiene (found while planning) | R6c, D-P3-8, T10 | The spec's planner v2 and selector v2 text contains `"full-time equivalent employees"`. That is 30 characters of q001 and fails R6c. Planner v2 also contains `"the quarter ended September 30, 2026"`, 36 characters shared with golden questions. They also contain two exact golden metrics. Replacements are in Appendix C. T10 checks the rewriter, RAG v2 and repair prompts in full. For planner v2 and selector v2 it checks only the lines that are not in v1, because the v1 examples name Apple and Microsoft (A8). |

## Conventions (from `ingestion-v2-plan.md`, adapted)

- **Location.** Worktree `C:\Users\KIIT0001\Desktop\fincopilot-p2`, branch `rag/p3-query`, one sequential session. Python runs from `backend\` with `venv\Scripts\activate` (3.11). Git runs from the worktree root with relative paths. No other worktree is touched. The two q001 files are read only.
- **Scratchpad.** `$S` = the implementing session's scratchpad. It holds gate logs and `$S\netblock\`. Nothing in it is committed. If `$S\netblock\` is absent, recreate it from `retrieval-v2-plan.md` "Network block".
- **Test DB.** `$env:TEST_DATABASE_NAME="fincopilot_test_p2"` in every pytest run. Never use `fincopilot_test`.
- **One pytest process at a time.** All runs are in the foreground. No `-n`, no background pytest, no second Python process alongside one.
- **Dummy keys for every run:** `$env:OPENAI_API_KEY="sk-dummy-offline"; $env:VOYAGE_API_KEY="dummy-voyage"; $env:COHERE_API_KEY="dummy-cohere"; $env:LANGSMITH_API_KEY="lsv2-dummy-offline"; $env:LANGCHAIN_TRACING_V2="false"`. The conftest network guard is active in every pytest run. CLI runs (P3-0 recorder only) use `$env:PYTHONPATH="$S\netblock"`, which is removed afterwards. `.env` is never edited.
- **tiktoken cache** (added 2026-12-24). `$env:TIKTOKEN_CACHE_DIR="C:\Users\KIIT0001\.cache\tiktoken"` in every pytest run, with the step-end checks and gates included. `evals/common.py` loads `cl100k_base`. Its default cache, `%TEMP%\data-gym-cache`, was deleted by a Temp cleanup on 2026-12-24, and `tests/evals/test_e2e_mocked.py` then hit the network guard trying to download it. The file in that folder is the one tiktoken expects (sha256 `223921b7…b2a7`). The user set the variable with `setx`, but a running process does not see `setx`, so scripts set it themselves. Never download the file from a session. If it is missing, STOP and ask.
- **Mocks only.** Every LLM call is mocked (`patch("app.agent.<module>.openai_client")`, the `_mock_openai_client` pattern). Every new call has an exact-kwargs test: `set(kwargs) == {...}`, with model, effort and cap checked and an empty intersection with `FORBIDDEN_KWARGS`. Retrieval is faked at `TOOL_REGISTRY["document_retrieval"]`.
- **GATE procedure** (from `backend\`; `<id>` names the gate). The full suite runs as **three consecutive foreground pytest processes**, never in parallel:
  ```
  $env:TEST_DATABASE_NAME="fincopilot_test_p2"
  python -m pytest -q -rfE -p no:cacheprovider tests/evals | Tee-Object -FilePath $S\gate-<id>-a.txt
  python -m pytest -q -rfE -p no:cacheprovider tests/agent tests/tools | Tee-Object -FilePath $S\gate-<id>-b.txt
  python -m pytest -q -rfE -p no:cacheprovider tests --ignore=tests/evals --ignore=tests/agent --ignore=tests/tools | Tee-Object -FilePath $S\gate-<id>-c.txt
  $got   = Select-String -CaseSensitive -Path $S\gate-<id>-a.txt,$S\gate-<id>-b.txt,$S\gate-<id>-c.txt -Pattern '^(FAILED|ERROR) (\S+)' | % { $_.Matches[0].Groups[2].Value } | Sort-Object -Unique
  $known = Get-Content tests\known_failures.txt | ? { $_ -and $_ -notmatch '^\s*#' }
  Compare-Object @($known) @($got) | ? SideIndicator -eq '=>'
  ```
  Pass: the last command prints nothing, and no part has a collection error or a network block. `-CaseSensitive` is required. Gates run at PRE-0, P3-6b, P3-12, P3-14 and G-END.
- **known_failures.txt:** 14 entries. A step never adds a line. A new failure is fixed in the step that caused it.
- **Step-end check** (every step from P3-0 on; not a STOP), in one foreground process:
  1. the step's own test files;
  2. `tests/test_no_legacy_models.py` (always);
  3. `tests/agent` when the step touches `backend/app/agent`;
  4. `tests/evals/test_evaluators.py tests/evals/test_run_answers.py tests/evals/test_check_results.py tests/evals/test_e2e_mocked.py` when it touches `backend/evals` or `figures.py`.

  Pass means exit 0, 0 failed, 0 errors and no collection error.
- **Scope base.** Computed when the check runs: `$BASE = git merge-base HEAD origin/main` (`41d4331` today), from the local ref. No `git fetch`, because it contacts GitHub (as in `phase2-exit.md`). Use `git diff $BASE -- <paths>` and `git log --oneline $BASE..HEAD -- <paths>`.
- **Commits.** `git add <paths>`, then `git commit -m "<subject>" -m "<body: tests: N passed, K known failures (unchanged)>" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" -- <same paths>`. Never `git add -A` or `.`. Never push, merge, rebase, stash, checkout or reset.
- **Sizes.** `[~N]` is the estimated number of changed lines. Before each commit, count tracked files with `git diff --stat` and untracked new files with `(Get-Content <file>).Count`. Never use `git add -N` or `git reset`. Above 300, split at the named split point.
- **Schema versions.** `run_answers.SCHEMA_VERSION` goes from 2 to 3 in P3-13a only. `run_retrieval.SCHEMA_VERSION` stays 6.

---

## Setup (on approval; docs only)
1. Add Appendix A to `docs/specs/agent-v2.md` as "Decisions 2026-12-20", after "Open questions". The earlier text is not edited. **Commit:** `docs(spec): record Phase 3 decisions of 2026-12-20` — `docs/specs/agent-v2.md` [~70].
2. `docs/evals/phase2-exit.md`: in the combined order, add CH-9 as a required item 13a: `SYNTH_CHUNK_LABEL=header` vs `filename`, `run_answers --judge external` on `gpt-6-luna`, one run per label on the v2 corpus (CH-1), at the M6 config, about $0.15–0.30 a run. Remove CH-9 from optional item 14. Add one line: "Phase 3 items follow in `phase3-exit.md`." **Commit:** `docs(evals): make CH-9 required in the combined final-session order (Phase 3 Q8)` [~8].
3. `docs/evals/model-migration-smoke.md` gets node-name fixes only:
   - `:59` "The planner sent" → "The tool selector (router: `simple`) sent";
   - `:61` "the planner's query" → "the tool selector's query";
   - the rest of the record's reasoning is kept;
   - a dated note is appended: "**Note 2026-12-20.** Read from the result files: luna routed q001 `simple` and the tool selector passed the question verbatim. B0 (`answers-smoke-20261209T153213Z-409b11b.json`, planner `gpt-4o-mini`) routed it `complex`, and the planner sent `full-time equivalent employees`: retrieval hit, figure correct."

   Also `docs/evals/phase1-exit.md:91`: "with the planner sending the raw question" → "with the tool selector sending the raw question" (A10).

   **Commit:** `docs(evals): q001 query came from the tool selector, not the planner` — both files [~10].
4. Save this plan as `docs/specs/agent-v2-plan.md`. **Commit:** `docs(plan): RAG Phase 3 agent v2 implementation plan`.

## Pre-flight (no commit)
1. `git status --porcelain` is empty; branch `rag/p3-query`; HEAD is `6f9ed64` plus the Setup commits.
2. `Test-Path frontend\node_modules` is recorded (False today, so tsc, lint and build are deferred).
3. Self-check `$S\netblock` (three blocked cases, two loopback cases).
4. **PRE-0:** the GATE (id `base`) on the untouched tree. Expect 14 known failures and about 1492 passed.

---

## P3-0: default-parity pins (tests only; R1, T1–T4)
- **Files:** C `backend/tests/agent/fixtures/agent_v1_parity.json` (generated), C `backend/tests/agent/fixtures/_record_agent_v1.py` (recorder, kept), C `backend/tests/agent/test_agent_v1_parity.py`.
  - The recorder runs the **unmodified** nodes with mocked clients and a fake retrieval tool. It records:
    - the SHA-256 of the six v1 prompt constants (router, planner, selector, RAG, TOOLS, LLM-only);
    - each node's exact `create` kwargs;
    - the executor's returned dict for a 1-step plan, a 3-step plan and a finder follow-up;
    - the synthesizer user message and token events for a RAG, a tools and a mixed case.
  - No fixture query contains a word whose override result flips under the P3-8 regex ("target", "budget", "second", "section", "sector", "security", "forget"). A test asserts this, so P3-8 never re-records the fixture.
- **Req/Test:** R1; T1, T2 (no rewriter call: the rewriter does not exist yet, so the assertion is filled in at P3-6a), T3, T4.
- **Verify:** record first. `git diff --stat -- backend/app` is empty. Then run the new test file.
- **Commit:** `test(agent): pin v1 prompts, kwargs, executor and synthesizer output (parity fixture)` [~200 + fixture].

## P3-1: settings, rewriter step, recorded settings (R2, R4, R6, R6a, R6b; T5, T6)
- **Files:** E `backend/app/config.py`, E `backend/evals/common.py` (`RECORDED_SETTINGS` gains `REWRITER_MODEL` and `REWRITER` in the step tuple), E `backend/tests/test_llm_params.py`, C `backend/tests/agent/test_agent_v2_settings.py`.
  - Settings, with defaults equal to today:
    - query: `QUERY_REWRITE` (`off|keyword|multi`, off), `QUERY_ENTITY_SPLIT` (`off|on`), `QUERY_REWRITE_MAX_VARIANTS` (1..3, **2**), `QUERY_VARIANT_DEPTH` (1..10, 10), `QUERY_UNDERSTAND_TIMEOUT_S` (**3.0**; A4), `QUERY_MAX_CONCURRENCY` (3), `RETRIEVAL_CALLS_MAX` (8);
    - merge and prompts: `RETRIEVAL_MERGE` (`concat|quota`), `AGENT_TOP_K` (1..10, 5), `AGENT_PROMPTS` (`v1|v2`), `SYNTH_PROMPT` (`v1|v2`);
    - synthesizer context: `SYNTH_CHUNK_CAP` (1..20, 10), `SYNTH_RETRIEVAL_JSON` (`include|omit`), `SYNTH_TOOL_JSON_MAX_CHARS` (4000), `SOURCES_MATCH_SYNTH` (false);
    - grounding: `GROUNDING_CHECKS` (`off|observe|enforce`);
    - rewriter step: `REWRITER_MODEL` (`gpt-6-luna`), `REWRITER_REASONING_EFFORT` (`none`), `REWRITER_TEMPERATURE` (None).

    There is no `QUERY_HYDE` (Q5) and no `GROUNDING_ON_FAIL` (Q3).
  - Validators: the ranges above refuse at load. `QUERY_ENTITY_SPLIT=on` with `RETRIEVAL_MERGE=concat` logs a WARNING and does not refuse.
- **Tests:** `chat_params("rewriter") == {"model":"gpt-6-luna","reasoning_effort":"none","max_completion_tokens":400}`; temperature is sent only when set; the loop over all steps includes `rewriter`; every invalid range is rejected; defaults load; `RECORDED_SETTINGS`' step tuple equals `app.config.STEPS` upper-cased.
- **Commit:** `feat(config): agent v2 settings and the rewriter step (defaults reproduce today)` [~190].

## P3-2: shared figure code (R44, R45; T21, T25)
The moved block is `evaluators.py:18-158`, about 141 lines. A move counts twice in `git diff --stat`, so it is split.
### P3-2a1: copy
- **Files:** C `backend/app/services/figures.py` (`SCALE_WORDS`, `IMPLICIT_SCALES`, `YEAR_RANGE`, `IMPLICIT_SCALE_MIN_SIG_DIGITS`, `RELATIVE_TOLERANCE`, `_NUMBER_RE`, `ExtractedNumber`, `extract_numbers`, `_is_year_like`, `_implicit_scale_eligible`, `number_matches`, copied verbatim), C `backend/tests/test_figures.py` (an `ast` check that `figures.py` imports no `app.*` or `evals`; every `test_evaluators.py` extraction and matching fixture gives equal results from both modules).
- **Commit:** `refactor(figures): copy number extraction and matching into app/services/figures` [~210].
### P3-2a2: switch evaluators to the shared module
- **Files:** E `backend/evals/evaluators.py` (delete `:18-158`; module-level import and re-export of every name; safe because `app/__init__.py` and `app/services/__init__.py` are empty, 0 bytes), E `backend/tests/test_figures.py` (`evaluators.X is figures.X` for every name).
- **Verify:** `tests/evals/test_evaluators.py` is unedited and green.
- **Commit:** `refactor(evals): evaluators re-export the figure helpers from app/services/figures` [~165].
### P3-2b: chunk-side matching
- **Files:** E `backend/app/services/figures.py` (`chunk_number_matches(x, y)` for R38.1–4; `derives(x, a, b)` for R38.5), E `backend/tests/test_figures.py`.
- **Tests:** the R38 cases (% only against %; absolute values; implicit scales on both sides; tolerance; "$82.4 billion" vs "82,378"); sum, difference, ratio, percent change and ratio×100; and T21's agreement with `number_matches` when the chunk number is the key figure.
- **Commit:** `feat(figures): chunk-side scale-aware matching and one-level derived figures` [~200].

## P3-3: synthesizer context (R28–R31; T16, T17)
### P3-3a: chunk cap
- **Files:** E `backend/app/agent/synthesizer.py` (`[:settings.SYNTH_CHUNK_CAP]`), E `backend/evals/evaluators.py` (`synth_chunk_limit()` reads the setting at call time through a lazy import; `SYNTH_CHUNK_LIMIT=10` is kept as the default name; `build_judge_context` `:216` and `retrieval_outcome` `:399` use it), E `backend/evals/run_answers.py` (`synth_chunks` `:294`), C `backend/tests/agent/test_synthesizer_v2.py`.
- **Tests:** T16 for caps 3, 10 and 12. The P3-0 parity test still passes.
- **Commit:** `feat(agent): SYNTH_CHUNK_CAP shared by the synthesizer, judge context and synth_chunks` [~150].
### P3-3b: tool JSON and sources
- **Files:** E `synthesizer.py` (`SYNTH_RETRIEVAL_JSON=omit` and `SYNTH_TOOL_JSON_MAX_CHARS`; INFO `synth_tool_json_truncated` with tool, length and limit, in every mode), E `backend/app/agent/executor.py` (`sources` carries `reranked_chunks[:cap]` when `SOURCES_MATCH_SYNTH`), E `test_synthesizer_v2.py`, E `backend/tests/agent/test_executor.py`.
- **Tests:** T17. The default message is byte-identical (P3-0).
- **Commit:** `feat(agent): optional omission of retrieval JSON, configurable cut, sources match the numbered chunks` [~170].

## P3-4: query understanding (R7–R11, R49 hook, R53; T7–T10)
### P3-4a: module, prompt, validation
- **Files:** C `backend/app/agent/query_understanding.py` (`_SYSTEM_PROMPT_REWRITER` = Appendix B; `async understand(question, search_text, available_documents) -> Understanding`), C `backend/tests/agent/test_query_understanding.py`, C `backend/tests/agent/test_prompts_v2.py` (T10 hygiene, extended at P3-7, P3-9 and P3-10b).
  - The R8 message has four lines (no `HyDE:`). Kwargs: `{**chat_params("rewriter"), "messages": [...], "response_format": {"type":"json_object"}}`, with `asyncio.wait_for(QUERY_UNDERSTAND_TIMEOUT_S)`.
  - Validation is R9, amended:
    - `keyword_queries`: a list of strings; each is trimmed and cut at a word boundary at 200 characters; empties and lower-cased duplicates are dropped; at most 3 are kept; the order is kept.
    - Entities: at most 4. A ticker must be in `available_documents`. `fiscal_year` must be in 1990..2100. `form_type` goes through `normalise_doc_type`. Each entity's `keyword_queries` is validated as above.
  - On failure (R10), the result is empty and a WARNING `query_understanding_failed` is logged with `error_type` only.
  - Events: `query_understanding_started`, `_completed` (`entity_count`, `keyword_count`, `latency_ms`) and `_failed`.
- **Tests:**
  - T7: exact kwargs; the user message for fixtures with and without documents.
  - T8 table: ticker not in the list; ticker case; `fiscal_year` 1850 and the string "2025"; `form_type` "annual"; 5 entities → 4; 4 keyword queries → 3; duplicates and empties dropped; a query over 200 characters cut at a word; non-object, list, `""`, `null`, invalid JSON, an exception and a timeout each give the empty result and one WARNING with no query text.
  - T10 for the rewriter prompt.
  - R11: the message has no summary, no recent messages and no chunk.
- **Commit:** `feat(agent): rewriter step returns up to three keyword queries and entity filters` [~290]. Split point: the T8 table into P3-4a2.
### P3-4b: cache hook
- **Files:** E `query_understanding.py` (module-level `_cache: MutableMapping | None = None`; key `sha256(question \x1f search_text \x1f tickers \x1f prompt_sha \x1f REWRITER_MODEL \x1f effort)`), E `test_query_understanding.py`.
- **Tests:** T9 (a hit makes 0 calls; a miss makes 1 call and stores; the key changes with each component).
- **Commit:** `feat(agent): injectable rewrite cache for reproducible evals` [~90].

## P3-5: retrieval plan, pure functions (R13, R14, R16, R18–R20, R23; T11–T13)
### P3-5a: fusion and merge
- **Files:** C `backend/app/agent/retrieval_plan.py` (`fuse_ranked(lists, k)` with RRF constant 60, tie-breaks by best rank then variant order, first-occurrence content, best-rank score; `merge_groups(groups, cap, mode)`), C `backend/tests/agent/test_retrieval_plan.py`.
  - `quota` runs only when G ≥ 2 and every group has a ticker (Q15); otherwise it behaves exactly as `concat`.
- **Tests:** T11; T12 (G=1 equals concat; 5+5; 4+3+3; freed slots; dedup by `chunk_id` and by content; group-major order; cap 3 → 2+1), plus Q15 cases: two `doc_ids` groups without a ticker → concat, and one ticker group plus one without → concat.
- **Commit:** `feat(agent): reciprocal-rank fusion and per-company quota merge (pure)` [~240]. Split point: `merge_groups` and T12 into P3-5a2.
### P3-5b: targets, variants, budget
- **Files:** E `retrieval_plan.py` (`build_targets(step_input, understanding, flags)`, `variants(target, mode, max_rewrites)`, `apply_budget(targets, calls_max)`), E `test_retrieval_plan.py`.
  - Targets follow R13 and R14. A filter from the rewriter applies only with split on, and a step without a usable ticker stays one target (Q15).
  - Variants:
    - `keyword` uses the first rewrite only, or the original when there is no rewrite (A2);
    - `multi` uses `[original, rewrite_1 … rewrite_MAX]`, de-duplicated;
    - `off` with split uses `[entity rewrite_1 or original]`.
  - Budget order: drop the last rewrites first, then the original where a rewrite remains, then the variants of the lowest-priority targets. Every target keeps one call. A split group's `k` is `min(10, ceil(cap/G))`.
- **Tests:** T13 (all cases; no hyde); budget truncation with 4 entities × 3 variants and `RETRIEVAL_CALLS_MAX=8`.
- **Commit:** `feat(agent): retrieval targets, query variants and the call budget (pure)` [~260]. Split point: `apply_budget` and its tests into P3-5b2.

## P3-6: executor integration (R7, R15, R17, R19–R23, R43 trace key, R53; T2-rewriter, T3, T14, T15)
### P3-6a: plan steps
- **Files:** E `backend/app/agent/executor.py`, E `backend/app/agent/state.py` (optional `retrieval_trace: list[dict]`, `grounding: dict`), C `backend/tests/agent/test_executor_v2.py`, E `test_agent_v1_parity.py` (T2: the rewriter mock's `await_count == 0` at defaults).
  - With every `QUERY_*`/merge/top_k flag at its default, the code path is today's code (an early branch) and is byte-checked by P3-0.
  - Otherwise, each retrieval step runs understand → targets → variants → concurrent tool calls (`asyncio.Semaphore(QUERY_MAX_CONCURRENCY)`; steps stay sequential) → fuse → groups → `merge_groups`.
  - `retrieved_chunks` = every chunk, deduplicated. `reranked_chunks` = the merged list. `AGENT_TOP_K` applies when the step has no `top_k`.
  - `retrieval_trace` (R21 keys) is present only when a flag differs from its default.
  - Events: `retrieval_variants`, `retrieval_merge`, `retrieval_budget_exceeded`.
- **Tests:** T14 (a), (b), (c), (e), (f), (g); T3 still passes.
- **Commit:** `feat(agent): executor runs rewritten, fused, per-company retrieval behind flags` [~290]. Split point: trace and events into P3-6a2.
### P3-6b: relaxation, finder, both paths
- **Files:** E `executor.py` (R15 relax-once without understanding filters, `filters_relaxed`, counted in the budget, `filter_relaxed` event; R22 the finder follow-up goes through the same function), E `test_executor_v2.py`, C `backend/tests/agent/test_agent_v2_graph.py` (T15: simple and complex paths through `compiled_graph` with mocked nodes; the rewriter is called once per retrieval step and the keyword query reaches the tool).
- **Tests:** T14 (d), (h); T15.
- **Verify:** step-end check, then the **GATE** (id `P6`).
- **Commit:** `feat(agent): filter relaxation and the finder follow-up go through query understanding` [~220].

## P3-7: planner and selector v2 prompts (R24–R26; T19, T10)
- **Files:** E `backend/app/agent/planner.py`, `tool_selector.py` (`_SYSTEM_PROMPT_V2` constants, chosen by `AGENT_PROMPTS` at call time; the text is the spec's with the Appendix C replacements), E `test_prompts_v2.py` (SHA pins; T10 on the lines not in v1), E `backend/tests/agent/test_planner.py`, `test_tool_selector.py`.
- **Tests:** T19 (kwargs sets unchanged; v2 output with `ticker`/`fiscal_year`/`doc_type`/`top_k` validates; the comparison selector case).
- **Commit:** `feat(agent): v2 planner and selector prompts advertise filters and keyword queries (AGENT_PROMPTS)` [~200].

## P3-8: router override word boundaries (Q6; unflagged)
- **Files:** E `backend/app/agent/router.py` (one module-level compiled regex, A6), E `backend/evals/evaluators.py` (`router_override_predicate`: the same regex, still a copy), E `backend/tests/evals/test_run_answers.py` (`CRAFTED_QUERIES` gains "What was the budget target for the second quarter?", "sector security filing", "fetching the filings" and "Download the 10-Ks"; the existing parity test at `:89,:104` proves the two copies agree), E `backend/tests/agent/test_nodes.py` (or a new `test_router_override.py`).
- **Tests:** "target", "budget", "forget", "second", "section", "sector" and "security" do not trigger; the listed inflections do; the predicate over `v1.jsonl` matches 0 of 60; the router prompt SHA is unchanged (T1).
- **Commit:** `fix(router): keyword override matches whole words, not substrings` [~120].

## P3-9: RAG prompt v2 (R32, R33; T18, T10)
- **Files:** E `synthesizer.py` (`_SYSTEM_PROMPT_RAG_V2`, spec text, on the RAG path only when `SYNTH_PROMPT=v2`), E `test_synthesizer_v2.py`, `test_prompts_v2.py`.
- **Tests:** T18; SHA pin; T10.
- **Commit:** `feat(agent): v2 RAG prompt answers first and names missing evidence (SYNTH_PROMPT)` [~110].

## P3-10: grounding module, pure (R34–R40 amended by Q3 and Q9; T20, T24)
### P3-10a: units, citations, exclusions
- **Files:** C `backend/app/agent/grounding.py` (cleaning, unit split with protected tokens, `[N]` location and blanking, out-of-range, claim numbers with the R37 exclusions, the Q9 claim-sentence rule with the A7 cue list, `looks_like_abstention`), C `backend/tests/agent/test_grounding.py`.
- **Tests:** the T20 citation and exclusion rows; a generic sentence is exempt; a filing-claim sentence without a number and without a marker is uncited; T24.
- **Commit:** `feat(agent): grounding units, citation and claim rules (pure)` [~280]. Split point: the R37 claim-number exclusions and their rows into P3-10a2.
### P3-10b: figures, report, inline annotation, repair prompt
- **Files:** E `grounding.py` (`check_answer` → `GroundingReport` (R39), figure grounding through `figures.chunk_number_matches` and `derives`, `annotate_inline(answer, report)` (Q3), `_GROUNDING_REPAIR_PROMPT`), E `test_grounding.py`, `test_prompts_v2.py`.
- **Tests:** the T20 figure rows (grounded, rounded, %, scale both ways, separators, parentheses, derived, ungrounded operand, figure only in an uncited chunk); `annotate_inline` marks each ungrounded figure once, in its own unit, and leaves uncited claims alone; the report holds no chunk text; T10 for the repair prompt.
- **Commit:** `feat(agent): figure grounding, report and inline annotation (pure)` [~270]. Split point: `annotate_inline` and the repair prompt into P3-10b2.

## P3-11: observe (R41 observe, R43 grounding, R53; T22)
- **Files:** E `synthesizer.py` (after streaming, when `observe` is on, chunks exist and the RAG prompt was used: `check_answer`, `grounding` state with no answer text, INFO `grounding_checked`; a checker exception is logged and swallowed), E `test_synthesizer_v2.py`.
- **Tests:** T22, with a recording queue: identical tokens and `final_output` vs `off`.
- **Commit:** `feat(agent): GROUNDING_CHECKS=observe records citation and figure checks` [~130].

## P3-12: enforce (R40.3, R41, R42, Q2, Q3, Q12; T23)
- **Files:** E `synthesizer.py` (RAG path only):
  1. emit the `status` event (Q2) once;
  2. collect the streamed draft without emitting tokens, then check it;
  3. if it passes, emit it as one `token`;
  4. otherwise make one repair call (`chat_params("synthesizer")` + `messages` only; the R42 user message and problem lines) and check again;
  5. if it still fails, or the repair errors, apply `annotate_inline` to the last text;
  6. emit exactly the stored `final_output`; `grounding` gets `draft_ok`, `repaired`, `annotated` and `repair_error`; event `grounding_repair`.

  Also E `test_synthesizer_v2.py`.
- **Tests:** T23, adapted: no token before the check; the status event comes first; repair kwargs `{"model","reasoning_effort","messages"}`; repaired-ok; still failing → inline annotation; repair error → draft plus annotation; persisted == emitted in every branch; a tool-only answer is not buffered and emits no status event.
- **Verify:** step-end check, then the **GATE** (id `P12`).
- **Commit:** `feat(agent): GROUNDING_CHECKS=enforce buffers, repairs once and annotates unverified figures inline` [~250]. Split point: the repair call and its branches into P3-12b (P3-12a: buffering, status event, pass path, annotate-on-fail).

## P3-13: eval harness (R46–R51; T26, T27)
### P3-13a: schema 3
- **Files:** E `backend/evals/common.py` (`PHASE3_SETTINGS`), E `run_answers.py` (`SCHEMA_VERSION=3`; config records `PHASE3_SETTINGS`, `CHUNKER_SETTINGS` and the rewriter's three settings), E `check_results.py` (`3: ("judge", *PHASE3_SETTINGS, *CHUNKER_SETTINGS)`), E `tests/evals/test_run_answers.py`, `test_check_results.py` (`:408` becomes 3), `test_judge_external.py` (T27).
- **Tests:** v2 and v3 files are accepted; a v3 file missing a key is rejected; T27 (a cap-3 export lists 3 chunks; the rubric SHAs are unchanged).
- **Commit:** `feat(evals): answers schema 3 records Phase 2 and Phase 3 flags` [~200].
### P3-13b: trace replay and summary fields
- **Files:** E `run_answers.py` (`retrieval_queries` reads `final["retrieval_trace"]`; per example `grounding` and `retrieval_calls`; summary `classification_counts`, `uncited_claim_rate`, `ungrounded_figure_rate`, `out_of_range_rate`, `repair_rate`, `abstained_heuristic_rate`, `retrieval_calls_mean/max`, `filters_relaxed_count`, `understanding_failed_count`, `latency_ms_p50/p95`), E `backend/tests/evals/test_run_retrieval.py` (`load_replay`/`run_replay` ignore the extra keys), E `test_run_answers.py`.
- **Commit:** `feat(evals): record executed retrieval queries and grounding rates per answers run` [~220].
### P3-13c: `--rewrite-cache`
- **Files:** E `run_answers.py` (load, install `query_understanding._cache`, write after the run, record the PATH's SHA-256 in the config), E `test_run_answers.py`.
- **Commit:** `feat(evals): run_answers --rewrite-cache` [~120].

## P3-14: compare tool (Q4, Q14; not in the spec's file list)
- **Files:** C `backend/evals/compare_answers.py`, C `backend/tests/evals/test_compare_answers.py`.
  - Inputs are 2 OFF and 2 ON answers files of schema 3.
  - It refuses (exit 2) when files have errors, different question sets, or a different SHA, or when flags differ within an arm. It also refuses when any recorded setting that is **not** a Phase 3 setting differs **between** OFF and ON: `SYNTH_CHUNK_LABEL`, `CHUNKER` and the other `CHUNKER_SETTINGS`, the retrieval flags of `RECORDED_SETTINGS`, the models and efforts, the manifest SHA and the embedding host. That check is what makes OFF vs ON a valid comparison.
  - It prints the per-question win/loss table (figure_match, faithfulness, abstention) and the Q4 rule with each clause's numbers.
  - It prints the added p95 latency (Q14, A3) and the grounding rates.
  - Exit codes (A14):
    - 0: every quality clause passes and added p95 ≤ 1.5 s;
    - 1: a quality clause fails, whatever the latency;
    - 3: the quality clauses pass but added p95 > 1.5 s. It prints "adoption needs an explicit decision";
    - 2: refused input.
- **Tests:** synthetic files cover pass (0), each quality clause failing alone (1), a quality fail together with a latency fail (1), a latency fail alone (3), the noise term winning over 0.03, mismatched flags and an errored file (2).
- **Verify:** step-end check, then the **GATE** (id `P14`).
- **Commit:** `feat(evals): compare_answers applies the Phase 3 adoption rule (offline)` [~260]. Split point: the refusal checks and their tests into P3-14b.

## P3-15: frontend `DEFAULT_MODEL` removal (Q7, R52)
- **Files:** E `frontend/lib/api.ts` (delete `:7`), E `frontend/hooks/useStream.ts` (`:4` import becomes `{ API_BASE }`; delete `:89`), E `frontend/app/(shell)/chat/[id]/page.tsx` (`:16` import becomes `{ API_BASE }`; delete `:137`).
- **Verify:** `git grep -n "DEFAULT_MODEL" -- frontend` is empty; `git grep -n "API_BASE" -- frontend/hooks/useStream.ts "frontend/app/(shell)/chat/[id]/page.tsx"` still shows a use besides the import. `Test-Path frontend\node_modules` is False today, so `npx tsc --noEmit`, `npm run lint` and `npm run build` are **not run** and are recorded as deferred. No install. If `node_modules` exists at run time, run all three.
- **Commit:** `chore(frontend): stop sending the ignored model field` [~8].

## P3-16: end to end and docs
### P3-16a: T28
- **Files:** E `backend/tests/agent/test_agent_v2_graph.py`:
  - (a) defaults reproduce the P3-0 trace;
  - (b) all flags on, a cross-company question on the simple path → 2 targets, 5+5, RAG v2, an observe report, `rag_used`;
  - (c) enforce, with one ungrounded figure → the repaired text emitted once.
- **Commit:** `test(agent): mocked end-to-end graph for agent v2 flags` [~200].
### P3-16b: docs
- **Files:** E `README.md`, E `docs/ARCHITECTURE.md` (the rewriter step, flags and defaults, grounding modes, the status event), E `.env.example` (root; the new settings commented out with their defaults).
- **Verify:** `git diff --stat` shows docs only.
- **Commit:** `docs: describe agent v2 flags, the rewriter step and grounding modes` [~150].

### ⛔ STOP G-END: code exit gate (R54)
1. **Gate 1:** the GATE (id `END`), three parts: exactly the 14 known failures, no collection error, no network block.
2. **Gate 2:** `tests/agent/test_agent_v2_graph.py` (T28), `tests/agent/test_agent_v1_parity.py` (R1) and `tests/evals/test_e2e_mocked.py` pass.
3. **Gate 3:** a fresh-interpreter import of every new module: `python -c "import app.agent.query_understanding, app.agent.retrieval_plan, app.agent.grounding, app.services.figures, evals.compare_answers"`.
4. **Frontend:** the three-file diff only. tsc, lint and build are run if `node_modules` exists; otherwise "deferred (no node_modules; no install)".
5. **Scope checks** (`$BASE` computed now, local ref):
   - `git diff $BASE -- backend/app/services/retrieval.py backend/app/services/rerankers backend/app/ingestion backend/app/tasks backend/app/maintenance backend/app/api backend/alembic backend/evals/golden backend/evals/rubrics` is empty;
   - `git log --oneline $BASE..HEAD -- <the same paths>` lists no commit;
   - `git diff $BASE --name-only -- backend/app backend/evals` lists only the files of this plan;
   - `git diff $BASE -- backend/app/tools` is empty (in scope, no change planned);
   - `git diff $BASE --name-only -- frontend` lists exactly the three files;
   - `git grep -n "OpenAI(\|requests\.\|httpx\." -- backend/app/agent` shows only the existing `openai_client` use;
   - no file under `backend/alembic/versions` is new (no migration).
6. Record every command, count and result. Wait for approval.

### P3-17: `phase3-exit.md` (after G-END approval)
- **Files:** C `docs/evals/phase3-exit.md` (gate table in `phase2-exit.md`'s format; deferred frontend checks; the deferred checklist below; the Q4/Q14 rule with exit codes 0/1/3; the q001 facts; a **Backlog** entry: `frontend/components/chat/AgentStatus.tsx` and `useStream.ts` ignore the enforce-mode `status` event (`checking_sources`), so the UI shows nothing while the answer is checked; showing it is a later frontend change), E `docs/evals/phase2-exit.md` (one pointer line).
- **Commit:** `docs(evals): record Phase 3 code exit gate and deferred measurements` [~170].

---

## Deferred measurements checklist (final session; none run in Phase 3)

The session rules of `phase2-exit.md` apply. Phase 3 items run after its combined items 1–14, which include CH-9, now required. The final SHA contains Phases 1–3, so OFF is the same SHA with Phase 3 defaults. All arms use the following, on the same embedding endpoint:
- `run_answers --judge external`, `gpt-6-luna`;
- the M6 retrieval config, the adopted corpus, and the `SYNTH_CHUNK_LABEL` that **CH-9 (item 13a) adopts**. It is `filename` by necessity if the adopted corpus is v1, because v1 chunks have NULL headers. The arms therefore run after CH-9;
- then `judge_external export`, the external judge, and `ingest --label`.

Answers runs may use OpenAI embeddings (Q10, about 150 GitHub Models requests a day is not enough for ON). OFF and ON must use the same embedding host; `compare_answers` refuses a mixed pair.

**Required (4 runs).**
| Arm | Flags | Runs |
|---|---|---|
| OFF | Phase 3 defaults. OFF1 may be ANS-2 itself only if ANS-2 matches ON on every non-Phase-3 setting, including the label CH-9 adopts; `compare_answers` enforces this (A13) | ×2 |
| ON | `QUERY_REWRITE=multi` (original + up to 2 rewrites), `QUERY_ENTITY_SPLIT=on`, `RETRIEVAL_MERGE=quota`, `AGENT_PROMPTS=v2`, `SYNTH_PROMPT=v2`, `SYNTH_RETRIEVAL_JSON=omit`, `SOURCES_MATCH_SYNTH=true`, `GROUNDING_CHECKS=observe`; `AGENT_TOP_K`, `SYNTH_CHUNK_CAP` and `QUERY_REWRITE_MAX_VARIANTS` at their defaults (A9) | ×2, each with its own `--rewrite-cache` file (A11) |

Order: OFF1, OFF2, ON1, ON2, back to back. q001 is recorded from replay: the rank of its gold chunk for the raw question, the selector's query and each rewrite.

**Acceptance rule (Q4 + Q14), computed by `evals/compare_answers.py`.** Quality clauses, using the means of the two runs per arm over answerable questions; all must hold:
- figure_match(ON) − figure_match(OFF) > max(2 × |OFF1 − OFF2|, 0.03);
- faithfulness_mean(OFF) − faithfulness_mean(ON) ≤ 0.02;
- false_abstention_rate(ON) ≤ false_abstention_rate(OFF).

Latency (Q14, A3) is not a veto. The tool exits 0 when every quality clause passes and the added p95 is ≤ 1.5 s, and 1 when a quality clause fails. It exits 3 when quality passes but the added p95 is > 1.5 s, and adoption then needs Arnav's explicit decision.

The per-question win/loss table is printed for every run pair and is not gated. Per-category results, correct_abstention, the grounding rates against the judge, retrieval_calls and embedding requests are reported, not gated. If the rule fails, every Phase 3 flag stays at its default.

**Cost of the required arms (unverified; re-read at gate B).** Basis: `gpt-6-luna` costs $0.10 / $0.50 per 1M input / output tokens, and one OFF run costs about $0.15–0.30 (`phase1-exit.md:87`).
- One ON run adds about $0.02–0.03: the rewriter is about 1,000 input and 200 output tokens per call over 70–120 calls; the v2 prompts add under $0.005; OpenAI query embeddings for about 200–400 requests cost under $0.001.
- An ON run is therefore about $0.17–0.33.
- **The four required runs cost about $0.65–1.25.** If ANS-2 serves as OFF1, about $0.50–0.95 of that is new spend.
- The external judge runs outside the harness and is not estimated.
- Required CH-9 (Phase 2 item) is 2 runs at about $0.30–0.60 and is counted in Phase 2's total.

**Optional (chosen at gate B; none mandatory):** P3-A observe-only sanity check (output equals OFF); P3-B `keyword`; P3-C `multi`; P3-E split + quota alone; P3-F `AGENT_PROMPTS=v2` with `AGENT_TOP_K` 5 and 8; P3-G synthesizer v2 + omit; P3-H `SYNTH_CHUNK_CAP` 6/10/14; **ENF** = ON with `GROUNDING_CHECKS=enforce`, a separate optional arm whose latency is reported, not gated. Each costs about $0.15–0.33 a run.

---

## Traceability

### Decisions → step
| Q | Step | Q | Step |
|---|---|---|---|
| Q1 | P3-1, P3-4a | Q9 | P3-10a |
| Q2 | P3-1, P3-11, P3-12 | Q10 | P3-1, P3-4a, P3-5b, deferred |
| Q3 | P3-10b, P3-12 | Q11 | excluded; G-END golden diff |
| Q4 | P3-14, deferred | Q12 | P3-12 (one repair), nothing built |
| Q5 | excluded; P3-1 (no setting), P3-4a (prompt) | Q13 | P3-1, P3-5a |
| Q6 | P3-8 | Q14 | P3-13b (latency fields), P3-14 |
| Q7 | P3-15 | Q15 | P3-5a, P3-5b |
| Q8 | Setup 2 | q001 facts | Setup 1, Setup 3 |

### Requirements → step
| Req | Step | Req | Step | Req | Step |
|---|---|---|---|---|---|
| R1 | P3-0, all, G-END | R19 | P3-5b, P3-6a | R37–R39 | P3-10a/b |
| R2 | P3-1 (all settings read in-function) | R20 | P3-5a, P3-6a | R40 | P3-9 (1), P3-6 (2), P3-12 (3) |
| R3 | G-END scope | R21 | P3-6a | R41 | P3-11, P3-12 |
| R4 | P3-1 | R22 | P3-6b | R42 | P3-12 |
| R5 | replaced by this plan's order | R23 | P3-5b, P3-6a | R43 | P3-6a, P3-11, P3-12 |
| R6, R6a, R6b | P3-1 | R24–R26 | P3-7 | R44, R45 | P3-2a1, P3-2a2 (+P3-2b) |
| R6c | P3-4a, P3-7, P3-9, P3-10b | R27 | P3-8 (amended Q6), P3-13b | R46 | P3-13a |
| R7–R11 | P3-4a | R28 | P3-3a | R47, R48 | P3-13b |
| R12 | excluded (Q5) | R29–R31 | P3-3b | R49 | P3-4b, P3-13c |
| R13, R14 | P3-5b | R32 | P3-9, Setup 2 | R50 | P3-13a |
| R15 | P3-6b | R33 | P3-9 | R51 | all (no new fake), G-END |
| R16 | P3-5b | R34–R36 | P3-10a/b | R52 | P3-15 |
| R17 | P3-6a | | | R53 | P3-3b, P3-4a, P3-6a/b, P3-11, P3-12 |
| R18 | P3-5a | | | R54 | G-END, P3-17 |

Requirements with no step and no exclusion: **none**.

### Spec tests → step
| Test | Step | Test | Step |
|---|---|---|---|
| T1–T4 | P3-0 (T2 rewriter count at P3-6a) | T16, T17 | P3-3a, P3-3b |
| T5, T6 | P3-1 | T18 | P3-9 |
| T7, T8 | P3-4a | T19 | P3-7 |
| T9 | P3-4b | T20 | P3-10a, P3-10b |
| T10 | P3-4a, P3-7, P3-9, P3-10b | T21 | P3-2b |
| T11, T12 | P3-5a | T22 | P3-11 |
| T13 | P3-5b | T23 | P3-12 |
| T14 | P3-6a (a,b,c,e,f,g), P3-6b (d,h) | T24 | P3-10a |
| T15 | P3-6b | T25 | P3-2a1, P3-2a2 |
| | | T26 | P3-13a/b/c |
| | | T27 | P3-13a |
| | | T28 | P3-16a |

Tests not in the spec: router override (P3-8, Q6); `compare_answers` (P3-14, Q4/Q14); the status event and inline annotation (P3-12, Q2/Q3); the Q15 merge cases (P3-5a); the keyword-query list validation (P3-4a, Q10).

---

## Ambiguities (all resolved at review, 2026-12-20)
Accepted as written: A1, A2, A3, A5, A6, A7, A8, A11, A12, A13. Changed at review: A4 (timeout 3.0), A10 (phase1-exit.md also fixed), A14 (latency is not a veto). Confirmed: A9.
- **A1. `QUERY_REWRITE_MAX_VARIANTS` meaning.** Default: the number of *rewritten* queries used per target (1..3, default 2); `multi` adds the original on top, so a target makes up to 3 calls by default and 4 at most. The alternative is that it counts the original too.
- **A2. `keyword` mode with several rewrites.** Default: the first rewrite only, so `keyword` stays one call per target. That keeps P3-B a clean "query form" ablation.
- **A3. Added p95 (Q14).** Default: the p95 of the pooled latencies of ON1+ON2 minus the p95 of OFF1+OFF2, over all examples. Per-run p95s are printed too. Whether it gates is A14.
- **A4. Rewriter timeout vs the 1.5 s budget.** Decided: `QUERY_UNDERSTAND_TIMEOUT_S` defaults to 3.0 (the spec's 8.0 is replaced). A timeout falls back to the original query (R10).
- **A5. Q15 "single retrieval".** Default: a single *target* (no split, no quota). `multi` variants still apply to it. The alternative is exactly one call.
- **A6. Router regex (Q6).** `\b(fetch(es|ed|ing)?|get(s|ting)?|download(s|ed|ing)?|retriev(e|es|ed|ing)|pull(s|ed|ing)?)\b` and `\b(10-?ks?|annual reports?|earnings transcripts?|sec|edgar|filings?)\b`, case-insensitive. A test pins the crafted cases.
- **A7. Filing-claim cue (Q9).** Default: case-insensitive `\b(10-K|10-Q|annual report|quarterly report|filing|according to|reported|disclosed|states?|risk factors?|Item \d+[A-C]?)\b`. A unit that `looks_like_abstention` is exempt from the citation rule only. This uses the phrase list inside the checker, not as a control of the output (R40).
- **A8. Prompt hygiene.** Default: Appendix C's replacements. "net sales" and "operating income" are kept as generic vocabulary (under 30 characters). T10 checks v2 planner and selector additions only.
- **A9. ON flag set.** Confirmed: the table above, with `QUERY_REWRITE=multi`.
- **A10. `phase1-exit.md:91`** has the same "planner" wording. Decided: fixed in the Setup 3 commit.
- **A11. Rewrite cache across ON runs.** Default: ON1 and ON2 use separate caches, so the run-to-run difference includes the rewriter. Optional arms reuse ON1's cache.
- **A12. Status event timing (Q2).** Default: emitted once, when buffering starts. A repair does not emit a second one.
- **A13. OFF1 = ANS-2.** Allowed only if ANS-2 matches ON on every non-Phase-3 recorded setting. ANS-2 is item 13 and runs before CH-9 (13a), so its label may differ; if it does, there are 4 new runs.
- **A14. Is Q14 a gate or a report?** Decided: latency is not a veto. `compare_answers` exits 0 when every clause passes, 1 when a quality clause fails, and 3 when quality passes but added p95 > 1.5 s. On exit 3, adoption needs Arnav's explicit decision.

---

## Appendix A: "Decisions 2026-12-20" (added to `docs/specs/agent-v2.md` at Setup 1)

> ## Decisions 2026-12-20
> Answers to Q1–Q15. Where a decision changes a requirement, the decision wins; `agent-v2-plan.md` "Spec amendments" lists each change.
> - **Q1.** The rewriter is a separate step (`rewriter`, `gpt-6-luna` via `chat_params`, effort `none`, output cap 400).
> - **Q2.** `GROUNDING_CHECKS` defaults to `off`. `observe` streams as today and logs and records the checks. `enforce` buffers the RAG answer and sends a `status` event ("checking sources") first. The production default is decided by measurement.
> - **Q3.** After a failed repair, unverified figures are annotated inline. There is no `drop` mode.
> - **Q4.** Required arms: Phase 3 off ×2 and on ×2. The on arm is `QUERY_REWRITE=multi`, `QUERY_ENTITY_SPLIT=on`, `RETRIEVAL_MERGE=quota`, `AGENT_PROMPTS=v2`, `SYNTH_PROMPT=v2`, `SYNTH_RETRIEVAL_JSON=omit`, `SOURCES_MATCH_SYNTH=true`, `GROUNDING_CHECKS=observe`. Accept if the figure_match gain > max(2×|off1−off2|, 0.03), the faithfulness drop ≤ 0.02 and false_abstention is not higher, with a per-question win/loss table. Other arms, including `enforce`, are optional and chosen at the budget gate.
> - **Q5.** HyDE is deferred and not built.
> - **Q6.** The router keyword override is fixed with word boundaries (listed inflections allowed), unflagged, with tests; the eval copy changes with it.
> - **Q7.** `DEFAULT_MODEL` is removed from `lib/api.ts`, `useStream.ts` and `chat/[id]/page.tsx`. The frontend typecheck and build run only if `node_modules` exists, with no installs; otherwise they are deferred.
> - **Q8.** CH-9 is required in the combined final-session order.
> - **Q9.** Citations are required for sentences with figures or filing claims; generic sentences are exempt.
> - **Q10.** The rewriter returns at most 3 rewritten queries per sub-question (`QUERY_REWRITE_MAX_VARIANTS` default 2, max 3). Answers runs may use OpenAI embeddings.
> - **Q11.** Golden growth is not in Phase 3.
> - **Q12.** Corrective re-retrieval is deferred; one repair pass only.
> - **Q13.** The tool cap stays 10; quota splits it across companies.
> - **Q14.** Phase 3 should add at most 1.5 s p95 latency in `off`/`observe`; `enforce` is reported separately. Latency is not a veto: `compare_answers` exits 0 when all clauses pass, 1 when a quality clause fails, and 3 when quality passes but the added p95 is above 1.5 s; on exit 3 adoption needs Arnav's explicit decision. `QUERY_UNDERSTAND_TIMEOUT_S` defaults to 3.0.
> - **Q15.** No ticker means a single retrieval target and no quota.
> - **q001 (F-P3-01, 02, 14), verified 2026-12-20 from the result files.** B0 (`answers-smoke-20261209T153213Z-409b11b.json`, planner `gpt-4o-mini`): router `complex`, planner query "full-time equivalent employees", retrieval hit, answer correct. `gpt-6-luna` smoke (`answers-smoke-20261212T184703Z-0f13299.json`): router `simple` (all 5 smoke questions), the tool selector passed the question verbatim, retrieval miss, faithful decline. Both are smoke scope (one document). The full-corpus rank of the keyword query is still unmeasured.
> - **Prompt hygiene.** The v2 prompts replace "full-time equivalent employees" (30 characters of q001, which fails R6c) and "the quarter ended September 30, 2026" (36 characters of golden questions). They also replace "provision for credit losses" and "diluted earnings per share" (golden metrics) with terms that are in no golden question (`agent-v2-plan.md` Appendix C).

## Appendix B: `_SYSTEM_PROMPT_REWRITER` as built (Q5, Q10; full text)
This is the spec's text without HyDE, with list outputs and the hygiene replacements. P3-4a stores it verbatim and pins it by SHA. It was checked on 2026-12-20: no 30-character window is shared with any `v1.jsonl` question (the longest common substring is 22 characters, " total revenue in the "), and it names no corpus company or ticker.
```
You are the query-understanding step of a search engine over financial filings (10-K and 10-Q). You receive a user's question, the search text the system would use today, and the companies that have documents in this conversation. You return better search text and filters. You never answer the question.

The input has these lines:
Question: the user's question
Search text: the text that would be searched today
Companies: comma-separated tickers that have documents here, or "none"
Filing types: comma-separated form types here, or "unknown"

Return one JSON object with exactly these keys:
{"keyword_queries": [string], "entities": [{"ticker": string or null, "fiscal_year": integer or null, "form_type": "10-K" or "10-Q" or null, "keyword_queries": [string]}]}

Rules:
1. keyword_queries: one to three search phrases, best first. Each is 3 to 12 words that would appear in the passage that answers the question. Use the filing's own vocabulary: line-item names and section words (for example "net sales", "goodwill impairment", "Item 1A risk factors"). Drop question words ("how many", "what was"), company names, tickers, years and period names, because filters handle them. Keep every word that tells one metric from another: "research and development expense" must not become "expense". Never copy more than 12 words from the question. Give a second or third phrase only when the filing could word the item differently (for example "merchandise inventories" and "inventories, net"); do not repeat a phrase with small changes.
2. entities: one entry per distinct company the question asks about, in the order the question mentions them; an empty list when no company is named.
   - ticker: copy it from the Companies list; if the company is not in that list, use null. Never invent or guess a ticker.
   - fiscal_year: set it only when the question states a fiscal year explicitly ("fiscal 2025", "FY2025"). For a calendar period ("the quarter ended March 31", "full-year 2024", "in 2024") or no period, use null. Never work out a company's fiscal calendar yourself.
   - form_type: "10-K" only when the question says 10-K, annual report or "for the year"; "10-Q" only when it says 10-Q, quarterly report or "for the quarter"; otherwise null.
   - keyword_queries: one to three phrases for this company alone (apply rule 1, leave out the other companies).
3. When the question compares companies, give one entity per company, each with the same metric words.
4. Output the JSON object only.

Example 1
Question: What was Walmart's operating income in fiscal 2025?
Search text: What was Walmart's operating income in fiscal 2025?
Companies: WMT, AMZN
Filing types: 10-K, 10-Q
{"keyword_queries":["operating income consolidated statements of income"],"entities":[{"ticker":"WMT","fiscal_year":2025,"form_type":null,"keyword_queries":["operating income consolidated statements of income"]}]}

Example 2
Question: Which had higher total revenue in the quarter ended March 31, 2026, Amazon or Intel?
Search text: total revenue quarter ended March 31, 2026 Amazon Intel
Companies: AMZN, INTC
Filing types: 10-Q
{"keyword_queries":["total net sales revenue quarter"],"entities":[{"ticker":"AMZN","fiscal_year":null,"form_type":null,"keyword_queries":["total net sales quarter"]},{"ticker":"INTC","fiscal_year":null,"form_type":null,"keyword_queries":["net revenue quarter"]}]}

Example 3
Question: What does the filing say about supply chain disruption?
Search text: supply chain disruption
Companies: none
Filing types: unknown
{"keyword_queries":["supply chain disruption suppliers risk factors","dependence on suppliers"],"entities":[]}
```

## Appendix C: hygiene replacements in the spec's v2 prompt text
| Prompt | Spec text | Built text |
|---|---|---|
| planner v2 `query` rule | `"net sales", "full-time equivalent employees", "provision for credit losses"` | `"net sales", "research and development expense", "goodwill impairment"` |
| selector v2 tool line | `"net sales" or "full-time equivalent employees"` | `"net sales" or "research and development expense"` |
| planner v2 `fiscal_year` rule | `"the quarter ended September 30, 2026"` (36 characters shared with golden MSFT and cross-company questions) | `"the quarter ended March 31, 2026"` |
| rewriter rule 1 | `"provision for credit losses", "diluted earnings per share"` and `"diluted earnings per share" must not become "earnings"` | as in Appendix B |

**Mechanical R6c check (2026-12-20, read-only script).** It covered every 30-character window, case-insensitive, of:
- the rewriter (Appendix B), RAG v2 and repair prompts (spec text verbatim);
- the planner v2 and selector v2 lines that are not in v1, with these replacements applied.

Each window was compared with all 60 `v1.jsonl` questions, and the texts were searched for the corpus names and tickers (AAPL, MSFT, NVDA, JPM, XOM; Apple, Microsoft, NVIDIA, JPMorgan, Chase, Exxon/ExxonMobil). The result: no hit. The longest shared substrings are 22, 14, 12, 21 and 26 characters (rewriter, RAG v2, repair, planner v2 new lines, selector v2 new lines).
