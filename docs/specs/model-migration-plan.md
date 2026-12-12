# Implementation plan: chat-model migration (gpt-4o / gpt-4o-mini → gpt-6-luna)

- **Spec:** `docs/specs/model-migration.md`, including **Decisions 2026-12-12** (D1–D9, commit `9efbb9c`). **Format and standing rules:** `docs/specs/rag-eval-harness-plan.md` (known-failures rule A14) and `docs/specs/retrieval-v2-plan.md` (S2-3 DB copy pattern, GATE procedure). This file is saved as `docs/specs/model-migration-plan.md` after approval.
- **Context.** OpenAI shuts down `gpt-4o` and `gpt-4o-mini` on 2027-01-14. Today 8 chat-completion call sites use them: router, planner, tool selector, synthesizer + chart extraction, summary, title, memory extraction, and the eval judges. The synthesizer's model is also chosen by the client form field. This plan:
  - moves every call to per-step settings (model, reasoning effort, temperature) built by one helper;
  - makes the server choose the model (D1);
  - adds startup validation of token caps (D3);
  - isolates this worktree's test DB (D5);
  - proves the exact request kwargs with mocked tests.
  
  The only live OpenAI traffic is one smoke run, after your "go". Commits stay at ≤300 changed lines, with STOP points.

- **Decided at plan review (2026-12-12):**
  - The plan is approved as written.
  - P1 is accepted: router and title go to `gpt-6-luna`/`none` in Phase A. S7 records this in the spec's deploy checklist.
  - P2, P4 and P5 are accepted.
  - P3: this branch merges to `main` first. Phase 1 resolves the conflicts at its rebase, with no change here.

## Conventions
- **Location.** Worktree `C:\Users\KIIT0001\Desktop\fincopilot-mig`, branch `fix/model-migration`, one sequential session. Python runs from `backend\` after `venv\Scripts\activate` (Python 3.11). Git runs from the worktree root; paths are relative to it. No other worktree is written. `..\fincopilot-rag` is only *read* once, at E-1, to copy two gitignored manifests.
- **Scratchpad.** `$S = "C:\Users\KIIT0001\AppData\Local\Temp\claude\s\513496891446\scratchpad"`. It holds gate logs and `$S\netblock\`. Nothing in it is committed.
- **Offline env for every pytest run** (until the live STOP):
  ```
  $env:OPENAI_API_KEY="sk-dummy-offline"; $env:LANGCHAIN_TRACING_V2="false"; $env:LANGSMITH_API_KEY=""
  $env:TEST_DATABASE_NAME="fincopilot_test_mig"; $env:PYTHONPATH="$S\netblock"
  ```
  - Env vars override `backend\.env` in pydantic-settings.
  - The dummy key means a stray unmocked call cannot bill.
- **Netblock (S0, uncommitted).** `$S\netblock\netblock.py` plus `sitecustomize.py`, the same design as the Phase 1 plan:
  - Allows only loopback and AF_UNIX.
  - Wraps `socket.connect`, `connect_ex`, `getaddrinfo`, `BaseEventLoop.create_connection` and `sock_connect`, and Proactor `IocpProactor.connect`.
  - Raises `RuntimeError("network access blocked: <host>")` for anything else.
  - pytest also loads it with `-p netblock`.
  - Postgres on `localhost:5432` (container `fincopilot-20-postgres-1`) stays reachable.
- **Step-own tests.** Each step runs its own test files. Pass means exit 0, `N passed`, 0 failed, 0 errors.
- **GATE procedure** (from `backend\`, case-sensitive end to end):
  ```
  python -m pytest -q -rfE -p netblock | Tee-Object -FilePath $S\gate-<id>.txt
  $got   = Select-String -CaseSensitive -Path $S\gate-<id>.txt -Pattern '^(FAILED|ERROR) (\S+)' | % { $_.Matches[0].Groups[2].Value } | Sort-Object -Unique -CaseSensitive
  $known = Get-Content tests\known_failures.txt | ? { $_ -and $_ -notmatch '^\s*#' }
  Compare-Object -CaseSensitive @($known) @($got) | ? SideIndicator -eq '=>'
  Select-String -CaseSensitive -Path $S\gate-<id>.txt -Pattern 'errors? during collection|network access blocked'
  ```
  Pass: both of the last two commands print nothing.
- **Commits.** `git add <paths>`, then `git commit -m "<subject>" -m "tests: <N> passed (step-own); gate <id>: <result>" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" -- <same paths>`. No push, merge, rebase, stash, checkout or reset.
- **Sizes.** `[~N]` is the estimate of changed lines. Before every commit, `git diff --stat -- <paths>` must total ≤300. If it doesn't, split at the named split point.
- **DB guards.**
  - Test DB: only `^fincopilot_test(_[a-z0-9]+)?$` (D5).
  - Eval DB: every command against it is preceded by
    ```
    $env:DATABASE_URL = ((Get-Content .env | Select-String -CaseSensitive '^DATABASE_URL=').Line.Split('=',2)[1]) -replace '/fincopilot$','/fincopilot_mig_eval'
    if (-not $env:DATABASE_URL.EndsWith('/fincopilot_mig_eval')) { throw 'wrong DB' }
    ```
  - No command ever targets `fincopilot`, except the read-only `pg_dump` at E-1.

## Steps

### S0: setup (manual, no commit)
- Create `$S\netblock\` (see Conventions).
- Check `backend\venv` with `python --version` (3.11) and `python -c "import openai; print(openai.__version__)"` (expect 3.66.0). Read-only; no pip.
- `git status` is clean, at `9efbb9c` or later.

### S1: per-worktree test DB [~190] (D5, spec R8, A14)
- **Files:**
  - C `backend/tests/_db.py`:
    - `TEST_DATABASE_NAME`: env var, default `fincopilot_test`.
    - `ALLOWED = re.compile(r"^fincopilot_test(_[a-z0-9]+)?$")`.
    - `check_test_db_name(name)`: raises `ValueError` unless `ALLOWED.fullmatch(name)`, and also when the name equals the database in `settings.DATABASE_URL`.
    - `TEST_DATABASE_URL`, built by replacing the last path segment, as today.
    - `async ensure_test_database()`: calls the name check **first**, then `asyncpg.connect` to the `postgres` maintenance DB (same host and credentials), runs `SELECT 1 FROM pg_database WHERE datname = $1`, and runs `CREATE DATABASE "<name>"` only if missing. The name is safe to quote because it was just regex-validated.
  - E `backend/tests/conftest.py`:
    - Import from `tests._db`.
    - At import, call `check_test_db_name`; on failure, `pytest.exit(..., returncode=2)`. This runs before any engine is built.
    - In `setup_test_db`, `await ensure_test_database()` **before** `DROP SCHEMA`.
  - E 7 files: replace the local `f"{_base}/fincopilot_test"` with `from tests._db import TEST_DATABASE_URL`:
    - `tests/evals/test_golden_validate.py:22`, `test_run_answers.py:327`, `test_run_retrieval.py:27`, `test_seed_corpus.py:598`
    - `tests/test_portfolio_api.py:24`, `test_retrieval_service.py:18`, `test_retrieval_tracing.py:26`
    
    `test_seed_corpus.py:327,344` stay literal.
  - E `backend/evals/seed_corpus.py:234`: `seed` also refuses any name matching the test regex (not only `fincopilot_test`).
  - C `backend/tests/test_db_guard.py`, pure unit tests with no DB:
    - The regex accepts `fincopilot_test` and `fincopilot_test_mig`.
    - It rejects `fincopilot`, `fincopilot_mig_eval`, `fincopilot_test_MIG`, `fincopilot_test_`, `x_fincopilot_test` and `fincopilot_test;drop`.
    - `ensure_test_database` with a bad name raises **before** `asyncpg.connect` (patched, so the test can assert it was never awaited).
    - Seed refuses `fincopilot_test_mig`.
- **Verify:** `python -m pytest tests/test_db_guard.py tests/evals/test_seed_corpus.py -q -p netblock -k "not db_backed"`. These need no DB. The full DB check happens after STOP-DB-1.
- **Commit:** `git add backend/tests/_db.py backend/tests/conftest.py backend/tests/test_db_guard.py backend/tests/evals/test_golden_validate.py backend/tests/evals/test_run_answers.py backend/tests/evals/test_run_retrieval.py backend/tests/evals/test_seed_corpus.py backend/tests/test_portfolio_api.py backend/tests/test_retrieval_service.py backend/tests/test_retrieval_tracing.py backend/evals/seed_corpus.py`, then `git commit -m "test: per-worktree test database with name guard (D5)" … -- <same paths>`.
- **Split point:** test-file import swaps as S1b.

### ⛔ STOP-DB-1: before creating any database
I show:
- the resolved `TEST_DATABASE_URL` with the password masked;
- `docker exec fincopilot-20-postgres-1 psql -U fincopilot -lqt` (the existing DBs).

Wait for your OK. The first full pytest run then creates `fincopilot_test_mig`.

### G-0: baseline gate (no commit)
- The GATE procedure, with id `g0`, on **unchanged app code**. Pass: nothing outside `known_failures.txt`.
- If entries fail differently here than on the rag venv, stop and report. Do not edit `known_failures.txt` without your OK.
- Confirm with `psql -lqt` that `fincopilot_test_mig` exists, and that `fincopilot_test` was not touched (its last-modified schema is unchanged; the other session owns it).

### S2: settings + `chat_params` helper + D3 validation [~260] (spec R1, R3; D2, D3, D4, D8, A7)
- **Files:**
  - E `backend/app/config.py`:
    - `ReasoningEffort = Literal["", "none", "minimal", "low", "medium", "high", "xhigh", "max"]`.
    - For each of the 8 steps (`ROUTER`, `PLANNER`, `TOOL_SELECTOR`, `SYNTHESIZER`, `JUDGE`, `SUMMARY`, `MEMORY_EXTRACTION`, `TITLE`): `<S>_MODEL = "gpt-6-luna"`, `<S>_REASONING_EFFORT` (all `"none"` except `JUDGE`, which is `"low"`), and `<S>_TEMPERATURE: float | None = None`.
    - Delete `EVALUATOR_MODEL`.
    - Module constant `STEP_OUTPUT_TOKEN_CAPS = {"router": 10, "tool_selector": 300, "title": 30, "memory_extraction": 300}`.
    - `@model_validator(mode="after")`: for each step whose cap is `< 256` and whose effort is not `"none"`, raise `ValueError("ROUTER_REASONING_EFFORT='low' is not allowed: the router's max_completion_tokens is 10 (< 256) and reasoning tokens count against it. Set ROUTER_REASONING_EFFORT=none.")`. Errors are collected, so all bad steps are reported at once.
  - C `backend/app/services/llm_params.py`: `chat_params(step) -> dict`. It reads `settings` on every call and returns:
    - always `model`;
    - `reasoning_effort` if not `""`;
    - `temperature` if not `None`;
    - `max_completion_tokens` if the step is in `STEP_OUTPUT_TOKEN_CAPS`.
    
    An unknown step raises `KeyError`. `STEPS` is a tuple of the 8 names.
  - C `backend/tests/test_llm_params.py`:
    - All 8 defaults (model, effort; `JUDGE` is `low`, the rest `none`; temperature absent; caps present only for the 4 capped steps).
    - Parametrized env swap: `monkeypatch.setattr(settings, ...)` to `gpt-5.4-mini`, `low` and `0.3`. `ROUTER`/`TITLE` keep `none`, because D3 applies to construction and not to `setattr`.
    - Empty effort omits the key.
    - `temperature=0.0` **is** sent; the test checks `0.0` is not treated as unset.
    - Unknown step raises `KeyError`.
    - D3: `Settings(ROUTER_REASONING_EFFORT="low")` and `Settings(TITLE_REASONING_EFFORT="")` raise, and the message contains the setting name, `10`/`30`, `256` and `none`. `Settings(TOOL_SELECTOR_REASONING_EFFORT="high")` and `Settings(MEMORY_EXTRACTION_REASONING_EFFORT="low")` are accepted. A bad literal (`"minmal"`) raises.
    - Construct with `_env_file=None` so `backend\.env` can't leak in.
- **Verify:** `python -m pytest tests/test_llm_params.py -q -p netblock`. Then `git grep -n EVALUATOR_MODEL -- backend` is empty.
- **Commit:** `git add backend/app/config.py backend/app/services/llm_params.py backend/tests/test_llm_params.py`, then `git commit -m "feat(config): per-step model, effort and temperature settings with cap validation" … -- <same paths>`.

### S3a: router, planner, tool selector [~170] (spec R4)
- **Files:**
  - E `app/agent/router.py:114-122`: `**chat_params("router")`. Remove `max_tokens` and `temperature`; the cap now comes from the helper.
  - E `planner.py:102-110` and `tool_selector.py:87-96`: same pattern, keeping `response_format`.
  - E `tests/agent/test_nodes.py`, `tests/agent/test_planner.py`, `tests/agent/test_tool_selector.py`: add one exact-kwargs test per node. It asserts that the set of `call.kwargs` keys equals the expected set, and checks the values. For example, router: `{model: "gpt-6-luna", reasoning_effort: "none", max_completion_tokens: 10, messages}`, with no `temperature`, `max_tokens`, `n`, `seed` or `stop`. Also a temperature-set test (`ROUTER_TEMPERATURE=0.0`, so `temperature == 0.0` is present).
- **Verify:** `python -m pytest tests/agent/test_nodes.py tests/agent/test_planner.py tests/agent/test_tool_selector.py -q -p netblock`.
- **Commit:** `git add backend/app/agent/router.py backend/app/agent/planner.py backend/app/agent/tool_selector.py backend/tests/agent/test_nodes.py backend/tests/agent/test_planner.py backend/tests/agent/test_tool_selector.py`, then `git commit -m "feat(agent): router, planner and tool selector use per-step model params" … -- <same paths>`.

### S3b: synthesizer + chart extraction [~200] (spec R4, R6 synthesizer half; D1, D8)
- **Files:**
  - E `app/agent/synthesizer.py`:
    - Line 190: drop `state.get("model") or …`.
    - Streamed call: `**chat_params("synthesizer"), stream=True`, with no `temperature`.
    - `_extract_chart_data(successful, logger)` loses its `model` argument and uses `**chat_params("synthesizer")` plus `response_format`.
    - Log `model=settings.SYNTHESIZER_MODEL`.
  - E `tests/agent/test_synthesizer.py`:
    - Exact kwargs for the stream call.
    - `state["model"]="gpt-4o"` → the call sends `gpt-6-luna` (D1 at node level).
  - E `tests/agent/test_synthesizer_chart.py`:
    - Update the 6 `_extract_chart_data(successful, "gpt-4o", logger)` calls to the new signature.
    - Exact-kwargs test.
    - `SYNTHESIZER_TEMPERATURE=0.2` → both calls send `0.2`.
- **Verify:** `python -m pytest tests/agent -q -p netblock`.
- **Commit:** `git add backend/app/agent/synthesizer.py backend/tests/agent/test_synthesizer.py backend/tests/agent/test_synthesizer_chart.py`, then `git commit -m "feat(agent): synthesizer and chart extraction use server-side model params" … -- <same paths>`.

### S4a: chat route ignores client model (D1, A8) [~140]
- **Files:**
  - E `app/api/v1/chat.py`:
    - `model: str | None = Form(None)`.
    - If it is not `None`, `logger.debug("client_model_ignored", client_model=model)`.
    - Pass `settings.SYNTHESIZER_MODEL` to `_stream_events`. Its signature is unchanged, to keep `test_agent_stream.py` churn at zero; `state["model"]` is used only for logs and traces.
    - Docstring line 521.
  - E `app/schemas/chat.py`: delete the `model` field (A8).
  - C `tests/test_chat_model_param.py`:
    - Through the `client` fixture, create a conversation and POST `/api/v1/conversations/{id}/stream` with `message` and `model=gpt-4o`.
    - `app.api.v1.chat._stream_events` is patched with a fake async generator that captures its args. Memory and loader dependencies are patched as the test requires.
    - Assert the captured `model == settings.SYNTHESIZER_MODEL`, and that `structlog.testing.capture_logs()` holds one `client_model_ignored` event at `debug` level.
    - A second case without `model`: no event, same captured model.
- **Verify:** `python -m pytest tests/test_chat_model_param.py tests/test_conversations.py -q -p netblock`. This is DB-backed, on `fincopilot_test_mig`.
- **Commit:** `git add backend/app/api/v1/chat.py backend/app/schemas/chat.py backend/tests/test_chat_model_param.py`, then `git commit -m "fix(chat): server chooses the synthesizer model; client model field ignored (D1)" … -- <same paths>`.

### S4b: summary, title, memory extraction [~180]
- **Files:**
  - E `app/agent/state.py:151-157`: `**chat_params("summary")`.
  - E `app/services/title_generator.py:27-35`: `**chat_params("title")`. Drop the hard-coded `"gpt-4o-mini"`, `max_tokens` and `temperature`.
  - E `app/tasks/memory_extraction.py:77-84`: `**chat_params("memory_extraction")`. Fix the stale comment at line 75.
  - E `tests/agent/test_state.py:188-219`: replace the `"gpt-4o-mini"` assertion with exact kwargs.
  - C `tests/test_title_generator.py`: exact kwargs. `AsyncOpenAI` is patched at `app.services.title_generator.AsyncOpenAI`.
  - E `tests/test_memory_extraction.py`: an exact-kwargs assertion on the sync client.
- **Verify:** `python -m pytest tests/agent/test_state.py tests/test_title_generator.py tests/test_memory_extraction.py -q -p netblock`.
- **Commit:** `git add backend/app/agent/state.py backend/app/services/title_generator.py backend/app/tasks/memory_extraction.py backend/tests/agent/test_state.py backend/tests/test_title_generator.py backend/tests/test_memory_extraction.py`, then `git commit -m "feat: summary, title and memory extraction use per-step model params" … -- <same paths>`.

### S5: evals [~220] (spec R5; D4, A13, A16)
- **Files:**
  - E `evals/evaluators.py`:
    - Delete `DEFAULT_JUDGE_MODEL`.
    - `_judge` sends `{**chat_params("judge"), "model": model, "response_format": …, "messages": …}`. `temperature` comes only from `JUDGE_TEMPERATURE`.
    - `model` defaults to `None`, which means `settings.JUDGE_MODEL`.
  - E `evals/run_answers.py`:
    - Delete `DEFAULT_MODEL`.
    - `--model` and `--judge-model` default to `None`. After parsing, they resolve to `settings.SYNTHESIZER_MODEL` / `settings.JUDGE_MODEL`; if given, they are **assigned onto `settings`** before the graph is built.
    - Help text: "default: SYNTHESIZER_MODEL setting".
    - `ctx.model` / `judge_model` record the resolved values.
  - E `evals/common.py:179-186`: add to `RECORDED_SETTINGS`:
    - `JUDGE_MODEL`, `SUMMARY_MODEL`, `MEMORY_EXTRACTION_MODEL`, `TITLE_MODEL`;
    - all 8 `*_REASONING_EFFORT`;
    - all 8 `*_TEMPERATURE`.
    
    `check_results.CONFIG_KEYS` is unchanged (A13).
  - E `tests/evals/test_evaluators.py:290-295`:
    - Exact kwargs: `model == "gpt-x"`, `reasoning_effort == "low"`, `response_format`, no `temperature`.
    - Plus `JUDGE_TEMPERATURE=0` → `temperature == 0`.
  - E `tests/evals/test_run_answers.py`:
    - Lines 412 and 537: router detection by `kwargs.get("max_completion_tokens") == 10`.
    - Line 729: defaults equal the settings.
    - New: `--model gpt-5.4-mini` sets `settings.SYNTHESIZER_MODEL` (restored by `monkeypatch`).
  - E `tests/evals/test_common.py`: the snapshot contains the new keys.
- **Verify:** `python -m pytest tests/evals -q -p netblock`.
- **Commit:** `git add backend/evals/evaluators.py backend/evals/run_answers.py backend/evals/common.py backend/tests/evals/test_evaluators.py backend/tests/evals/test_run_answers.py backend/tests/evals/test_common.py`, then `git commit -m "feat(evals): judge and agent models come from settings; record new settings" … -- <same paths>`.
- **Split point:** `common.py` + `test_common.py` as S5b.

### S6: guards, pin, docs [~120] (spec R7.7, R9, A9)
- **Files:**
  - C `backend/tests/test_no_legacy_models.py`. It runs `git grep -nE "gpt-4o" -- backend/app backend/evals ':!backend/evals/results'` through `subprocess` with `cwd` at the repo root, and asserts there is no output. It also asserts that `git grep -nE "max_tokens\s*=" -- backend/app backend/evals` is empty.
  - E `backend/pyproject.toml:26`: `openai>=3.66,<4`. Not installed; the venv already has 3.66.0.
  - E `README.md:30-34`: replace the model names in the diagram with "per-step setting (default gpt-6-luna)".
  - E `docs/ARCHITECTURE.md:23-24`: per-step settings; the server chooses the model (D1).
- **Verify:** `python -m pytest tests/test_no_legacy_models.py -q -p netblock`.
- **Commit:** `git add backend/tests/test_no_legacy_models.py backend/pyproject.toml README.md docs/ARCHITECTURE.md`, then `git commit -m "chore: legacy-model guard test, openai pin, docs" … -- <same paths>`.

### ⛔ STOP-GATE: after the full suite passes
- Run the GATE procedure with id `g-full`. Pass: nothing outside `known_failures.txt`, no collection errors, and no `network access blocked`.
- I report:
  - the per-step `N passed`;
  - the gate output;
  - `git diff --stat 9efbb9c..HEAD`;
  - `git grep -n "gpt-4o" -- backend/app backend/evals`, which must be empty.
- Wait for your OK before touching the eval DB.

### ⛔ STOP-DB-2: before creating `fincopilot_mig_eval`
I show:
- `psql -lqt`, which confirms `fincopilot_mig_eval` does not exist yet;
- the exact E-1 commands.

Confirm that `fincopilot` is the source and is only read.

### E-1: eval DB copy + manifests (manual, no commit) (D6)
1. `docker exec fincopilot-20-postgres-1 createdb -U fincopilot fincopilot_mig_eval`.
2. `docker exec fincopilot-20-postgres-1 sh -c "pg_dump -U fincopilot -Fc fincopilot | pg_restore -U fincopilot -d fincopilot_mig_eval --no-owner"`.
3. Read-only copy of the gitignored `manifest.json` and `manifest.smoke.json` from `..\fincopilot-rag\backend\evals\golden\` into `backend\evals\golden\`. They stay gitignored.
4. With the guard (Conventions):
   - `alembic current` shows `0011` (this branch's head). No upgrade.
   - The manifest check, under netblock with a dummy key. This branch's `run_retrieval` has no `--offline` flag (it embeds queries), so the check calls `evals.common.verify_manifest(db, manifest.smoke.json)` (`common.py:111`) through a short `python -c` on an `AsyncSessionFactory` session.
   - Pass: it returns an empty problem list.
   - **No `seed`:** it could download from EDGAR. If the manifest does not verify, stop and report.
5. `Remove-Item Env:DATABASE_URL`.

### ⛔ STOP-LIVE: before the live smoke (needs your "go")
1. Re-read the gpt-6-luna model page and pricing page. Record the date and the prices.
2. Show the cost estimate:
   - About 145K input + 10K output tokens for 5 questions ≈ $0.02. The cap is under $0.25 with a 10× margin.
   - Add `run_retrieval --smoke` query embeddings (5 short queries, under $0.001).
   - Budget stop: $1.
3. Show the exact commands and env, which is all defaults: every `*_MODEL=gpt-6-luna`, efforts `none`, `JUDGE` at `low`.
4. **Wait for your literal "go".** No live call happens before it.

### L-1: live smoke (manual, after "go")
- From `backend\`, the eval-DB guard is active, and `PYTHONPATH`, the dummy key and `TEST_DATABASE_NAME` are removed. The real `OPENAI_API_KEY` comes from `.env`.
  ```
  python -m evals.run_retrieval --smoke --no-trace
  python -m evals.run_answers --smoke --no-langsmith --no-trace
  python -m evals.check_results --smoke --no-langsmith --retrieval <retrieval-smoke-*.json> --answers <answers-smoke-*.json>
  ```
- Pass:
  - every command exits 0;
  - 0 errored examples;
  - no OpenAI 400/404 in the logs;
  - the config snapshot shows `gpt-6-luna` and the R1 efforts.
- Report figure_match, faithfulness and correct_abstention against B0 (1.000/1.000/1.000). A drop is reported, not auto-failed.
- Then `Remove-Item Env:DATABASE_URL`.
- If any step returns HTTP 400 (for example JSON mode is rejected), stop. No retry, no code change without your OK.

### S7: record results [~60]
- **Files:** C `docs/evals/model-migration-smoke.md`:
  - date, SHA, prices re-read, the commands;
  - result file names (the files themselves are gitignored);
  - metrics vs B0, observed cost (from the OpenAI usage page if you share it; otherwise "not captured");
  - any deviations.
- **Commit:** `git add docs/evals/model-migration-smoke.md`, then `git commit -m "docs(evals): record gpt-6-luna smoke run" … -- docs/evals/model-migration-smoke.md`.
- **Stop.** Merging and the Railway deploy (spec §Railway deploy checklist; Phase A/B; deadline 2027-01-07) are yours.

## Verification summary
- **Mocked:**
  - Every call site has an exact-kwargs test (key set equality).
  - Env swap, empty effort and temperature-set cases are tested.
  - D3 startup validation, D1 at route and node level, and D5 name guard + DB creation are tested.
  - There is a legacy-model grep guard.
- **Gates:** G-0 (before code changes) and g-full (after), case-sensitive against `known_failures.txt`, under netblock with a dummy key.
- **Live:** one smoke run, on `fincopilot_mig_eval`, only after "go".

## Plan-level conflicts and notes
- **P1. D3 vs Phase A of the deploy.**
  - D3 forces router and title effort to `none`, never empty. Phase A pinned the old models with empty efforts. `gpt-4o-mini` is not documented to accept `reasoning_effort="none"`; it is not a reasoning model, and the docs read did not say either way.
  - **This plan changes Phase A:** router and title go straight to `gpt-6-luna`/`none` in Phase A, while the other steps stay on the old models with empty efforts. The live smoke has already exercised them.
  - The spec's deploy checklist gets this edit in S7's docs commit. Say if you'd rather keep strict old-model Phase A, which would need D3 to also accept `""`.
- **P2. `_stream_events(model)` stays in the signature** (filled from settings) to avoid churn in `test_agent_stream.py`. Its 5 tests are already in `known_failures.txt`.
- **P3. Merge overlap with `rag/p1-retrieval`:**
  - Its S1-1 also edits `backend/tests/conftest.py` (network guard) and `evals/common.py`. Expect conflicts in those two files when both reach `main`.
  - Phase 1 A30 already plans for this branch to merge first.
- **P4. `TEST_DATABASE_NAME` must be set in this worktree's shell.** The default stays `fincopilot_test`, so other worktrees behave as before.
- **P5. Unsetting a temperature on Railway** means deleting the env var. An empty string fails float validation at startup, which is safe but loud.
