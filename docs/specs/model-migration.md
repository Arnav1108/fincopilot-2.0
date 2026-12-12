# Spec: Chat-model migration (gpt-4o / gpt-4o-mini → gpt-6-luna)

Status: **draft for review**. No code has been written. No API call has been made.
Branch: `fix/model-migration` (worktree `C:\Users\KIIT0001\Desktop\fincopilot-mig`).
Written: 2026-12-12.

## Goal
OpenAI shuts down `gpt-4o` and `gpt-4o-mini` on **2027-01-14**. Before that date, move every chat-completion call in `backend/app` and `backend/evals` to `gpt-6-luna`. Each step gets its own model and reasoning effort, and any of them can be changed with env vars alone. Production must keep working through the switch and after it.

## Background

### Deprecation (source: OpenAI docs, read 2026-12-12)
`https://developers.openai.com/api/docs/deprecations`, "Upcoming deprecations" table, verbatim:
- "**Jan 14, 2027** | GPT-4o (`gpt-4o-2024-08-06`, `gpt-4o-2024-11-20`) | Deprecated | `gpt-6-luna` | Oct 14, 2026"
- "**Jan 14, 2027** | GPT-4o mini (`gpt-4o-mini-2024-07-18`) | Deprecated | `gpt-6-luna` | Oct 14, 2026"

### Two facts from the repo that shape this spec
1. **The client chooses the synthesizer model, not the server.** `synthesizer.py:190` runs `model = state.get("model") or settings.SYNTHESIZER_MODEL`. `state["model"]` comes from the `model` form field of `POST /api/v1/conversations/{id}/stream` (`chat.py:224`). That field defaults to `"gpt-4o"` (`chat.py:512`), and the frontend always sends `"gpt-4o"` (`frontend/lib/api.ts:7` `DEFAULT_MODEL`, used at `frontend/hooks/useStream.ts:89` and `frontend/app/(shell)/chat/[id]/page.tsx:137`). So `SYNTHESIZER_MODEL` is never read in production today. Changing only the backend env would leave the synthesizer on `gpt-4o`, and it would break on Jan 14. Any client can also choose any model, which is a cost-abuse hole. Requirement 2 (env-only swap) cannot be met without changing this. See R6.
2. **No function calling and no LangChain model wrapper.** The repo never passes `tools=` to OpenAI. The tool selector returns JSON (`response_format={"type": "json_object"}`) and the executor runs the tools. Every call goes through the raw `openai` SDK (`chat.completions.create`). `langchain-core`/`langgraph` are used only for the graph and `RunnableConfig`; there is no `ChatOpenAI` and no `langchain-openai` dependency. The function-calling restriction and the LangChain parameter mapping therefore do not apply today (details in §API compatibility).

## Scope

### In scope
- Every chat-completion call in `backend/app` and `backend/evals` (inventory below), including the steps the brief does not name: chart extraction, conversation summary, title generation and memory extraction.
- A model and reasoning-effort setting for each step in `app/config.py`.
- Request parameters that are valid for `gpt-6-luna` on Chat Completions.
- The server, not the client, decides the synthesizer model (R6).
- Mocked tests that assert the exact kwargs each step sends.
- A test-database name override so this worktree's pytest is isolated.
- Rollback and Railway deploy documentation (in this spec).

### Out of scope
- Embeddings: `text-embedding-3-small` stays (`retrieval.py:76,319`, `ingestion.py:278`, `evals/common.py:175`).
- Moving to the Responses API.
- Moving from JSON mode to strict `json_schema` Structured Outputs (follow-up; see A4).
- Frontend changes. They are not needed once the backend ignores the client's `model` field (R6). Removing `DEFAULT_MODEL` from the frontend is a follow-up (A2).
- Any prompt changes.
- The root-level `tests/` and `requirements.txt` (a stale duplicate tree, not under `backend/`). They are not touched (A12).

## Inventory

Command run: `git grep -nE "gpt-4o|gpt-4o-mini|ChatOpenAI|AsyncOpenAI|OpenAI\(|model=|text-embedding" -- backend/app backend/evals`, plus a second grep for `max_tokens|temperature|response_format|reasoning_effort|tools=|langchain|chat.completions`. `ChatOpenAI`: **0 hits**. `tools=` passed to OpenAI: **0 hits**. FastAPI `response_model=` hits are not model calls and are left out.

### Chat-completion call sites (production, `backend/app`)

| # | Step | Call site | Model source today | Params sent today |
|---|------|-----------|--------------------|-------------------|
| 1 | Router | `app/agent/router.py:114-122` | `settings.ROUTER_MODEL` (`config.py:23`, `gpt-4o-mini`) | `max_tokens=10`, `temperature=0` |
| 2 | Planner | `app/agent/planner.py:102-110` | `settings.PLANNER_MODEL` (`config.py:24`, `gpt-4o-mini`) | `response_format=json_object`, `temperature=0` |
| 3 | Tool selector | `app/agent/tool_selector.py:87-96` | `settings.TOOL_SELECTOR_MODEL` (`config.py:25`, `gpt-4o-mini`) | `response_format=json_object`, `temperature=0`, `max_tokens=300` |
| 4 | Synthesizer (streamed answer) | `app/agent/synthesizer.py:233-241` | `state["model"]` → client form field (`chat.py:512`, `"gpt-4o"`); fallback `settings.SYNTHESIZER_MODEL` (`config.py:27`, `gpt-4o`) at `synthesizer.py:190` | `stream=True`, `temperature=0.2` |
| 5 | Chart extraction | `app/agent/synthesizer.py:131-139` (`_extract_chart_data`, called at `:264`) | same `model` as #4 | `response_format=json_object`, `temperature=0.0` |
| 6 | Conversation summary | `app/agent/state.py:151-157` (`regenerate_summary`; client built at `chat.py:414`) | `settings.SUMMARY_MODEL` (`config.py:28`, `gpt-4o-mini`) | none |
| 7 | Title generation | `app/services/title_generator.py:26-35` (called at `chat.py:491`) | **hard-coded `"gpt-4o-mini"`** (`:28`) | `max_tokens=30`, `temperature=0.3` |
| 8 | Memory extraction (Celery, sync client) | `app/tasks/memory_extraction.py:76-84` | `settings.MEMORY_EXTRACTION_MODEL` (`config.py:29`, `gpt-4o-mini`) | `max_tokens=300` |

### Chat-completion call sites (evals, `backend/evals`)

| # | Step | Call site | Model source today | Params sent today |
|---|------|-----------|--------------------|-------------------|
| 9 | Judges: faithfulness + abstention (one `_judge` helper) | `evals/evaluators.py:270-275`; callers at `:309`, `:334` | `DEFAULT_JUDGE_MODEL = "gpt-4o"` (`evaluators.py:206`) → `--judge-model` (`run_answers.py:805`) | `temperature=0`, `response_format=json_object` |
| 10 | Agent under eval | `evals/run_answers.py:326` puts `model=ctx.model` into the agent state | `DEFAULT_MODEL = "gpt-4o"` (`run_answers.py:45`) → `--model` (`:804`) | through #1–#5 |

### Other model references
- `app/config.py:26` `EVALUATOR_MODEL = "gpt-4o-mini"`: **dead**. It has no reader; the evaluator node was removed (`docs/audits/agent-pipeline-audit.md:7`). See A7.
- `app/schemas/chat.py:11` `ChatRequest.model = Field("gpt-4o")`: **dead**. `ChatRequest` has no importer in `backend/app`. See A8.
- `app/api/v1/chat.py:521`: docstring says `default "gpt-4o"`.
- `app/agent/state.py:73` `AgentState.model: str`. The key stays.
- `evals/common.py:179-186` `RECORDED_SETTINGS` and `evals/check_results.py:28-31` `CONFIG_KEYS` list `ROUTER_MODEL`, `PLANNER_MODEL`, `TOOL_SELECTOR_MODEL`, `SYNTHESIZER_MODEL`.
- `run_answers.py:804-805`: help text says `default gpt-4o`.
- OpenAI clients: `app/services/openai_client.py:10` (shared async client for #1–#5 and #9), `chat.py:414` (#6), `title_generator.py:26` (#7), `memory_extraction.py:76` (#8, sync).
- Frontend (reference only, not changed): `frontend/lib/api.ts:7`, `frontend/hooks/useStream.ts:89`, `frontend/app/(shell)/chat/[id]/page.tsx:137`.

### Tests that pin today's models or params (will need updating)
- `tests/agent/test_state.py:219`: asserts summary `model == "gpt-4o-mini"`.
- `tests/evals/test_evaluators.py:294-295`: asserts judge `temperature == 0`.
- `tests/evals/test_run_answers.py:412,537`: finds router calls by `kwargs.get("max_tokens") == 10`.
- `tests/evals/test_run_answers.py:729`: asserts CLI defaults `("gpt-4o", "gpt-4o", 2)`.
- `tests/agent/test_synthesizer_chart.py:91-150`: passes `"gpt-4o"` explicitly. It keeps passing because the model is an argument, but it should be updated for clarity.
- `"model": "gpt-4o"` in state fixtures (`test_graph.py:116`, `test_state.py:100-104`, `test_synthesizer.py:21`, `test_synthesizer_chart.py:19`, `test_agent_stream.py:98,127,253,277`, `tests/evals/test_common.py:426-436`, `test_check_results.py:20`, `test_run_answers.py:126,152,316`): these are opaque strings and are not sent to OpenAI. Leave them unless a test asserts the value is sent.

## API compatibility (OpenAI docs only, read 2026-12-12, no API calls)

Pages read (all from `developers.openai.com`, all HTTP 200):
- Model page: `/api/docs/models/gpt-6-luna` (full page, verbatim)
- Pricing: `/api/docs/pricing`
- Deprecations: `/api/docs/deprecations` (first ~58% verbatim; gpt-4o rows were in the verbatim part)
- Chat Completions create reference: `/api/reference/resources/chat/subresources/completions/methods/create` (first ~54% verbatim)
- Reasoning guide: `/api/docs/guides/reasoning` (first ~52% verbatim)
- Structured outputs guide: `/api/docs/guides/structured-outputs` (first ~26% verbatim)
- Function calling guide: `/api/docs/guides/function-calling` (first ~47% verbatim)
- Model page: `/api/docs/models/gpt-5.4-mini` (rollback candidate)

Parts of the long pages came back as fetch-tool summaries and not verbatim text. Nothing below relies on a summary. Where the verbatim text did not settle a question, this section says so.

| Topic | Finding for `gpt-6-luna` | Source (verbatim) | Decision in this spec |
|---|---|---|---|
| Endpoint | Chat Completions **Supported**; Responses Supported; Batch Supported | model page, Endpoints table | Stay on Chat Completions. |
| `reasoning_effort` values | `none`, `low`, `medium` (default), `high`, `xhigh`, `max`. **`minimal` is not listed.** | model page: "`reasoning.effort` supports `none`, `low`, `medium` (default), `high`, `xhigh`, and `max`." Reasoning guide: "GPT-6 Luna also default[s] to `medium`" | Always send `reasoning_effort` explicitly. Omitting it means `medium`, which adds latency and reasoning tokens to every call. |
| Function calling on Chat Completions | Only with effort `none` | model page: "Chat Completions supports function calling only with `reasoning_effort` set to `none`." | No step sends `tools=` today. Router, planner and tool selector use `none` anyway (as briefed). Any future `tools=` call on Chat Completions must use `none`. |
| `temperature` / `top_p` / `logprobs` | **Not stated.** The model page doesn't mention them; the create reference documents temperature generically ("between 0 and 2"); the verbatim reasoning-guide text has no list of unsupported parameters | n/a | **Stop sending `temperature` on every call** (A3). Nothing in the docs confirms it is accepted, and a 400 would break every step. The cost is lost temperature-0 determinism. |
| `max_tokens` vs `max_completion_tokens` | `max_tokens` is deprecated. `max_completion_tokens` **includes reasoning tokens** | create reference: "This value is now deprecated in favor of `max_completion_tokens`" and is "not compatible with [o-series models]"; `max_completion_tokens` is "An upper bound … including visible output tokens and [reasoning tokens]." Not stated for gpt-6-luna specifically | Rename to `max_completion_tokens` and keep the same values (10/300/30/300). They are safe only at effort `none`. See R4 for the guard. |
| JSON mode `response_format={"type":"json_object"}` | **Not stated for gpt-6-luna.** Create reference still documents it ("enables the older JSON mode"). Model page lists `structured_outputs` as supported | create reference: "Note that the model will not generate JSON without a system or user message instructing it to do so." | Keep `json_object` (A4). Every JSON-mode prompt already says "JSON" (planner `:36`, tool selector `:48`, chart prompt `:92-94`, judges, memory extraction). This is the top item to confirm in the live smoke run. |
| Strict `json_schema` | Model page lists `structured_outputs`; guide examples use `gpt-6.3-astra` | structured-outputs guide: "We recommend always using Structured Outputs instead of JSON mode when possible." | Out of scope (follow-up). |
| Streaming | Supported feature | model page, Supported features: `streaming` | Synthesizer keeps `stream=True`. With effort `none` there is no pre-token reasoning delay. |
| `system` role | Generic: "With o1 models and newer, `developer` messages replace the previous `system` messages." Not said to be rejected | create reference | Keep `system` (A5). |
| `n` | "Newer models reject an explicit `n`, even `n=1`." | create reference | No call sends `n`. Tests assert it stays absent. |
| Penalties, `seed`, `stop`, `logit_bias` | Not stated for gpt-6-luna | — | None are sent today, and none will be. |
| LangChain parameter mapping | **Not applicable.** No `ChatOpenAI` or `langchain-openai` in the repo (see Background). The LangChain docs are not OpenAI docs and were not read | — | If `ChatOpenAI` is ever added, recheck how it maps `reasoning_effort` and `max_tokens` then (A10). |
| SDK | Installed `openai` 3.66.0 (`venv/Lib/site-packages`) has `reasoning_effort` (type allows `none` … `max`) and `max_completion_tokens` on `chat.completions.create`. `pyproject.toml:26` only pins `openai>=1.0.0` | `openai/types/shared/reasoning_effort.py` | Raise the floor to `openai>=3.66,<4` so Railway can't resolve an SDK without these kwargs (A9). |

### Price (both pages read 2026-12-12)
- Model page, "Text tokens": input **$0.10**, cached input **$0.01**, cache writes $0.125, output **$0.50** per 1M. Batch/Flex are 50% of Standard. Prompts over 272K input tokens cost 2× input and 1.5× output.
- Pricing page, Standard row `| gpt-6-luna | $0.10 | $0.50 | $0.01 |`; long context $0.20 / $0.75 / $0.02; Batch and Flex $0.05 / $0.25 / $0.005; Fast $0.20 / $1.00 / $0.02. No last-updated date on the page.
- **Result: no conflict on 2026-12-12.** The Standard short-context prices match. The pricing page's long-context row matches the model page's 2×/1.5× rule, and its Batch row matches "50% of Standard". The model page shows cache writes ($0.125) and the pricing row as read does not; that is the only difference. **I could not reproduce the conflict described in the brief** (A1).
- Rollback model `gpt-5.4-mini`: $0.75 input, $0.075 cached, $4.50 output on both pages. That is 7.5× input and 9× output compared with gpt-6-luna.

## Detailed requirements

### R1. Settings (`app/config.py`)
Add or modify these fields. They are read from env vars of the same name (pydantic-settings, case-insensitive, `.env` fallback):

| Setting | Default | Effort setting | Default effort |
|---|---|---|---|
| `ROUTER_MODEL` | `gpt-6-luna` | `ROUTER_REASONING_EFFORT` | `none` |
| `PLANNER_MODEL` | `gpt-6-luna` | `PLANNER_REASONING_EFFORT` | `none` |
| `TOOL_SELECTOR_MODEL` | `gpt-6-luna` | `TOOL_SELECTOR_REASONING_EFFORT` | `none` |
| `SYNTHESIZER_MODEL` | `gpt-6-luna` | `SYNTHESIZER_REASONING_EFFORT` | **`none`** (recommended; open question, see R2) |
| `JUDGE_MODEL` | `gpt-6-luna` | `JUDGE_REASONING_EFFORT` | `none` (A6) |
| `SUMMARY_MODEL` | `gpt-6-luna` | `SUMMARY_REASONING_EFFORT` | `none` |
| `MEMORY_EXTRACTION_MODEL` | `gpt-6-luna` | `MEMORY_EXTRACTION_REASONING_EFFORT` | `none` |
| `TITLE_MODEL` (new; replaces the hard-coded string) | `gpt-6-luna` | `TITLE_REASONING_EFFORT` | `none` |

- The brief named the first five. The last three are added because they are chat-model uses too (inventory #6–#8), and leaving any of them on `gpt-4o-mini` breaks on Jan 14. See A7.
- Chart extraction (#5) uses `SYNTHESIZER_MODEL` and `SYNTHESIZER_REASONING_EFFORT`. It gets no setting of its own (A7).
- Each effort setting accepts `none | minimal | low | medium | high | xhigh | max` (the SDK's `ReasoningEffort` literal) **or the empty string**. Empty means "do not send `reasoning_effort`". That lets a pinned non-reasoning model (e.g. `gpt-4o-mini` before Jan 14) be configured without a 400. Any other value fails at startup (pydantic validation), so a typo can't reach production.
- No check that a model supports a given effort (luna has no `minimal`; gpt-5.4-mini has no `max`). The docs keep that per model, and hard-coding it would break the env-only swap. The deploy checklist covers it.
- `JUDGE_MODEL` lives in `app/config.py` because evals already import `settings` from there.

### R2. Synthesizer effort: recommendation `none`
- **For `none`:**
  1. The answer is streamed. Reasoning happens before the first visible token, so any effort above `none` adds time-to-first-token on every chat message.
  2. The RAG Phase 0 baseline (`docs/evals/baseline.md`) was recorded on non-reasoning `gpt-4o`. `none` is the closest match, so the model swap is the only variable when results are compared.
  3. Chart extraction shares this effort, and it is a simple extraction task.
  4. `low` would also lose the function-calling option on Chat Completions if `tools=` is ever added here.
- **For `low`:** better multi-chunk synthesis and arithmetic across figures, at small token cost (reasoning tokens bill as output, $0.50/1M).
- **Plan:** launch at `none`. Trying `low` later needs no code change: set `SYNTHESIZER_REASONING_EFFORT=low` and run a full `run_answers` comparison (a separate approval and cost).

### R3. One helper builds the model kwargs
- Add `app/services/llm_params.py` with `chat_params(step: str) -> dict`. For a step in `{"router","planner","tool_selector","synthesizer","judge","summary","memory_extraction","title"}` it returns `{"model": <settings.X_MODEL>, "reasoning_effort": <settings.X_REASONING_EFFORT>}`, and leaves out `reasoning_effort` when that setting is empty. An unknown step raises `KeyError`.
- It reads `settings` on every call, not at import, so tests can monkeypatch it.
- Every call site in the inventory spreads `**chat_params(<step>)` and keeps its other kwargs (`messages`, `response_format`, `stream`, `max_completion_tokens`).
- The judge (`evaluators._judge`) keeps its `model=` argument so `--judge-model` still overrides the model. Its effort comes from `JUDGE_REASONING_EFFORT`.

### R4. Request parameters per call site

| Call site | Remove | Rename | Keep | Add |
|---|---|---|---|---|
| Router | `temperature` | `max_tokens=10` → `max_completion_tokens=10` | messages | `chat_params("router")` |
| Planner | `temperature` | — | `response_format=json_object` | `chat_params("planner")` |
| Tool selector | `temperature` | `max_tokens=300` → `max_completion_tokens=300` | `response_format=json_object` | `chat_params("tool_selector")` |
| Synthesizer | `temperature` | — | `stream=True` | `chat_params("synthesizer")`, minus `model` if R6 option (b) is chosen |
| Chart extraction | `temperature` | — | `response_format=json_object` | effort from `chat_params("synthesizer")`; model as passed in |
| Summary | — | — | — | `chat_params("summary")` |
| Title | `temperature` | `max_tokens=30` → `max_completion_tokens=30` | — | `chat_params("title")` |
| Memory extraction | — | `max_tokens=300` → `max_completion_tokens=300` | — | `chat_params("memory_extraction")` |
| Judges | `temperature` | — | `response_format=json_object` | `model` (arg), `reasoning_effort` from settings |

- **Token-cap guard:** `max_completion_tokens` includes reasoning tokens. A step with a cap (router 10, tool selector 300, title 30, memory 300) whose effort is set above `none` could spend the whole budget on reasoning and return empty content. Router fallback behaviour on empty output is unchanged (`router_unknown_classification`), and the tool selector's `json.loads("{}")` path is unchanged. The spec makes no code change for this. It is documented in the rollback and deploy sections, and A11 asks whether to add a startup warning.
- After the change, no call in `backend/app` or `backend/evals` sends `temperature`, `top_p`, `max_tokens`, `n`, `seed` or `stop`. A test enforces this (R7.4).

### R5. Evals
- `run_answers.DEFAULT_MODEL` is replaced by `settings.SYNTHESIZER_MODEL`, and `evaluators.DEFAULT_JUDGE_MODEL` by `settings.JUDGE_MODEL`. Both are resolved when the arguments are parsed, so env vars change the defaults. Help text shows the resolved values.
- `--model` still sets `state["model"]` for the agent under eval. **Interaction with R6:** under option (a), `state["model"]` is ignored by the synthesizer. `--model` then needs a new meaning, or the eval sets `SYNTHESIZER_MODEL` instead (A2).
- `evals/common.py` `RECORDED_SETTINGS` adds the new `*_REASONING_EFFORT` settings, `JUDGE_MODEL`, `SUMMARY_MODEL`, `MEMORY_EXTRACTION_MODEL` and `TITLE_MODEL`. `check_results.CONFIG_KEYS` is **not** extended, so result files written before this change still validate (A13).
- `evals/seed_corpus.py:234` `FORBIDDEN_DB_NAMES` also refuses the overridden test DB name from R8. Otherwise `seed` could write into the database that pytest drops.

### R6. The server chooses the synthesizer model
Today the client picks the model (see Background). Options:
- **(a) Recommended:** `stream_chat` keeps accepting the `model` form field, so frontend bundles already deployed keep working with no 422, but ignores it. `initial_state["model"]` is set to `settings.SYNTHESIZER_MODEL`. When the client sends a value that differs, log `client_model_ignored` at debug. Update the docstring at `chat.py:521`.
- (b) Allowlist: accept the client value only if it is in a configured list. That adds a setting and leaves a second source of truth.
- (c) Remove the form field. Old frontend bundles would still send it; FastAPI ignores extra form fields, so this is safe too, but the frontend should then stop sending it.
- Under (a) the synthesizer reads `settings.SYNTHESIZER_MODEL` directly, and `state["model"]` is kept only for logging and trace metadata. The `state.get("model") or …` fallback at `synthesizer.py:190` is removed. A2 decides between this and keeping `state["model"]` as the eval override.

### R7. Mocked tests (no network)
All tests patch the client's `chat.completions.create` (`AsyncMock` for async clients, `MagicMock` for the Celery sync client). Any test that would reach the network fails. New file `tests/test_model_params.py`, plus updates to the existing tests listed in the inventory.
1. **Exact kwargs per step, with defaults.** For each of the 9 call sites (router, planner, tool selector, synthesizer, chart extraction, summary, title, memory extraction, judge), assert that the set of kwarg keys equals the expected set, and assert each value: `model == "gpt-6-luna"`, `reasoning_effort == "none"`, plus the kept params from R4. Comparing whole key sets means an added or leftover kwarg (e.g. `temperature`) fails the test.
2. **Env swap.** Monkeypatch `settings.<STEP>_MODEL = "gpt-5.4-mini"` and `<STEP>_REASONING_EFFORT = "low"` for each step, then assert the call sends exactly those values. One parametrized test covers all steps.
3. **Empty effort.** With `X_REASONING_EFFORT = ""`, the call has no `reasoning_effort` key.
4. **Forbidden params.** No call sends `temperature`, `top_p`, `max_tokens`, `n`, `seed` or `stop`.
5. **Settings validation.** `Settings(ROUTER_REASONING_EFFORT="minmal")` raises a validation error. All defaults equal the R1 table.
6. **R6.** A stream request with form `model=gpt-4o` sends `SYNTHESIZER_MODEL` to OpenAI, not `gpt-4o`.
7. **Static guard.** `git grep` (run as a test through `subprocess`) finds no `gpt-4o` string in `backend/app` or `backend/evals`. Results files under `evals/results/` and the frontend are excluded.
8. **Evals CLI.** `run_answers` defaults come from settings (replaces the assertion at `test_run_answers.py:729`). The router-detection helper at `:412,537` switches to `max_completion_tokens == 10`.

### R8. Test-database isolation
- The test database name is hard-coded as `fincopilot_test` in 8 places: `tests/conftest.py:25`, `tests/evals/test_golden_validate.py:22`, `tests/evals/test_run_answers.py:327`, `tests/evals/test_run_retrieval.py:27`, `tests/evals/test_seed_corpus.py:598`, `tests/test_portfolio_api.py:24`, `tests/test_retrieval_service.py:18`, `tests/test_retrieval_tracing.py:26`. An override in `conftest.py` alone would leave 7 files on the shared DB. `conftest.py` runs `DROP SCHEMA public CASCADE`, so two worktrees on one DB will break each other's runs.
- Change: `tests/conftest.py` reads `TEST_DATABASE_NAME` from the environment (default `fincopilot_test`) and builds `TEST_DATABASE_URL` from it. The other 7 files import `TEST_DATABASE_URL` from `tests.conftest` (or a small `tests/_db.py`; A14) instead of rebuilding it. `test_seed_corpus.py:327,344` stay literal: they test the `"fincopilot_test"` guard itself.
- Safety: `conftest.py` refuses to run (`pytest.exit`) if `TEST_DATABASE_NAME` equals the database name in `DATABASE_URL`, so the dev DB can't be dropped by mistake.
- This worktree runs with `TEST_DATABASE_NAME=fincopilot_test_mig`. The database must exist with the `vector` extension available. Creating it (`CREATE DATABASE fincopilot_test_mig;`) is a manual step for you; it is not done in this spec step (A15).

### R9. Dependencies
- `backend/pyproject.toml`: `openai>=1.0.0` → `openai>=3.66,<4` (A9). No other dependency changes. Nothing is installed in this step.

## Live verification (deferred, needs your approval)
- **No live calls during implementation.** Every test is mocked.
- **One run:** `python -m evals.run_answers --smoke` (5 questions from `evals/golden/smoke.jsonl`), with all eight `*_MODEL` settings at `gpt-6-luna` and the R1 efforts. It runs only after you approve it explicitly, and before the Jan 14 deploy.
- **Cost estimate** (gpt-6-luna Standard, $0.10 in / $0.50 out per 1M). Result files record no token usage (`docs/evals/baseline.md:258`), so these are rough assumptions:
  - Per question: router ~1K in, planner ~2K in, tool selector ~2K in, synthesizer ~8K in / ~1K out, 2 judge calls ~8K in / ~0.3K out each.
  - Total: ~29K in and ~2K out per question, so ~145K in and ~10K out for 5 questions ≈ **$0.02**.
  - With a 10× margin for retries and undercounting: **under $0.25**. The `seed --smoke` query and document embeddings (`text-embedding-3-small`) come on top and are small; their price was not re-read for this spec.
  - I'll show this estimate again before asking to run.
- **Pass criteria:** exit 0; 0 errored examples; `check_results --smoke` exits 0; no 400 from any step. Compare figure_match, faithfulness and correct_abstention with the B0 smoke (1.000 / 1.000 / 1.000); a drop is reported to you, not auto-failed.
- Which database the smoke run seeds into is A16.
- The smoke run does not cover title, summary or memory extraction (they are not in the eval graph path). The production smoke check below covers them.

## Rollback
- **After 2027-01-14** `gpt-4o`/`gpt-4o-mini` no longer exist, so reverting the code does not roll back. Rollback is env vars only, on the Railway service, which redeploys:
  ```
  ROUTER_MODEL=gpt-5.4-mini              ROUTER_REASONING_EFFORT=none
  PLANNER_MODEL=gpt-5.4-mini             PLANNER_REASONING_EFFORT=none
  TOOL_SELECTOR_MODEL=gpt-5.4-mini       TOOL_SELECTOR_REASONING_EFFORT=none
  SYNTHESIZER_MODEL=gpt-5.4-mini         SYNTHESIZER_REASONING_EFFORT=none
  SUMMARY_MODEL=gpt-5.4-mini             SUMMARY_REASONING_EFFORT=none
  MEMORY_EXTRACTION_MODEL=gpt-5.4-mini   MEMORY_EXTRACTION_REASONING_EFFORT=none
  TITLE_MODEL=gpt-5.4-mini               TITLE_REASONING_EFFORT=none
  ```
  (`JUDGE_*` is evals only and isn't needed on Railway.)
- **Why gpt-5.4-mini:**
  - Its model page lists Chat Completions as Supported, and its efforts include `none` (its default; `max` is not supported, so never pair it with `max`).
  - It is not in the deprecations page's "Upcoming deprecations" table. The only related row deprecates EU-data-residency plus fast/priority tier on Jan 11, 2027, and we use neither.
  - Cost: 7.5× input and 9× output compared with gpt-6-luna.
- **Caveat:** the docs don't say whether gpt-5.4-mini accepts JSON mode or temperature either. Temperature is no longer sent, so that one doesn't matter. Its JSON-mode behaviour is as unverified as luna's. A17 asks whether to add a second smoke run on gpt-5.4-mini.
- **Single-step rollback** is possible (e.g. only `SYNTHESIZER_MODEL`), because each step is independent.
- **Before 2027-01-14 only:** the same mechanism can point back at `gpt-4o-mini`/`gpt-4o`, with **empty** `*_REASONING_EFFORT` (these models are not reasoning models). That `max_completion_tokens` is accepted by gpt-4o was not re-verified from the docs. Router and title are the exception (P1): D3 refuses an empty effort for them, so they stay on gpt-6-luna/`none` or roll back to gpt-5.4-mini/`none`.
- **Effort rollback:** if a capped step (router, tool selector, title, memory) was raised above `none` and returns empty output, set its effort back to `none`.

## Railway deploy checklist
Deadline: production on gpt-6-luna **by 2027-01-07** (proposed; one week of buffer before the Jan 14 shutdown; A18). Railway runs API and Celery in one container (`backend/start.sh`), so one service gets the env vars and Celery (memory extraction) picks them up on the same redeploy.

1. **Before merge:**
   - Mocked suite green in this worktree on `fincopilot_test_mig`.
   - Live `--smoke` approved and passed.
   - The PR is reviewed. Merging is yours; this branch is never pushed or merged by me.
2. **Phase A: ship the code, keep the old models for five steps** (if before Jan 14; separates code risk from model risk). Set on the Railway service:
   - `PLANNER_MODEL=gpt-4o-mini`, `TOOL_SELECTOR_MODEL=gpt-4o-mini`, `SUMMARY_MODEL=gpt-4o-mini`, `MEMORY_EXTRACTION_MODEL=gpt-4o-mini`, `SYNTHESIZER_MODEL=gpt-4o`, each with its `*_REASONING_EFFORT=` (empty; these are not reasoning models).
   - `ROUTER_MODEL=gpt-6-luna`, `ROUTER_REASONING_EFFORT=none`, `TITLE_MODEL=gpt-6-luna`, `TITLE_REASONING_EFFORT=none`. **Changed at plan review (P1, accepted 2026-12-12):** D3 requires effort `none` for the router (cap 10) and title (cap 30) steps, and startup fails otherwise. An empty effort is refused, and the docs don't say whether `gpt-4o-mini` accepts `reasoning_effort="none"`, so these two steps go straight to gpt-6-luna in Phase A. The live smoke run (`docs/evals/model-migration-smoke.md`) exercised the router on gpt-6-luna/`none`. The title step is not in the eval graph and is first checked by the Phase A smoke check.

   Then deploy the merged code. Run the smoke check (below). Expect old-model behaviour for the five old-model steps, except that temperature is no longer sent. That change is real and is reviewed in the smoke check.
3. **Phase B: switch models (env only).** Set all seven `*_MODEL=gpt-6-luna` and all seven `*_REASONING_EFFORT=none` (or the chosen synthesizer effort). Setting them explicitly, not relying on code defaults, avoids the env-drift problem in audit item 25 (`docs/audits/PRIORITIZED-BACKLOG.md:59`). Redeploy and run the smoke check.
4. **Smoke check** (after each phase; ~5 live messages, a few cents):
   - Deploy logs: the app starts. A settings validation error would show here.
   - New conversation, simple question: the answer streams, and a title appears (title generation).
   - Complex question with tool use, plus "show a chart": tool calls, answer, chart (planner, tool selector, synthesizer, chart extraction).
   - Question over an uploaded document: RAG answer with citations.
   - Railway logs: no `synthesizer_error`, `router_unknown_classification`, `planner`/`tool_selector` JSON errors, `title_generation_failed`, `memory_extraction_parse_failed`, or OpenAI 400/404s. Celery log shows memory extraction ran, and summary regeneration ran (after enough messages).
   - OpenAI usage dashboard: traffic shows on `gpt-6-luna`; `gpt-4o*` traffic drops to zero.
5. **After Jan 14:** if anything fails, use the Rollback env vars (gpt-5.4-mini). Phase A cannot be repeated after Jan 14.
6. **Optional, after Phase B is stable:** the frontend no longer needs to send `model` (A2).

## Git rules for implementation
- Branch `fix/model-migration` only, in `C:\Users\KIIT0001\Desktop\fincopilot-mig`. No other worktree is touched.
- Commits: `git add <paths>` then `git commit -m "..." -- <paths>`.
- Never push, merge, rebase, stash, checkout or reset.
- Proposed commit order:
  1. R8 test isolation
  2. R1 + R3 settings and helper
  3. R4 + R6 call sites
  4. R5 evals
  5. R7 tests
  6. R9 pin

## Decisions 2026-12-12
These were made at spec review. Where they conflict with the requirements above, they win.

### Your explicit decisions
- **D1 (A2). The server chooses the model.** The backend ignores the client's `model` form field and always uses the per-step settings. When a client sends a `model` value, log `client_model_ignored` at DEBUG. Removing the field from the frontend goes on the backlog; there is no frontend change now. (R6 option (a).)
- **D2 (A3). Temperature is a per-step setting.** Each step gets a `<STEP>_TEMPERATURE: float | None` setting, default unset, which means `temperature` is not sent. If it is set, it is sent. This replaces R4's "remove `temperature`", and R7.4 changes from "never sent" to "not sent while unset". Chart extraction uses `SYNTHESIZER_TEMPERATURE`.
- **D3. Startup validation of token caps.** Any step whose output-token cap (`max_completion_tokens`) is below 256 must have effort `none`. Otherwise startup fails with a clear message naming the setting, its value, the cap and the reason (reasoning tokens count against the cap). Today that covers the router (10) and title (30). The tool selector (300) and memory extraction (300) are exempt. This has a test. It replaces A11.
- **D4 (A6).** `JUDGE_REASONING_EFFORT` defaults to `low`.
- **D5 (A15). conftest creates the test DB.** `tests/conftest.py` creates the per-worktree test database if it is missing, by connecting to the `postgres` maintenance DB. Only names matching `^fincopilot_test(_[a-z0-9]+)?$` are allowed. Anything else, including `fincopilot`, is refused before any DROP or CREATE.
- **D6 (A16). The smoke run uses a copy.** It runs against `fincopilot_mig_eval`, copied from `fincopilot` with `pg_dump | pg_restore` through `docker exec` (the same pattern as Phase 1 S2-3). An `EndsWith('/fincopilot_mig_eval')` guard on `DATABASE_URL` runs before every command. Nothing ever runs against `fincopilot` itself.
- **D7 (A18). Two deploy phases, deadline 2027-01-07.** If the Railway service is paused on that date, the deploy happens before it resumes.
- **D8 (R2).** `SYNTHESIZER_REASONING_EFFORT` defaults to `none`.

### Recommendations you accepted (D9)
- **A1.** No price conflict found on 2026-12-12; the figures in §Price stand. They are re-read before the cost estimate at the live-smoke stop.
- **A4.** Keep JSON mode (`json_object`). Strict `json_schema` is a follow-up.
- **A5.** Keep the `system` role.
- **A7.** 8 model/effort pairs (router, planner, tool selector, synthesizer, judge, summary, memory extraction, title). Chart extraction shares the synthesizer's settings. Delete the dead `EVALUATOR_MODEL`.
- **A8.** Delete the `model` field from the dead `ChatRequest` schema (`schemas/chat.py:11`). The class stays.
- **A9.** Pin `openai>=3.66,<4` in `backend/pyproject.toml`.
- **A10.** The LangChain mapping does not apply. Nothing changes.
- **A11.** Superseded by D3.
- **A12.** The root `tests/` and `requirements.txt` stay untouched.
- **A13.** The new settings are recorded in the eval config snapshot but are not required keys in `check_results`.
- **A14.** `TEST_DATABASE_URL` and the name check live in a new `backend/tests/_db.py`. `conftest.py` and the 7 other test files import from it.
- **A16 / `--model`.** Because of D1, `run_answers --model` and `--judge-model` set the settings for the eval process (`settings.SYNTHESIZER_MODEL` and `settings.JUDGE_MODEL`) before the graph runs. Their defaults are the current settings. The recorded `model` and `judge_model` keys stay.
- **A17.** No second smoke run on `gpt-5.4-mini`. The rollback is covered by the mocked env-swap tests only. The risk stays listed under Rollback.
- **Backlog notes (no code now):**
  - The frontend stops sending `model`.
  - Move to strict `json_schema`.
  - Try synthesizer effort `low` with a full answers run.

## Ambiguities (resolved, see Decisions 2026-12-12)
- **A1. Price conflict not found.** Both pages show $0.10 / $0.01 / $0.50 (Standard, short context) on 2026-12-12. Which conflict did you see? It may have been cache writes ($0.125, model page only), the long-context or Batch rows, or the page changed since.
- **A2. Client `model` field (R6).** Ignore it (recommended), allowlist it, or remove it? If ignored, should `run_answers --model` keep working by setting the synthesizer model for the eval process, or be removed in favour of `SYNTHESIZER_MODEL=... python -m evals.run_answers`?
- **A3. Dropping temperature.** The docs don't confirm gpt-6-luna accepts `temperature`, so it is dropped everywhere, including the temperature-0 judges and router. Acceptable? The alternative is per-step `*_TEMPERATURE` settings, default unset (more scope).
- **A4. JSON mode.** It is kept because nothing in the docs says it is unsupported, and the smoke run confirms it. Is the move to strict `json_schema` a follow-up (recommended) or in scope now?
- **A5. `system` vs `developer` role.** Keep `system` (recommended; the docs say `developer` "replaces" it for o1 and newer but don't say `system` is rejected)?
- **A6. Judge effort.** `none` (recommended, so only the model changes against the baseline) or `low`? Note: the judge changes from gpt-4o to gpt-6-luna either way, so post-migration eval numbers are not directly comparable with the B1 baseline.
- **A7. Steps outside the brief.** Summary, memory extraction and title get their own `*_MODEL` / `*_REASONING_EFFORT` (8 pairs, not 5). Chart extraction shares the synthesizer's. Should the dead `EVALUATOR_MODEL` be deleted (recommended) or left alone?
- **A8. Dead `ChatRequest` schema** (`schemas/chat.py`). Update its default, delete the field, or leave it? It has no readers.
- **A9. SDK pin** `openai>=3.66,<4`. OK to change `pyproject.toml` in this PR?
- **A10. LangChain mapping.** Not applicable, since there is no `ChatOpenAI`. Did you expect a LangChain wrapper somewhere (another branch or worktree)?
- **A11. Token-cap guard.** Log a startup warning when a capped step has effort above `none`, or document only (current spec)?
- **A12. Root `tests/` and `requirements.txt`** (outside `backend/`): they also hard-code `fincopilot_test` (`tests/conftest.py:24`). Leave them untouched (current spec)?
- **A13. `check_results.CONFIG_KEYS`.** Keep the new settings optional so old result files still validate (current spec), or require them?
- **A14. Where `TEST_DATABASE_URL` lives:** import from `tests/conftest.py`, or a new `tests/_db.py` helper (cleaner, since importing a conftest module is unusual)?
- **A15. Creating `fincopilot_test_mig`.** Will you create it (`CREATE DATABASE fincopilot_test_mig;` on the local Postgres), or should the implementation step do it with your approval?
- **A16. Smoke-run database.** `run_answers --smoke` seeds and reads the DB in `DATABASE_URL`. Use the dev DB `fincopilot` (shared with the other worktree's evals?) or a separate one?
- **A17. Rollback-model verification.** Add a second smoke run with all steps on `gpt-5.4-mini` (~7–9× the luna cost, still well under $1) so the rollback is proven before Jan 14?
- **A18. Deadline and phases.** Is 2027-01-07 right for Phase B, and do you want Phase A (code first, old models) or a single deploy?
