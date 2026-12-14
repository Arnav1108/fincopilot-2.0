# Implementation plan: Retrieval v2 (RAG v2 Phase 1)

- **Spec:** `docs/specs/retrieval-v2.md` (final, amended for D12). **Audit:** `docs/audits/rag-p1-retrieval.md`. **Phase 0 baseline:** `docs/evals/baseline.md`. **Format and standing rules:** `docs/specs/rag-eval-harness-plan.md` (A14 known-failures rule, commit pathspecs).
- **Context.** Phase 1 replaces the two-query alpha-hybrid retrieval with one prelude plus one search statement (dense + FTS + fusion in SQL). It also promotes filter columns, adds OR-FTS with a stoplist and a hosted-reranker package with timeout, retry and breaker, and fixes the filter bugs F6/F7. Under D12 nothing calls OpenAI, a rerank vendor or EDGAR, and nothing seeds. Every ranking change sits behind `FUSION`/`FTS_MODE`/`RERANK_PROVIDER`/`RERANK_FLOOR`, with defaults that reproduce Phase 0. All quality checks move to one final measurement session. This plan orders that work into commits of ≤300 changed lines with STOP points. Where the spec's wording cannot be followed as written, "Ambiguities and spec conflicts" says what the plan does instead.
- **Decided at plan review (2026-12-10):**
  - Step 1 records Phase 0 cross-check values in the spec, because the "TBD from baseline.md" placeholders were removed in `9488d5b`.
  - The S0 gate blocks the network with an uncommitted scratchpad pytest plugin.
  - S1 creates a minimal `tests/evals/test_e2e_mocked.py`, so the offline smoke check exists from S1 on. S6 and S7 extend it.
- **Revision 2 (2026-12-11), from your review:**
  1. The network guard also blocks async connects (Proactor `ConnectEx`, `sock_connect`, `create_connection`) and `getaddrinfo`.
  2. New step E0 adds the figure_match precision guard (plan amendment A25).
  3. Diff checks use `9488d5b` as base, not `main`.
  4. The S2-3 seed check runs under netblock.
  5. Manual check 3 simulates the missing extra instead of uninstalling it.
  6. `check_results --retrieval-only` lands in S1-4.
  7. Step 1 reads baseline.md's SHA from git.
  8. The deferred measurements get a budget gate.
- **Revision 3 (2026-12-11), from your review.** A18–A20 were accepted. Answers to the three questions were folded in.
  - **S1-6:** embedding-only endpoint settings (`EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY`, `EMBEDDING_MODEL_ID`) and `EMBEDDING_BATCH_SIZE`.
  - **S1-7:** a query-embedding cache, `--embed-cache`.
  - **S1-8:** the `embed_parity` tool.
  - **Steps J-1 and J-2:** external-judge mode.
  - **Deferred measurements:** rewritten for $0 retrieval. Embeddings go through GitHub Models, M4 runs on Voyage's free tier plus local, and the only paid item is one `run_answers`.
- **Amendment A30 (2026-12-11): the model migration.** It happens on a separate branch, `fix/model-migration`, and is merged to `main` before Phase 1 ends.
  - Scope checks diff against `$BASE` (see Conventions), not `9488d5b`.
  - The cost table uses `gpt-6-luna`.
  - The final session's answers run becomes the new answers baseline.
  - Details are in A30.
- **Amendment A31 (2026-12-12), from the G-S0 review.** Two steps are added: S0-3 (stale `test_document_status_stream.py` fixtures, tests only) and F1 (ingestion temp-file cleanup, an app fix, right after S1-1). Details are in A31.
- **Amendment A32 (2026-12-13), from the STOP-MIG-1 review.** The `0012` backfill writes `NULLIF(upper(btrim(d.ticker, E' \t\r\n')), '')`, so an empty or whitespace ticker (space, tab, CR, LF) becomes NULL, as ingestion's `.strip()` does (req 70). The S2-1 round trip adds rows with empty, space-only, tab-only and newline-only tickers that must end up NULL. Details are in A32.

## Conventions
- **Location.** Everything happens in worktree `C:\Users\KIIT0001\Desktop\fincopilot-rag-p1`, branch `rag/p1-retrieval`, as one sequential session with no terminal lanes. Python runs from `backend\` with `venv\Scripts\activate` (Python 3.11.9). Git runs from the worktree root, and paths in this plan are relative to it.
- **Scratchpad.** `$S = "C:\Users\KIIT0001\AppData\Local\Temp\claude\s\116167788492\scratchpad"`. It holds gate logs and `$S\netblock\` (see below). Nothing in it is committed. If a reboot clears it, recreate it from this section.
- **Network block.**
  - From S1-1 on, `tests/conftest.py`'s guard (req 91e) is active in every pytest run.
  - Before that, and for CLI runs, `$S\netblock\` has two files:
    - `netblock.py`: an `install()` function that allows only `127.0.0.0/8`, `::1`, `localhost` and AF_UNIX, and raises `RuntimeError("network access blocked (D12): <host>")` for anything else. It also works as a pytest plugin. It wraps every connect path:
      - **sync and selector-loop async:** `socket.socket.connect` and `connect_ex`. `SelectorEventLoop.sock_connect` ends in `sock.connect`.
      - **name resolution:** `socket.getaddrinfo` refuses any non-loopback host, whether a name or a literal. `loop.getaddrinfo` looks up `socket.getaddrinfo` at call time, so asyncio, anyio, httpx and asyncpg resolution are all covered, and DNS queries for outside hosts are blocked.
      - **asyncio:** `asyncio.BaseEventLoop.create_connection` and `sock_connect` check the address before delegating.
      - **Windows Proactor:** `asyncio.windows_events.IocpProactor.connect` (the `ConnectEx` path) and `ProactorEventLoop.sock_connect`. `ConnectEx` bypasses `socket.connect`.
    - `sitecustomize.py`: imports `netblock` and calls `install()`.
  - Usage: `$env:PYTHONPATH="$S\netblock"`. pytest also loads `-p netblock` for S0. Any Python process (CLI smoke) gets the guard through `sitecustomize`.
  - The conftest guard of S1-1 wraps the same set of functions. Postgres (`localhost:5432`, container `fincopilot-20-postgres-1`) and Redis are loopback.
- **Dummy keys for every pytest and CLI run** (S1-1 sets them in conftest for pytest): `$env:OPENAI_API_KEY="sk-dummy-offline"; $env:VOYAGE_API_KEY="dummy-voyage"; $env:COHERE_API_KEY="dummy-cohere"; $env:LANGCHAIN_TRACING_V2="false"`. Env vars beat `.env` in pydantic-settings.
- **Step-own tests.** A step's verification runs its own test files under the guard. "Pass" means exit 0, `N passed`, 0 failed and 0 errors.
- **GATE procedure** (from `backend\`; `<id>` names the gate):
  ```
  python -m pytest -q -rfE | Tee-Object -FilePath $S\gate-<id>.txt        # S0: add -p netblock, PYTHONPATH as above
  $got   = Select-String -CaseSensitive -Path $S\gate-<id>.txt -Pattern '^(FAILED|ERROR) (\S+)' | % { $_.Matches[0].Groups[2].Value } | Sort-Object -Unique
  $known = Get-Content tests\known_failures.txt | ? { $_ -and $_ -notmatch '^\s*#' }
  Compare-Object @($known) @($got) | ? SideIndicator -eq '=>'
  ```
  Pass: the last command prints nothing, and the log has no collection error.
  - `-CaseSensitive`: `Select-String` ignores case by default, and the pattern must match only pytest's upper-case `FAILED`/`ERROR` summary lines, not captured log text.
- **Step-end check** (req 2; after every S-step from S1 on, not a STOP):
  1. The GATE procedure.
  2. `python -m pytest tests/evals/test_e2e_mocked.py -q` passes (the offline smoke inside the synthetic corpus).
  3. From S2-3 on, also CLI SMOKE.
- **CLI SMOKE** (from S2-3; against the copy, never `fincopilot`):
  ```
  $env:PYTHONPATH="$S\netblock"
  $env:DATABASE_URL = ((Get-Content .env | Select-String '^DATABASE_URL=').Line.Split('=',2)[1]) -replace '/fincopilot$','/fincopilot_p1_eval'
  if (-not $env:DATABASE_URL.EndsWith('/fincopilot_p1_eval')) { throw 'wrong DB' }
  python -m evals.run_retrieval --smoke --offline --no-trace
  python -m evals.check_results --retrieval-only --smoke --retrieval <written retrieval-smoke-*.json>
  ```
  - Pass: `run_retrieval` exits 0 and the file has `config.offline = true`. `check_results --retrieval-only` exits 1 and prints exactly one failure, the offline rejection. Any other printed failure fails the check.
  - After each run, `Remove-Item Env:DATABASE_URL, Env:PYTHONPATH`.
- **Scope-check base (A30).** Every "must be empty" diff check computes its base at the moment it runs, never ahead of time:
  ```
  git fetch origin main
  $BASE = git merge-base HEAD origin/main
  git diff $BASE -- <paths>
  ```
  - **Why:** once Phase 1 is rebased onto a `main` that contains `fix/model-migration`, a diff from `9488d5b` would show the migration's own `backend/app/agent` changes. Phase 1's own commits must still never touch `backend/app/agent`.
  - **Cross-check:** `git log --oneline $BASE..HEAD -- <paths>` must list no commit. If it lists any, the commit subjects show whether a Phase 1 commit touched those paths, which is a fail, or whether `$BASE` is older than expected (see A30.4).
  - `git fetch` is a git call, not an API call, and is allowed.
- **Alembic safety.** `alembic/env.py` reads only `os.getenv("DATABASE_URL")` and otherwise defaults to `…/fincopilot`, the dev DB. It does not read `.env`. So:
  - Every alembic command in this plan is preceded by the `DATABASE_URL` line and the `EndsWith` check above.
  - No alembic command is ever run against `fincopilot`.
- **Commits.**
  - `git add <paths>`, then:
    ```
    git commit -m "<subject>" -m "<body: test counts; offline smoke result files>" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" -- <same paths>
    ```
  - The body is required by req 8: `tests: N passed, K known failures (unchanged)` plus the e2e/CLI smoke result file paths.
  - Each step below lists the subject and paths; the add/commit lines are implied by this template.
- **Sizes.** `[~N]` is the estimated changed lines (insertions + deletions). If a step's real diff (`git diff --stat`) exceeds 300, it is split at the named split point before committing.
- **File marks.** C = create, E = edit, D = delete.
- **Schema versions** (req 89): S1 → 2, S3 → 3, S5 → 4, S7 → 5. Exactly one commit per S-step changes required output keys.
  - The config keys added after S1-3 (`offline`, `embedding_base_url_host`, `EMBEDDING_BATCH_SIZE`, `embed_cache`) are written from their own step on. They become **required in schema 3** (S3-6). Extra keys are already tolerated.
  - The answers file has its own `SCHEMA_VERSION`, bumped once in step J.

---

## Setup (on approval)
- Save this plan as `docs/specs/retrieval-v2-plan.md`.
- **Commit:** `docs(plan): RAG Phase 1 retrieval v2 implementation plan`, with `git add docs/specs/retrieval-v2-plan.md`.

## Pre-flight (no commit)
1. `git status --porcelain` is empty, and `git log -1 --format=%h` is `9488d5b` or the setup commit.
2. `Test-Path "$env:LOCALAPPDATA\Temp\data-gym-cache\9b5ad71b2ce5302211f9c61530b329a4922fc6a4"` is `True`. This is tiktoken's cl100k_base cache, which `tests/test_ingestion_task.py` needs offline.
3. Create `$S\netblock\` as described. Self-check with `$env:PYTHONPATH="$S\netblock"`. Each of the following raises the netblock `RuntimeError`:
   - `python -c "import urllib.request as u; u.urlopen('https://example.com')"`
   - `python -c "import asyncio, httpx; asyncio.run(httpx.AsyncClient().get('https://example.com'))"`. Python 3.11's default loop on Windows is Proactor.
   - `python -c "import asyncio; asyncio.run(asyncio.open_connection('1.1.1.1', 443))"`. This exercises the `ConnectEx` path.

   These succeed:
   - `python -c "import socket; socket.create_connection(('127.0.0.1',5432)).close()"`
   - `python -c "import asyncio; asyncio.run(asyncio.open_connection('localhost', 5432))"`
4. `docker ps` shows `fincopilot-20-postgres-1` up.

---

## Step 1 (P1-0): Phase 0 cross-check values in the spec
- **Files:** E `docs/specs/retrieval-v2.md`.
  - First read the SHAs, without hardcoding them:
    - `git log -1 --format=%h -- docs/evals/baseline.md` gives the commit that recorded the baseline (today `9fa94fd`).
    - The run SHA is read from `baseline.md`'s "All runs are on git SHA …" line.
  - Under **Baseline numbers**, add a sub-list "Phase 0 cross-check values (from `docs/evals/baseline.md` at commit `<git log result>`; runs on SHA `<from that file>`; golden v1, 52 answerable)":
    - Hit@5 0.558, MRR@5 0.485, nDCG@5 0.504, evidence_coverage@5 0.625;
    - pool Recall@50 0.875, vector coverage@50 0.962, FTS coverage@50 0.279, merged coverage@50 0.962;
    - run-to-run |Δ| 0.000;
    - `hnsw_ef_search` 40, `explain.uses_hnsw` false, pgvector 0.8.2, `ann_truncated_count` 0;
    - **nDCG@10: not measured in Phase 0.**
  - M1's decision rule names these @5 values.
- **Depends on:** Setup. **Req:** Baseline-numbers line; M1 decision rule.
- **Verify:**
  - `git diff --stat` touches only the spec.
  - Each number equals `baseline.md` lines 82–92 (`ann_truncated_count` is line 92), 45–46 (`hnsw_ef_search`, `pgvector_version`) and 59 (`explain.uses_hnsw`). Check with `Select-String docs\evals\baseline.md -Pattern '0\.558|0\.485|0\.504|0\.279|0\.875|0\.962'`.
- **Commit:** `docs(spec): record Phase 0 cross-check values for retrieval v2 M1` — `docs/specs/retrieval-v2.md` [~25]

---

## S0: test debt (D11; tests only, never app code)

### S0-1: ingestion task tests (4)
- **Files:** E `backend/tests/test_ingestion_task.py`, E `backend/tests/known_failures.txt` (remove the 4 `test_ingestion_task.py` lines).
- **Depends on:** P1-0. **Req:** 4, D11.
- **Verify:**
  - `$env:PYTHONPATH="$S\netblock"; python -m pytest tests/test_ingestion_task.py -q -p netblock` passes (8 tests).
  - `git diff --stat` shows only these two files, with no `backend/app` path.
  - Any test that exposes an app defect stays listed under `# app defect, see S0-1 commit`, and the defect is described in the commit body.
- **Commit:** `test: fix stale ingestion task tests (S0)` [~60]

### S0-2: documents API tests (8)
- **Files:** E `backend/tests/test_documents_api.py`, E `backend/tests/known_failures.txt` (remove the 8 lines).
  - Likely causes: `RetrieveDebugRequest` now requires `conversation_id`, and `Document` needs `conversation_id`. Confirm by running the tests first.
- **Depends on:** S0-1. **Req:** 4, D11.
- **Verify:** `python -m pytest tests/test_documents_api.py -q -p netblock` passes, and the diff is tests only.
- **Commit:** `test: fix stale documents API tests (S0)` [~80]

### S0-3: document status stream tests (A31; after G-S0)
- **Files:** E `backend/tests/test_document_status_stream.py`, E `backend/tests/known_failures.txt` (remove the entries this step fixes).
  - `TestStreamDocumentStatus`: `documents.conversation_id` is a NOT NULL FK, so `_make_doc` creates the document inside a conversation of its owner (same helper pattern as S0-2).
  - `TestPublishStatus`: the task now takes `file_type` and `conversation_id`, so the `apply(args=…)` calls pass them.
  - Scope rule: fixture-only and ≤ ~100 lines. Any test that needs an app change stays listed, and the commit body says why.
- **Depends on:** G-S0. **Req:** 4, D11, A31.
- **Verify:** `$env:PYTHONPATH="$S\netblock"; python -m pytest tests/test_document_status_stream.py -q -p netblock` passes, and `git diff --stat` shows only the two files.
- **Commit:** `test: fix stale document status stream tests (S0)` [~40]

### ⛔ STOP G-S0: network-blocked full suite
- Run the GATE procedure with `-p netblock` and `$env:PYTHONPATH="$S\netblock"`.
- Pass: no failure or error outside `known_failures.txt`, which now has 28 entries (40 lines minus 12).
- Review: the S0 diffs, any `# app defect` entries, and the gate log `$S\gate-S0.txt`.

---

## S1: nDCG@10, offline mode, network guard

### S1-1: test-suite network guard
- **Files:**
  - E `backend/tests/conftest.py`.
    - At the very top, before any `app` import, set dummy `OPENAI_API_KEY`/`VOYAGE_API_KEY`/`COHERE_API_KEY` and `LANGCHAIN_TRACING_V2=false` in `os.environ`.
    - Add an autouse session fixture that wraps the same set as netblock and restores it at teardown: `socket.socket.connect`/`connect_ex`, `socket.getaddrinfo`, `asyncio.BaseEventLoop.create_connection`/`sock_connect`, and on win32 `IocpProactor.connect` and `ProactorEventLoop.sock_connect`.
    - It allows loopback and Unix sockets only.
  - C `backend/tests/test_network_guard.py`.
- **Depends on:** G-S0. **Req:** 91e.
- **Tests:** `test_network_guard_blocks_outbound`, parametrised. These raise the guard error:
  1. sync `urllib.request.urlopen("https://example.com")`;
  2. `httpx.Client().get("https://example.com")`;
  3. `await httpx.AsyncClient().get("https://example.com")`;
  4. `await asyncio.open_connection("1.1.1.1", 443)` on the suite's selector loop;
  5. the same call on a fresh `asyncio.ProactorEventLoop()` (win32 only; the `ConnectEx` path);
  6. `socket.getaddrinfo("example.com", 443)`.

  These still work:
  - an asyncpg query to `fincopilot_test` on `localhost` through the `db` fixture;
  - `asyncio.open_connection("127.0.0.1", 5432)` on a Proactor loop.
- **Verify:**
  - `python -m pytest tests/test_network_guard.py -q` passes, with all 8 cases.
  - The GATE procedure, without the plugin, passes. This proves no currently passing test needed the network.
- **Commit:** `test: block outbound network (sync, async, Proactor, DNS) in the test suite (D12)` — `backend/tests/conftest.py backend/tests/test_network_guard.py` [~160]

### F1: ingestion temp-file cleanup (A31; app fix, right after S1-1)
- **Files:** E `backend/app/tasks/ingestion.py`, E `backend/tests/test_ingestion_task.py`, E `backend/tests/known_failures.txt` (remove the 2 `# app defect, see S0-1 commit` entries and their comment).
  - The uploaded temp file is deleted when the task succeeds, fails with a non-retryable error, or fails on its final retry.
  - It is kept only when a retryable error will be retried, because the retry reads the file.
  - One cleanup path: a `should_delete` flag that starts true and is cleared only on the retry path, and the `finally` block deletes the file when the flag is set. No scattered deletes.
- **Depends on:** S1-1. **Req:** A31.
- **Tests:** `test_tmp_file_deleted` and `test_tmp_file_deleted_on_failure` pass; new `test_tmp_file_kept_when_retrying` (a retryable embedding error with retries left raises `Retry` and leaves the file). The task body is called directly, as the existing tests do; no Celery broker.
- **Verify:** `python -m pytest tests/test_ingestion_task.py -q` passes under the S1-1 guard, then the GATE procedure.
- **Commit:** `fix(ingestion): always clean up temp upload file except before a retry` — `backend/app/tasks/ingestion.py backend/tests/test_ingestion_task.py backend/tests/known_failures.txt` [~60]
- **After it passes (no commit):** list the `tmp*.pdf` files in `%TEMP%` that the ingestion tests left behind (name, size, time), then delete exactly those with literal paths. Nothing else in `%TEMP%` is touched.

### E0: figure_match precision guard (plan amendment A25; evals only)
- **Rule (A25).** Implicit scales (A24's `IMPLICIT_SCALES`) apply to an extracted number only when it has **≥3 significant digits** or a **`$` sign**. Significant digits are the digits from the first non-zero digit on, with separators ignored, so `1,653` has 4, `4.7` has 2 and `4,000` has 4.
  - A number with a scale word keeps its explicit scale, as today.
  - A percentage is never scaled and matches only `pct` figures, as today.
  - Year-like integers are unchanged.
  - Any other number matches only at its stated scale, with the existing tolerance.
  - How this reading follows from your wording is in A19.
- **Files:**
  - E `backend/evals/evaluators.py`: an eligibility check in `number_matches` before `IMPLICIT_SCALES`, plus a significant-digit count on `ExtractedNumber`. Its docstring cites A25.
  - E `backend/tests/evals/test_evaluators.py`.
  - E `docs/specs/rag-eval-harness-plan.md`:
    - Add amendment **A25** (rule, tests, baseline effect).
    - Mark A24's "Follow-up (not committed): low-precision guard" as superseded by A25.
  - E `docs/evals/baseline.md`:
    - The answers baseline notes "figure_match 0.700 was scored under the pre-A25 rule".
    - Add the re-score result below, or "re-score deferred to the final session (A25)".
- **Depends on:** S1-1, because the re-score runs under the guard.
- **Req:** plan amendment A25 (not a retrieval-v2 requirement). It touches no retrieval code, so D2 does not apply.
- **Tests (X9):**
  - `"4"` does not match a `count` or `usd` figure of 4,000,000; previously the ×1e6 candidate accepted 3.5–4.5M.
  - `"4"` matches a `count` of 4.
  - `"4 million"` matches 4,000,000.
  - The q045/q050 thousands-table strings (`test_evaluators.py:116-117`) still match.
  - `"15,550 employees"` still matches 15,550,000 (line 118).
  - `"4.7 (millions of oil-equivalent barrels daily)"` (line 122) still matches. If the extractor does not read that parenthetical as a scale word, the test changes and the change is named in the commit body.
  - `"$4.7"` matches a `usd` of 4.7e9, because the `$` makes it eligible.
  - `"4%"` matches a `pct` of 4.0 and does not match a `count` of 4,000.
  - `"$4"` matches a `usd` of 4e9.
- **Offline re-score** (no judge, no API, run under the guard: `$env:PYTHONPATH="$S\netblock"`).
  - **Source.** The saved file `..\fincopilot-rag\backend\evals\results\answers-20261209T194854Z-409b11b.json` holds the answer text (`final_output`) and `rag_used` per example, but **not** the expected figures. Those are in `backend/evals/golden/v1.jsonl` (`key_figures`). The file's `config.golden_sha256` (`836d2c5e…`) equals today's SHA-256 of `v1.jsonl` (checked on 2026-12-11), so the golden file is the run's exact figure source (A18).
  - **Run it only if:**
    1. the SHA still matches when E0 runs; and
    2. before `evaluators.py` is edited, a `python -c` that calls `figure_match(final_output, key_figures, rag_used)` for every example reproduces every recorded `scores.figure_match` exactly, and the 0.700 rate over the same examples, with the same `n/a`, errored and denominator rules as `run_answers.summarise`.
  - **Then:** after the edit, the same command gives the A25 value. `baseline.md` records it as "figure_match re-scored offline (A25): X (was 0.700)", with the per-question flips.
  - **Otherwise:** `baseline.md` says the re-score is deferred to the final session.
  - `figure_recall` is not re-scored.
- **Verify:**
  - `python -m pytest tests/evals/test_evaluators.py tests/evals/test_run_answers.py tests/evals/test_check_results.py -q` passes.
  - `git diff --stat` shows only `backend/evals/`, `backend/tests/evals/` and the two docs, with no `backend/app` path.
- **Commit:** `feat(evals): figure_match precision guard for implicit scales (A25)` — `backend/evals/evaluators.py backend/tests/evals/test_evaluators.py docs/specs/rag-eval-harness-plan.md docs/evals/baseline.md` [~150]

### S1-2: embedding injection point and fake_embed
- **Files:**
  - E `backend/app/services/retrieval.py`: module-level `async _embed_query(query) -> list[float]` makes the OpenAI call. `_retrieve` calls it, and line 319 uses `_EMBEDDING_MODEL`.
  - E `backend/evals/common.py`: import `_EMBEDDING_MODEL` and drop its own copy.
  - C `backend/evals/fakes.py` (`fake_embed` only).
  - C `backend/tests/evals/test_fakes.py`.
  - E `backend/tests/evals/test_common.py`.
- **Depends on:** E0. **Req:** 48, 91a, 91c (embed part), 3. **Tests:** test_fakes (`fake_embed` deterministic, unit length, 1536-dim, higher cosine for shared tokens).
- **Verify:**
  - `python -m pytest tests/evals/test_fakes.py tests/evals/test_common.py tests/test_retrieval_service.py tests/test_retrieval_tracing.py tests/test_documents_api.py -q` passes. Retrieval behaviour is unchanged, and `test_retrieve_no_chunks`'s `openai.AsyncOpenAI` patch still applies.
  - `git grep -n "text-embedding-3-small" -- backend/app/services backend/evals` shows one definition only.
- **Commit:** `feat(retrieval): add _embed_query injection point and fake_embed (D12)` [~150]

### S1-3: top_k=10 call, headline_k10 and schema 2
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/evals/check_results.py`, E `backend/tests/evals/test_run_retrieval.py`, E `backend/tests/evals/test_check_results.py`.
  - `run_retrieval`: the third call `top_k=10, return_trace=True`; `k10` per question; `headline_k10` in `summary` and `by_category`; the Markdown "Headline (top_k=10)" table; console `ndcg@10`; `SCHEMA_VERSION = 2`.
  - `check_results`: required keys per schema version (v1 and v2).
- **Depends on:** S1-2. **Req:** 72, 73, 74, 89, 95 (timings recorded), 3.
- **Tests:**
  - A spy shows exactly one k5 call (no `return_trace`), one k10 call and one k50 call, each with trace, per answerable question.
  - The k10 JSON shape.
  - The Markdown section order.
  - check_results accepts a schema-1 fixture and a schema-2 file, and rejects a v2 file without `headline_k10`.
- **Verify:** `python -m pytest tests/evals/test_run_retrieval.py tests/evals/test_check_results.py -q` passes.
- **Commit:** `feat(evals): add top_k=10 pass with nDCG@10 headline (schema 2)` [~250]. Split point: the check_results part goes in its own commit.

### S1-4: --offline
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/evals/common.py`, E `backend/evals/check_results.py`, plus their tests.
  - `run_retrieval --offline` patches `retrieval._embed_query = fake_embed`, records `config.offline = true` (req 81, S1 key) and prints `offline: fake embeddings and reranker; metrics are not meaningful`.
  - `check_results` rejects `offline` files as smoke or baseline runs.
  - `check_results --retrieval-only` makes `--answers` unnecessary, checks only the retrieval file, and is rejected with exit 2 if `--answers` is also given.
- **Depends on:** S1-3. **Req:** 91d, 81 (S1), 91c, A8.
- **Tests:**
  - The `--offline` file has `config.offline = true`.
  - The `openai.AsyncOpenAI` constructor, patched to raise, is never called.
  - check_results rejects the file.
  - X10 for `--retrieval-only`:
    - a valid retrieval file exits 0;
    - an offline file exits 1 with exactly one failure line;
    - adding `--answers` exits 2;
    - without the flag, a missing `--answers` still exits 2.
- **Verify:** the same two test files pass.
- **Commit:** `feat(evals): add run_retrieval --offline and check_results --retrieval-only` [~200]. Split point: `--retrieval-only` and its tests go in their own commit.

### S1-5: minimal mocked end-to-end smoke
- **Files:** C `backend/tests/evals/test_e2e_mocked.py`.
  - **Setup per 108a:** a synthetic corpus in `fincopilot_test` with 3 documents (AAPL 10-K, AAPL 10-Q, MSFT 10-K) and about 40 chunks with designed term overlaps, embedded with `fake_embed`, plus a `tmp_path` manifest and a 4-question golden file (3 answerable, 1 unanswerable).
  - One case: `run_retrieval.run(--smoke --offline, explicit paths, session_factory=test factory)` exits 0, and the file has `config.offline = true`. `check_results.main(["--retrieval-only", "--smoke", "--retrieval", <file>])` returns 1 with only the offline rejection.
- **Depends on:** S1-4. **Req:** 2 (smoke mechanism), 108a (setup), 106 (partial).
- **Verify:** `python -m pytest tests/evals/test_e2e_mocked.py -q` passes.
- **Commit:** `test(evals): add mocked end-to-end offline smoke run` [~220]

### S1-6: configurable embedding endpoint
The steps are numbered so that the cache's key inputs (model id, host) exist before the cache does: endpoint S1-6, cache S1-7, parity tool S1-8.
- **Files:**
  - E `backend/app/config.py`. All defaults reproduce today's behaviour:
    - `EMBEDDING_BASE_URL: str = ""` (empty means the SDK default, `api.openai.com`);
    - `EMBEDDING_API_KEY: str = ""` (empty means `OPENAI_API_KEY`);
    - `EMBEDDING_MODEL_ID: str = "text-embedding-3-small"`;
    - `EMBEDDING_BATCH_SIZE: int = 200`.
  - E `backend/app/services/retrieval.py`: `_embed_query` builds `AsyncOpenAI(api_key=<embedding key>, base_url=<EMBEDDING_BASE_URL or None>)`, with model `EMBEDDING_MODEL_ID`. `_EMBEDDING_MODEL` now reads the setting (A22).
  - E `backend/app/tasks/ingestion.py`: the sync embedder uses the same three settings, and `BATCH_SIZE = settings.EMBEDDING_BATCH_SIZE`.
  - E `backend/evals/common.py`:
    - The snapshot gains `embedding_model` (= `EMBEDDING_MODEL_ID`), `embedding_base_url_host` (host only, never the full URL; `api.openai.com` when empty) and `EMBEDDING_BATCH_SIZE`.
    - `SECRET_SETTINGS` gains `EMBEDDING_API_KEY`.
    - These keys are written from now on and become required in schema 3 (S3-6; see Conventions).
  - Tests: E `backend/tests/test_ingestion_task.py`, E `backend/tests/evals/test_common.py`, and C `backend/tests/test_embedding_settings.py`.
- **Not touched:** the chat-model clients (router, planner, synthesizer and the others). `OPENAI_BASE_URL` is never read or set by this plan, and the paid `run_answers` uses the app's real OpenAI models.
- **Depends on:** S1-5. **Req:** your revision 3 item 2; 48 (amended, A22); 3. No live call.
- **Tests (X11):**
  - With defaults, the mocked `AsyncOpenAI`/`OpenAI` constructors get no `base_url` and the OpenAI key, and the model is `text-embedding-3-small`.
  - With overrides, they get the configured URL, key and model.
  - With 450 mocked chunks and `EMBEDDING_BATCH_SIZE=80`, ingestion makes 6 embedding calls.
  - The snapshot has the three keys and the host only. `EMBEDDING_API_KEY` is redacted.
- **Verify:**
  - `python -m pytest tests/test_embedding_settings.py tests/test_ingestion_task.py tests/evals/test_common.py tests/test_retrieval_service.py -q` passes.
  - `git grep -n "text-embedding-3-small" -- backend/app backend/evals` shows only the `config.py` default.
- **Commit:** `feat(embeddings): configurable embedding endpoint, key, model and batch size` [~220]

### S1-7: query-embedding cache
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/tests/evals/test_run_retrieval.py`, E `backend/evals/results/.gitignore` (only if the default path needs an entry).
  - **`--embed-cache <path>`.** The documented location is `evals/results/embed-cache.json`, inside the gitignored `results/`.
  - **File format.**
    - A header with `version`, `embedding_model_id`, `base_url_host` and `dims`.
    - `entries: {sha256(text): vector}`. The question text itself is never stored.
  - **Key.** `sha256(question or replay query text)` together with `EMBEDDING_MODEL_ID` and the base-URL host, both checked against the header.
  - **Mismatch is refused.** A header whose model id, host or dims differ from the current settings, or a corrupt file, exits 2 before any call.
  - **Miss.** A cache miss calls `_embed_query` once per unique text. The vector is stored and the file is flushed atomically after each miss, so an aborted run keeps what it paid for.
  - **Hit.** A hit makes no call.
  - `--embed-cache` together with `--offline` exits 2.
  - **Config.** `config.embed_cache = {path, hits, misses, source_host}`, or `null` without the flag.
- **Depends on:** S1-6. **Req:** your revision 3 item 1; 3. No live call: tests only.
- **Tests (X12), all mocked:**
  - A full-hit run makes **zero `_embed_query` calls** (spy).
  - A cold run makes exactly one call per unique question and writes them.
  - A second run is a full hit, with `hits` equal to the call count.
  - A model-id mismatch, a host mismatch, a dims mismatch and a corrupt file each exit 2 with no call.
  - `--offline` together with the flag exits 2.
  - Replay mode uses the cache.
  - The cache file contains no question text and no key.
- **Verify:**
  - `python -m pytest tests/evals/test_run_retrieval.py -q` passes.
  - `git check-ignore backend/evals/results/embed-cache.json` prints the path.
- **Commit:** `feat(evals): add run_retrieval --embed-cache for query embeddings` [~250]

### S1-8: embed_parity tool
- **Files:** C `backend/evals/embed_parity.py`, C `backend/tests/evals/test_embed_parity.py`.
  - `python -m evals.embed_parity --n 5 [--manifest PATH]` reads `n` chunks of the manifest's conversation in a fixed order (`chunk_index`, `id`).
  - It embeds their content through the configured endpoint (S1-6) and prints each cosine against the stored vector.
  - It exits 0 only if all are ≥ 0.999, and 1 otherwise. It exits 2 on config or DB errors.
  - It is read-only and never writes to the DB.
- **Depends on:** S1-7. **Req:** your revision 3 item 3 (the parity check). No live call: tests only.
- **Tests (X13), mocked embedder on the synthetic corpus:**
  - Identical vectors give exit 0.
  - One perturbed vector with cosine 0.99 gives exit 1 and names the chunk id.
  - A wrong-length vector gives exit 2.
  - A SQL spy shows no write statement.
- **Verify:** `python -m pytest tests/evals/test_embed_parity.py -q` passes.
- **Commit:** `feat(evals): add embed_parity check for alternate embedding endpoints` [~130]

**S1 step-end check** (GATE procedure plus e2e).

---

## S2: migration, model, ingestion

### ⛔ STOP-MIG-1: before the first Alembic run (scratch DB)
Review `0012` and `test_migrations.py` before running them. The test must refuse any database name not matching `^fincopilot_migtest_[0-9a-f]{8}$`, pass `DATABASE_URL` to the subprocess explicitly, and drop the scratch DB in `finally`.

### S2-1: migration 0012 and round-trip test
- **Files:** C `backend/alembic/versions/0012_chunk_filter_columns.py`, C `backend/tests/test_migrations.py`.
  - Upgrade: columns; per-document backfill in `autocommit_block` that logs counts (ticker through `NULLIF(upper(btrim(d.ticker, E' \t\r\n')), '')`, A32); `CREATE INDEX CONCURRENTLY IF NOT EXISTS`, following the `0007:64-70` pattern.
  - Downgrade: drop the index, then `form_type`, then `ticker`.
  - Round trip: `upgrade 0011` → insert documents and chunks (tickers `" aapl "`, NULL, `""`, `"   "`, `"\t\t"` and `"\r\n"`; A32) → `upgrade head` (backfill checked) → `downgrade 0011` (columns and index gone) → `upgrade head` → drop the DB. Without `CREATEDB` the test is skipped with that reason (R8).
- **Depends on:** S1 check, STOP-MIG-1. **Req:** 65, 66, 67, 68, D7.
- **Verify:**
  - `python -m pytest tests/test_migrations.py -q -rs` passes, or is skipped with the CREATEDB reason. If skipped, run the manual round trip on a scratch DB with `docker exec` and put the commands and output in the commit body.
  - `$env:DATABASE_URL=<scratch>; alembic heads` prints a single head `0012`.
  - `docker exec fincopilot-20-postgres-1 psql -U <db user> -lqt` shows no leftover `fincopilot_migtest_*`.
- **Commit:** `feat(db): add 0012 chunk ticker/form_type columns with backfill and index` [~230]

### S2-2: ORM, ingestion and the seed schema check
- **Files:**
  - E `backend/app/models/document.py`: `DocumentChunk.ticker`, `form_type` (existing enum, `create_type=False`, `values_callable`) and the index in `__table_args__`.
  - E `backend/app/tasks/ingestion.py`: writes `ticker` (stripped, upper-case or None) and `form_type`.
  - E `backend/tests/test_ingestion_task.py`.
  - E `backend/evals/seed_corpus.py`: `schema_problems` requires both columns and the index.
  - E `backend/tests/evals/test_seed_corpus.py`.
- **Depends on:** S2-1. **Req:** 69, 70, 71, 83, 3. **Tests:** `test_ingestion_writes_filter_columns`; at-head check exits 2 without the columns or the index.
- **Verify:**
  - `python -m pytest tests/test_ingestion_task.py tests/evals/test_seed_corpus.py tests/test_retrieval_service.py -q` passes.
  - Req 71: `git grep -nE "\.(ticker|doc_type)\s*=" -- backend/app` shows only ingestion-time writes. Any post-ingestion writer found is listed at the S2 check, and chunks are updated in the same transaction.
- **Commit:** `feat(ingestion): write ticker/form_type on chunks; seed schema check` [~200]

### ⛔ STOP-MIG-2: before creating and migrating fincopilot_p1_eval
Confirm that the source is `fincopilot`, the seeded Phase 0 DB, and that it is read-only here. Confirm that nothing will touch `fincopilot` itself.

### S2-3: Phase 1 eval DB copy (manual, no commit)
1. `docker exec fincopilot-20-postgres-1 createdb -U <db user> fincopilot_p1_eval`.
2. `docker exec fincopilot-20-postgres-1 sh -c "pg_dump -U <db user> -Fc fincopilot | pg_restore -U <db user> -d fincopilot_p1_eval --no-owner"`.
3. Set the DATABASE_URL line and its check (Conventions), then run `alembic current`, which shows `0011`, then `alembic upgrade head`.
4. Manual verification 1:
   - `\d document_chunks` shows both columns and `ix_document_chunks_conv_ticker_form`.
   - `SELECT count(*) FROM document_chunks WHERE ticker IS NULL` returns the number of chunks whose document has no ticker (288 on `fincopilot`, A32.5), and the A32.5 consistency check returns 0.
   - Seed check under the guard: `$env:PYTHONPATH="$S\netblock"`, the copy's `DATABASE_URL` and its `EndsWith` check, then `python -m evals.seed_corpus seed`.
     - `seed_corpus` has no verify-only subcommand: its subcommands are only `resolve` and `seed [--reset] [--smoke]`, and `seed` is a no-op once seeded.
     - The guard makes any EDGAR download fail at once.
     - Pass: it reports already seeded and the manifest verifies.
     - A netblock `RuntimeError` means it tried to download. Stop and report; never retry without the guard.
5. Copy the gitignored `manifest.json` and `manifest.smoke.json` from `..\fincopilot-rag\backend\evals\golden\` into `backend\evals\golden\`.
6. Run CLI SMOKE once.

**S2 step-end check** (GATE procedure, e2e, CLI SMOKE).

---

## S3: search statement, FUSION flag, filters and trace v2 (`FTS_MODE=and` only)

### S3-1: record v1 parity fixture
- **Files:** C `backend/tests/fixtures/retrieval_v1_parity.json`, C `backend/tests/test_retrieval_parity.py`.
  - The fixed corpus uses fixed UUIDs and `fake_embed` texts, built without cosine or hybrid ties (asserted).
  - It records v1's ordered ids for `top_k` 1, 5 and 10, once with an FTS match and once with FTS empty.
  - Recording runs only with `RECORD_PARITY=1`. Otherwise the test compares against the fixture.
- **Depends on:** S2 check. **Req:** 5. **Tests:** `test_linear_and_passthrough_parity_with_v1` (passes on v1).
- **Verify:** `$env:RECORD_PARITY="1"; python -m pytest tests/test_retrieval_parity.py -q`, then `Remove-Item Env:RECORD_PARITY` and run it again: it passes twice.
- **Commit:** `test(retrieval): record v1 ordering fixture for v2 parity` [~200]

### S3-2: settings, ChunkResult fields and constants
- **Files:**
  - E `backend/app/config.py`: `FUSION`, `FTS_MODE` (a validator rejects `or` until S4), `RERANK_CANDIDATES`, `RERANK_MAX`, `RERANK_MIN`.
  - E `backend/app/schemas/document.py`: `rrf_rank`, `rrf_score`, `rerank_score`, all None by default.
  - E `backend/app/services/retrieval.py`: constants `DENSE_K`, `FTS_K`, `RRF_K`, `HNSW_EF_SEARCH`; `_RERANK_CANDIDATE_MULTIPLIER` renamed `LINEAR_POOL_MULTIPLIER`.
  - E `backend/evals/common.py` (import of the renamed constant).
  - E `backend/tests/evals/test_common.py`, E `backend/tests/test_documents_api.py` (retrieve-debug returns the new nullable fields).
  - C `backend/tests/test_retrieval_settings.py`.
- **Depends on:** S3-1. **Req:** 26 (S3), 28, 28a, 47 (rename), 61, 63, 3.
- **Tests:** X1 (defaults are `linear`/`and`), X6 (`FTS_MODE=or` rejected), and the retrieve-debug field shape.
- **Verify:** `python -m pytest tests/test_retrieval_settings.py tests/test_documents_api.py tests/evals/test_common.py tests/test_retrieval_parity.py -q` passes.
- **Commit:** `feat(retrieval): add v2 fusion settings and ChunkResult score fields` [~130]

### S3-3: spans become embed/search/rerank (v1 code)
- **Files:** E `backend/app/services/retrieval.py`. `_RetrievalSpans` gets the children `retrieval.embed`, `retrieval.search` and `retrieval.rerank`; `search` carries the dense, FTS and fused counts, ids, scores and ranks. Also E `backend/tests/test_retrieval_tracing.py`.
- **Depends on:** S3-2. **Req:** 111 (shape), 100 (no text). **Tests:** `test_spans_parent_and_three_children_metadata_only` replaces the five-children test.
- **Verify:** `python -m pytest tests/test_retrieval_tracing.py tests/test_retrieval_parity.py -q` passes.
- **Commit:** `refactor(retrieval): collapse retrieval spans to embed/search/rerank` [~120]

### S3-4: trace v2 shape on v1 code, and the harness pool diagnostics
- **Files:**
  - E `backend/app/services/retrieval.py`.
    - `RetrievalTrace` v2 fields: `dense_k`/`fts_k` (`top_k×3` on v1), `rrf_k`, `rerank_candidates`, `fusion`, `fts_mode`, `fts_term_count`/`fts_terms_dropped` (None under `and`; see A10), `fused_pre_truncation_count`, `hnsw_ef_search`/`hnsw_iterative_scan` (None until S3-6).
    - `MergedCandidate` v2 (`dense_rank`, `fts_rank`, `cosine`, `fts_score`, `fts_norm`, `fusion_score`, `fusion_rank`), with the v1 fields removed.
    - A `_build_trace` helper. The v1 FTS fallback stays, but there is no `fts_error` field.
  - E `backend/evals/run_retrieval.py`: `score_k50` takes `pool_recall`/`merged_stage_coverage` from the first 50 of `trace.merged`, and `ann_truncated` uses `dense_k`; the report notes the pool size.
  - E `backend/tests/test_retrieval_tracing.py`, E `backend/tests/evals/test_run_retrieval.py`.
- **Depends on:** S3-3. **Req:** 75, 76, 78, 79, 3. No output-key change, so no schema bump.
- **Tests:** trace-v2 field tests, `test_trace_holds_no_content_or_query` extended, `score_k50` with `dense_k`, and pool from `merged`.
- **Verify:** `python -m pytest tests/test_retrieval_tracing.py tests/test_retrieval_parity.py tests/evals/test_run_retrieval.py tests/evals/test_e2e_mocked.py -q` passes.
- **Commit:** `feat(retrieval): RetrievalTrace v2 fields; harness pool diagnostics from merged` [~280]. Split point: the harness changes plus their tests go together in their own commit, after the trace change and its tests.

### S3-5: statement builders and executors (not wired)
- **Files:** E `backend/app/services/retrieval.py`, C `backend/tests/test_retrieval_statements.py`.
  - `_prelude_statement`: `set_config` for ef_search and, conditionally, iterative scan, plus the conversation tickers, in one round trip.
  - `dense_leg_statement(user_id, conversation_id, *, limit, filters)`: public, because the harness uses it.
  - `_search_statement(fusion="linear", fts_mode="and", …)`: dense and FTS CTEs with `row_number()` ranks and `id` tie-breaks, `websearch_to_tsquery` bound as a parameter, the linear fusion with window min/max `fts_norm` (1.0 when all values are equal; cosine when FTS is empty), and cosine for every fused row.
  - `_run_prelude` and `_run_search` return typed rows.
  - Filter parameters exist and are covered by tests in S3-10.
- **Depends on:** S3-4. **Req:** 35, 39, 40, 41a, 41b, 42, 43, 104 (shape).
- **Tests:** X7 builder tests on the parity corpus:
  - the dense leg order equals v1's vector stage;
  - the linear fused order equals v1's merged order;
  - the FTS-empty pool equals the dense pool;
  - the statement has no string-interpolated query text (bind params only).
- **Verify:** `python -m pytest tests/test_retrieval_statements.py -q` passes.
- **Commit:** `feat(retrieval): add single-statement dense+FTS+linear fusion builders` [~280]

### S3-6: switch retrieve to prelude + search (linear/and), harness schema 3
- **Files:**
  - E `backend/app/services/retrieval.py`.
    - A new `_retrieve_v2` (glue over S3-5): the prelude (ef_search = `max(100, dense limit)`, iterative scan if pgvector ≥ 0.8.0 with a lazy one-time detection on the injected session, req 37) plus one search statement.
    - Errors propagate. Results are capped at `RERANK_MAX` (req 30). Sort keys follow `(-score, chunk_id)`.
    - Timings keys: `embed`, `prelude`, `search`, `rerank`, `total`. `retrieval_complete` carries the S3 fields.
    - The docstring states that the transaction-local settings stay in effect until the caller's transaction ends.
    - `retrieve` calls `_retrieve_v2`. The v1 body is left dead until S3-7.
  - E `backend/evals/common.py`: `vector_statement` is replaced by `dense_leg_statement`; `_explain` runs the prelude's `set_config` in the same transaction; `config.explain` = `{dense_leg, uses_hnsw}` (A9); the S3 `RECORDED_SETTINGS` and snapshot keys (req 81, with `fts_stoplist_sha256 = null`, A4).
  - E `backend/evals/check_results.py`: the v3 keys, which also include the S1-4/S1-6/S1-7 keys `offline`, `embedding_base_url_host`, `EMBEDDING_BATCH_SIZE` and `embed_cache`. E `backend/evals/run_retrieval.py` (`SCHEMA_VERSION = 3`).
  - Tests: E `backend/tests/test_retrieval_tracing.py` (`test_fts_raises…` becomes "statement error propagates"; timings keys), E `backend/tests/evals/test_common.py`, E `backend/tests/evals/test_check_results.py`.
- **Depends on:** S3-5. **Req:** 5, 29 (positional order), 30 (cap), 35, 36, 37 (lazy), 38, 43, 44, 49, 80, 81 (S3), 89, 109 (S3 part), 3.
- **Tests:**
  - The parity test passes on v2.
  - `test_result_count_rules`: `top_k=20` gives ≤ 10 and `top_k=1` gives 1.
  - The config snapshot has every S3 key.
  - A schema-1/2/3 file each validates.
- **Verify:** the retrieval, parity, statements, eval common, check_results, run_retrieval and e2e tests pass.
- **Commit:** `feat(retrieval): single-statement retrieval (FUSION=linear default); harness schema 3` [~270]

### S3-7: remove v1 code; linear and single-session tests
- **Files:** E `backend/app/services/retrieval.py` (D the v1 `_retrieve` body, `_fts_query` and the Python alpha merge), E `backend/tests/test_retrieval_service.py`.
- **Depends on:** S3-6. **Req:** 47 (S3 part), 38, 104.
- **Tests:**
  - `test_linear_fusion_scores`.
  - `test_single_session_used`: exactly 2 statements on the injected session, 3 on the first call, and `AsyncSessionFactory` patched to raise.
- **Verify:**
  - Those tests, plus tracing and parity, pass.
  - `git grep -n "_fts_query\|hybrid_search_applied\|fts_query_failed" -- backend/app` prints nothing.
- **Commit:** `refactor(retrieval): delete v1 two-query merge` [~280]

### S3-8: FUSION=rrf
- **Files:** E `backend/app/services/retrieval.py` (the RRF fusion branch: `DENSE_K`/`FTS_K` = 100, `LIMIT RERANK_CANDIDATES`, `rrf_rank`/`rrf_score` on results and trace), E `backend/tests/test_retrieval_service.py`, E `backend/tests/evals/test_e2e_mocked.py` (adds a `FUSION=rrf` smoke run).
- **Depends on:** S3-7. **Req:** 41, 43, 46, 62 (rrf), 6 (partial), 3.
- **Tests:** `test_rrf_scores_and_ranks`, `test_rrf_ties_broken_by_chunk_id`, `test_prefix_property`, `test_cosine_for_fts_only_candidate`.
- **Verify:** the service tests and e2e tests pass.
- **Commit:** `feat(retrieval): add FUSION=rrf (k=60, top 50) behind flag` [~220]

### S3-9: pgvector detection at startup
- **Files:**
  - E `backend/app/services/retrieval.py`: `detect_pgvector(db)` caches the version, logs `pgvector_version_detected`, and logs `hnsw_iterative_scan_unavailable` once when the version is below 0.8.0.
  - E `backend/app/main.py`: the lifespan calls it on a short session.
  - E `backend/evals/run_retrieval.py`, E `backend/evals/run_answers.py`: call it after `bootstrap()`.
  - C `backend/tests/test_pgvector_detection.py`.
- **Depends on:** S3-8. **Req:** 37, R9. **Tests:** X5 (≥ 0.8.0 sets iterative scan; below that, `ef_search` only and the WARNING logged once; the lifespan calls detection, driven directly because ASGITransport skips the lifespan).
- **Verify:** that test file and `tests/evals/test_run_retrieval.py` pass.
- **Commit:** `feat(retrieval): detect pgvector version at startup for iterative scan` [~150]

### S3-10: SQL filters in retrieve, and replay passthrough
- **Files:**
  - E `backend/app/services/retrieval.py`: keyword-only `ticker`/`form_type` on `retrieve`, its overloads and both legs (req 29 signature).
  - E `backend/evals/run_retrieval.py`: replay passes the captured `ticker`/`doc_type` (normalised) and ignores `fiscal_year`; `filters_applied` per pair.
  - E `backend/tests/test_retrieval_service.py`, E `backend/tests/evals/test_run_retrieval.py`.
- **Depends on:** S3-9. **Req:** 29, 55, 84, 91, 3.
- **Tests:** `test_filters_ticker_and_form_type` (DB-backed), and replay passing `ticker`/`doc_type` but not `fiscal_year`.
- **Verify:**
  - The tests pass.
  - `git diff HEAD~1 -- backend/evals/run_answers.py` is empty, so `FILTER_KEYS` is unchanged (req 91).
- **Commit:** `feat(retrieval): ticker/form_type SQL filters; replay passes captured filters` [~200]

### S3-11: tool filter passthrough and top_k clamp
- **Files:**
  - E `backend/app/schemas/tools/document_retrieval.py`: `doc_type: DocumentType | None` with the lenient before-validator; `ticker` normaliser; `top_k` loses `le=20`.
  - E `backend/app/tools/document_retrieval.py`: passes filters as keywords; `TOOL_MAX_TOP_K = 10` clamp with the `top_k_clamped` WARNING; `fiscal_year` and unrecognised-`doc_type` INFO logs; D `_apply_filters`, `_FILTER_MULTIPLIER`; DEBUG `document_retrieval_filters`.
  - E `backend/tests/tools/test_document_retrieval.py`: D the F7 mock ticker test.
- **Depends on:** S3-10. **Req:** 56, 57, 58, 59, 60, 60a, F-P1-14/16.
- **Tests:** the schema/tool table (doc_type mapping, ticker, `top_k` 11/50/10/0, the `fiscal_year` spy), X2 (`TOOL_MAX_TOP_K == RERANK_MAX` default), and `test_tool_filter_end_to_end`, which patches `AsyncSessionFactory` to the test session.
- **Verify:**
  - `python -m pytest tests/tools/test_document_retrieval.py -q` passes.
  - With `$BASE` computed as in Conventions (A30), `git diff $BASE -- backend/app/agent` is empty (req 64).
- **Commit:** `feat(tools): pass ticker/doc_type filters to retrieve; clamp top_k to 10` [~230]

### ⛔ STOP G-S3: network-blocked gate after S3
1. The GATE procedure, with the conftest guard.
2. `tests/evals/test_e2e_mocked.py` passes.
3. CLI SMOKE with the defaults, and again with `$env:FUSION="rrf"`.
4. Manual verification 2: the CLI SMOKE file's `config.explain.dense_leg` and `uses_hnsw` are recorded, with no OpenAI call; EXPLAIN uses a constant vector.

Review the S3 commit list, the parity result, and `git diff --stat $BASE..HEAD`, with `$BASE` computed then (A30).

---

## S4: FTS_MODE=or and stoplist

### S4-1: fts_terms module
- **Files:** C `backend/app/services/fts_terms.py`: `build_fts_terms`, a static stoplist frozenset, Postgres `english.stop` as a frozenset, the 32-term cap with a dropped count, and the stoplist SHA-256. C `backend/tests/test_fts_terms.py`.
- **Depends on:** G-S3. **Req:** 51, 52, 53.
- **Tests:**
  - The R&D example gives `["apple","spend"]`.
  - `10-K`, `FY2025`, `Q3` and `2026` are dropped.
  - An all-stopword query gives `[]`.
  - 40 words give 32 terms with 8 dropped.
  - The charset holds, and the SHA is stable.
- **Verify:** `python -m pytest tests/test_fts_terms.py -q` passes.
- **Commit:** `feat(retrieval): add FTS OR-term builder with domain stoplist` [~200]

### S4-2: wire FTS_MODE=or
- **Files:**
  - E `backend/app/config.py`: remove the `or` rejection.
  - E `backend/app/services/retrieval.py`: `to_tsquery('english', :tsq_text)` with a bind parameter; prelude tickers become `extra_stop`; an empty term list gives a `WHERE false` CTE; `fts_term_count` and `fts_terms_dropped` are set.
  - E `backend/evals/common.py`: `fts_stoplist_sha256` filled in; it was null since S3-6, so there is no schema bump.
  - E `backend/tests/test_retrieval_service.py`, E `backend/tests/test_retrieval_settings.py`, E `backend/tests/evals/test_e2e_mocked.py` (adds an `FTS_MODE=or` run), E `backend/tests/evals/test_common.py`.
- **Depends on:** S4-1. **Req:** 41b, 54, 81 (stoplist SHA), 3.
- **Tests:** `test_or_fts_matches_partial_terms`; all-stopword query gives `fts_term_count=0` and dense-only fusion.
- **Verify:** those files pass, and `git grep -n "f\"\|format(" -- backend/app/services/retrieval.py` shows no SQL interpolation of terms.
- **Commit:** `feat(retrieval): add FTS_MODE=or behind flag` [~200]

**S4 step-end check.**

---

## S5: reranker package and settings

### S5-0: vendor API check (research, no commit, no API call)
- Read the Voyage and Cohere rerank API references and terms pages (documentation only, never the API).
- Record per req 16: endpoint, API version, request and response fields, truncation flags, per-request limits, instruction support per model, the model ids for R7, and the no-training terms. Note the date.
- A model id that cannot be confirmed is noted and later dropped from M4 (A12).

### S5-1: base, passthrough, registry, config validation and settings
- **Files:**
  - C `backend/app/services/rerankers/__init__.py`, C `base.py` (`RerankDoc`, `RerankResult`, protocol, errors, `RERANK_INSTRUCTION`), C `passthrough.py`, C `registry.py` (cached `get_reranker(settings, transport=None)` and `validate_rerank_config`).
  - E `backend/app/config.py`: the S5 settings; `RERANK_ENABLED` is kept until S5-4.
  - C `backend/tests/test_rerankers.py`.
- **Depends on:** S4 check. **Req:** 9, 10, 11, 12, 13, 18, 24, 26 (S5), 28a, 91c (transport).
- **Tests:** the protocol contract; each invalid case of req 24 with its message; passthrough with no keys passes; X1 extended (default `passthrough`).
- **Verify:** `python -m pytest tests/test_rerankers.py tests/test_retrieval_settings.py -q` passes.
- **Commit:** `feat(rerank): add reranker protocol, passthrough provider and config validation` [~280]

### S5-2: resilience wrapper
- **Files:** C `backend/app/services/rerankers/client.py`: `rerank_with_resilience` with one total deadline, at most one retry after 100–300 ms jitter when ≥ `RETRY_MIN_REMAINING_S` remains, and a per-`(provider, model)` breaker with injectable clock and sleep and state logs. E `backend/tests/test_rerankers.py`.
- **Depends on:** S5-1. **Req:** 19, 20, 21, 22, 23, 99, 110.
- **Tests:**
  - Retry at 0.2 s, and no retry at 1.2 s.
  - A deadline hit means 1 attempt and no retry.
  - No path exceeds `RERANK_TIMEOUT_S` plus tolerance.
  - A 401 is not retried.
  - Breaker: 5 failures in 59 s open it, 5 over 61 s do not, open means no call, a 60 s trial, trial success and failure.
  - Error text excludes the key and the body.
- **Verify:** `python -m pytest tests/test_rerankers.py -q` passes.
- **Commit:** `feat(rerank): add deadline, retry-with-jitter and circuit breaker wrapper` [~300]. Split point: the breaker plus its tests go in their own commit.

### S5-3a: Voyage and Cohere providers, and the fake transport
- **Files:** C `backend/app/services/rerankers/voyage.py`, C `cohere.py` (`httpx.AsyncClient` over HTTPS, constants with the date checked, `rerank_docs_sent`). E `backend/evals/fakes.py`: `fake_rerank_transport(behaviour)` with `overlap`, `timeout`, `http_503`, `http_401` and `invalid`. E `backend/tests/test_rerankers.py`, E `backend/tests/evals/test_fakes.py`.
- **Depends on:** S5-2, S5-0. **Req:** 14, 15, 16, 91b, 98, 102.
- **Tests:**
  - Parsing a recorded-shape success response, sorted with `chunk_id` ties.
  - Unknown, duplicate or out-of-range index, or more than `top_n` items, raises `RerankInvalidResponse`.
  - The instruction is prepended when supported and omitted when not.
  - Each fake behaviour works.
- **Verify:**
  - The tests pass.
  - `git grep -n "verify=False\|http://" -- backend/app/services/rerankers` prints nothing.
- **Commit:** `feat(rerank): add Voyage and Cohere HTTP providers; fake rerank transport` [~290]

### S5-3b: local cross-encoder provider
- **Files:** C `backend/app/services/rerankers/local.py`: a lazy `CrossEncoder` import, `asyncio.to_thread`, sigmoid scores and `supports_instruction=False`. E `backend/tests/test_rerankers.py`, using `pytest.importorskip("sentence_transformers")`.
- **Depends on:** S5-3a. **Req:** 17. **Tests:** the sigmoid maps into (0, 1).
- **Verify:** `python -m pytest tests/test_rerankers.py -q -rs` passes. The local test runs, because the extra is still installed in the venv.
- **Commit:** `feat(rerank): add test-only local cross-encoder provider` [~100]

### S5-4a: drop RERANK_ENABLED; harness S5 keys and schema 4
- **Files:**
  - E `backend/app/config.py`: D `RERANK_ENABLED`.
  - E `backend/app/services/retrieval.py`: a bridge in which `_rerank` takes the local path when `RERANK_PROVIDER=="local"`, with the v1 modes unchanged.
  - E `backend/evals/common.py`: the S5 `RECORDED_SETTINGS` (model resolved), `SECRET_SETTINGS` += the vendor keys, `RERANK_ENABLED` dropped.
  - E `backend/evals/check_results.py` (v4 keys), E `backend/evals/run_retrieval.py` (schema 4).
  - Tests: E `backend/tests/evals/test_common.py`, E `backend/tests/evals/test_check_results.py`, E `backend/tests/test_retrieval_tracing.py`.
- **Depends on:** S5-3b. **Req:** 27, 81 (S5), 82 (secret list), 89, 90, 3.
- **Tests:** the snapshot has every S5 key and no key value; v1 through v4 files validate.
- **Verify:**
  - Those files and e2e pass.
  - `git grep -n RERANK_ENABLED -- backend` prints nothing.
- **Commit:** `feat(config): replace RERANK_ENABLED with RERANK_PROVIDER; harness schema 4` [~220]

### S5-4b: rerank integration in retrieve
- **Files:**
  - E `backend/app/services/retrieval.py`.
    - Passthrough is never called; other providers go through `rerank_with_resilience` with the candidates in fused order and `top_n = min(RERANK_MAX, n)`.
    - Applied results come in reranker order with `rerank_score` set.
    - The v2 `rerank_mode` values and trace rerank fields.
    - D `_get_cross_encoder`, `_rerank_sync` and `query_preview`.
    - The `retrieval.rerank` span carries metadata only.
    - `retrieval_complete` gains `rerank_provider`.
  - E `backend/evals/run_retrieval.py`: `--offline` also installs `fake_rerank_transport("overlap")`.
  - E `backend/tests/test_retrieval_tracing.py`, E `backend/tests/test_retrieval_service.py`.
- **Depends on:** S5-4a. **Req:** 31, 34, 45, 47 (S5), 50, 62 (rerank), 77, 91d, 100, 109, 3.
- **Tests:** `test_rerank_modes` (including `circuit_open`), `test_forced_timeout_falls_back_and_traces`, `test_circuit_open_mode`, and `test_trace_holds_no_content_or_query` extended to the rerank fields.
- **Verify:**
  - The tests and e2e pass.
  - `git grep -n "sentence_transformers" -- backend/app` matches only `rerankers/local.py` and `registry.py`.
- **Commit:** `feat(retrieval): integrate reranker providers with fused-order fallback` [~280]

### S5-4c: floor and eval-output redaction
- **Files:** E `backend/app/services/retrieval.py` (the floor: applied mode only, keeps `RERANK_MIN`; `floor_dropped`), E `backend/evals/run_retrieval.py` (`redact_secrets` on stored rerank errors), plus tests.
- **Depends on:** S5-4b. **Req:** 30, 32, 33, 82 (redaction), 3. **Tests:** `test_result_count_rules` floor cases (drops below the floor, keeps the minimum, ignored on fallback); an eval output with a key-shaped error text is redacted.
- **Verify:** the service tests and `test_run_retrieval` pass.
- **Commit:** `feat(retrieval): add RERANK_FLOOR trimming (applied mode only)` [~170]

### S5-5: startup validation, the extra and .env.example
- **Files:**
  - E `backend/app/main.py`: the lifespan calls `validate_rerank_config` and logs CRITICAL `rerank_config_invalid`.
  - E `backend/evals/run_retrieval.py`, E `backend/evals/run_answers.py`: validate after `bootstrap()`, exit 2.
  - E `backend/pyproject.toml`: `sentence-transformers` moves to `rerank-local = ["sentence-transformers==6.3.0"]`.
  - E `.env.example` (A7).
  - C `backend/tests/test_startup_validation.py`.
- **Depends on:** S5-4c. **Req:** 25, 112, 113, 114, D10.
- **Tests:** X3 (the lifespan raises on invalid config) and X4 (the runners exit 2).
- **Verify:**
  - The tests pass.
  - With `$BASE` computed then (A30), `git diff $BASE -- backend/Dockerfile Dockerfile` is empty.
  - `git diff HEAD~1 -- backend/pyproject.toml` shows no new production dependency.
  - **Manual verification 3** (A11). Nothing is uninstalled; the missing extra is simulated. Run with `$env:PYTHONPATH="$S\netblock"` and the dummy keys.
    1. `$env:RERANK_PROVIDER="local"; python -c "import sys; sys.modules['sentence_transformers']=None; import uvicorn; uvicorn.run('app.main:app', port=8001)"`.
       - The process exits non-zero.
       - The output contains CRITICAL `rerank_config_invalid` with `RERANK_PROVIDER=local needs the optional extra: pip install ".[rerank-local]"`, and "Application startup failed".
       - With a `None` entry in `sys.modules`, `importlib.util.find_spec` returns None, so validation sees the extra as missing.
       - `validate_rerank_config` runs first in the lifespan, before the S3-9 pgvector detection, so no DB query happens.
    2. `$env:RERANK_PROVIDER="voyage"; $env:VOYAGE_API_KEY=""; python -c "import uvicorn; uvicorn.run('app.main:app', port=8001)"` exits with the `VOYAGE_API_KEY` message.
    3. `Remove-Item Env:RERANK_PROVIDER, Env:VOYAGE_API_KEY, Env:PYTHONPATH`. `sentence-transformers 6.3.0` stays installed, so the local provider test keeps running.
- **Commit:** `feat(rerank): validate reranker config at startup; sentence-transformers to optional extra` [~150]

**S5 step-end check.**

---

## S6: mocked end-to-end test (req 108a)

### S6-1: ladder, fusion and rerank paths
- **Files:** E `backend/tests/evals/test_e2e_mocked.py`.
- **Depends on:** S5 check. **Req:** 6, 106, 108a (ladder; dense + FTS + RRF; rerank).
- **Tests:**
  - All 6 configurations of req 106 exit 0, and each config records its flags.
  - The FTS-only chunk appears with `dense_rank` None and `fusion_score = 1/(60+fts_rank)` under `or`, and is absent under `and`.
  - With `overlap`, the final order follows overlap with `chunk_id` tie-breaks.
- **Verify:** `python -m pytest tests/evals/test_e2e_mocked.py -q` passes.
- **Commit:** `test(evals): e2e mocked ladder over fusion, FTS and rerank flags` [~200]

### S6-2: fallback, breaker and no-network
- **Files:** E `backend/tests/evals/test_e2e_mocked.py`.
- **Depends on:** S6-1. **Req:** 107, 108a (fallback, breaker, no network).
- **Tests:**
  - `timeout` gives the gate 3 assertions.
  - `http_503` retries, then falls back with `http_5xx` and 2 attempts.
  - `http_401` falls back with `http_4xx` and 1 attempt.
  - `invalid` gives `invalid_response`.
  - After 5 failures the breaker is `circuit_open` with no transport request.
  - The OpenAI constructor is patched to raise and is never called.
- **Verify:** the same file passes.
- **Commit:** `test(evals): e2e mocked rerank fallbacks, breaker and no-network` [~200]

**S6 step-end check.**

---

## S7: unanswerable diagnostic and floor calibration

### S7-1: --include-unanswerable
- **Files:** E `backend/evals/run_retrieval.py`, E `backend/evals/check_results.py`, plus tests.
  - The flag is golden-only (exit 2 with `--replay`) and adds one `top_k=RERANK_MAX` trace call per unanswerable question.
  - Output: `unanswerable_diagnostic`, `unanswerable_top1_score_mean`, and `k10.rerank_scores`/`best_relevant_rerank_score`.
  - Schema 5, with v5 keys required only when `include_unanswerable` is true.
- **Depends on:** S6 check. **Req:** 85, 86, 88, 89, 92.
- **Tests:**
  - Unanswerable questions are retrieved only with the flag; `test_unanswerable_never_sent_to_retrieve` is unchanged.
  - `--replay` together with the flag exits 2.
  - The headline sections are unchanged.
  - v1 through v5 files validate.
- **Verify:** the `test_run_retrieval` and `test_check_results` files pass.
- **Commit:** `feat(evals): add --include-unanswerable rerank-score diagnostic (schema 5)` [~250]

### S7-2: calibrate_floor.py
- **Files:** C `backend/evals/calibrate_floor.py`, C `backend/tests/evals/test_calibrate_floor.py` (fixture files in `tmp_path`), E `backend/tests/evals/test_e2e_mocked.py` (the unanswerable and floor case).
- **Depends on:** S7-1. **Req:** 87, 92, 108a (unanswerable/floor; A5).
- **Tests:**
  - The 5th percentile, with null excluded.
  - The fraction of unanswerable questions below the floor.
  - Exit 2 without the flag or with a non-`applied` mode.
  - The e2e case writes `<stem>-floor.md`.
- **Verify:** both files pass.
- **Commit:** `feat(evals): add calibrate_floor.py for RERANK_FLOOR proposals` [~250]

### J-1: external-judge export and versioned rubric (evals only)
- **Files:**
  - C `backend/evals/rubrics/v1.json`:
    - `rubric_id: "rag-judge-v1"`, with `faithfulness` and `abstention` rubric texts taken verbatim from the current `FAITHFULNESS_PROMPT`/`ABSTENTION_PROMPT`, including A22's abstention-statement rule;
    - the expected output field per rubric;
    - the SHA-256 of each text.
  - C `backend/evals/judge_external.py`, subcommand `export --answers PATH [--rubric PATH]`. It writes `<stem>-judge-input.jsonl`, one line per example that needs judging, with:
    - `id`, `question`, `answerable`, `answer` (`final_output`);
    - `chunks` (the retrieved chunks the synthesizer saw, from `synth_chunks`, built with the existing `build_judge_context`);
    - `rubric_id`.
    - Errored examples are excluded, as today.
  - E `backend/evals/run_answers.py`. `--judge external` (default `internal`, today's behaviour unchanged):
    - makes no judge call;
    - writes the answers file with `scores.faithfulness`, `abstained`, `judge_raw` and the derived abstention scores all `null`;
    - sets `config.judge = "external:pending"` and `config.judge_model = null`;
    - then runs `export`.
  - E `backend/tests/evals/test_run_answers.py`, C `backend/tests/evals/test_judge_external.py`.
- **Depends on:** S7-2. **Req:** your revision 3 item 4. No retrieval change, so D2 does not apply. No live call.
- **Tests (X14a), mocked:**
  - `--judge external` creates no judge client and makes no judge call (constructor patched to raise).
  - The answers file has the null judge fields and `judge = "external:pending"`.
  - The input file has exactly one line per non-errored example, with all fields, and no API key.
  - The rubric texts equal the prompt constants, and their SHAs are recorded.
  - Exporting a **Phase 0-shaped** answers fixture (schema 1, with judge fields already filled) works too, for re-judging parity.
- **Verify:** `python -m pytest tests/evals/test_judge_external.py tests/evals/test_run_answers.py -q` passes.
- **Commit:** `feat(evals): run_answers --judge external with versioned rubric export` [~260]

### J-2: external-judge ingest and check_results
- **Files:**
  - E `backend/evals/judge_external.py`, subcommand `ingest --answers PATH --judge-output PATH --label LABEL`.
    - The judge output is a JSON list with one record per exported example: `{id, rubric_id, faithfulness: number in [0,1] | null, abstained: bool}`. `faithfulness` is required for answerable examples and null for unanswerable ones (A22).
    - Validation is a schema check. It fails with exit 1, listing each problem, on: a missing, duplicate or unknown id; a wrong `rubric_id`; an out-of-range or wrong-typed value; or a required field that is null. An unreadable file exits 2.
    - On success it merges the records and recomputes the summary and `by_category` with the existing `summarise`. It sets `config.judge = "external:<label>"` and the rubric id and SHAs, and writes `<stem>-judged.json`. The input file is never overwritten.
  - E `backend/evals/check_results.py`. Answers files carry `config.judge`, with schema-1 files treated as `internal`:
    - It accepts `internal` and `external:<label>` files, with `judge_model` allowed to be null for external.
    - It rejects `external:pending` files (unmerged) as smoke or baseline runs.
    - Answers `SCHEMA_VERSION` +1, with per-version key sets.
  - E `backend/tests/evals/test_judge_external.py`, E `backend/tests/evals/test_check_results.py`.
- **Depends on:** J-1. **Req:** your revision 3 item 4.
- **Tests (X14b), mocked:**
  - A valid judge output merges, and the merged summary equals `summarise` over the same scores.
  - Each validation failure exits 1 and names the id.
  - check_results:
    - passes merged files;
    - rejects pending files;
    - passes Phase 0 schema-1 files unchanged.
  - **Parity path:** re-judge a Phase 0-shaped fixture with output equal to its recorded scores. After merging, the metrics equal the recorded ones.
- **Verify:** both test files pass.
- **Commit:** `feat(evals): ingest external judge output and accept it in check_results` [~260]

**S7 and J step-end check.**

---

## S8: docs and code exit gate

### S8-1: documentation
- **Files:**
  - E `docs/specs/hybrid-search.md`: header "Superseded by retrieval-v2.md".
  - E `README.md`, E `docs/ARCHITECTURE.md`: the v2 retrieval sections, the flags and their defaults.
  - C `docs/privacy/data-processors.md`: OpenAI, LangSmith and the candidate rerank vendors, with the no-training terms read at S5-0 and the date. The final selection is marked "pending M4".
- **Depends on:** S7 check. **Req:** 101, F-P1-19.
- **Verify:** `git diff --stat` shows docs only, and `Select-String README.md,docs\ARCHITECTURE.md -Pattern 'alpha \* cos|3x pool|RERANK_ENABLED'` prints nothing stale.
- **Commit:** `docs: describe retrieval v2; privacy data-processors note` [~200]

### ⛔ STOP G-END: code exit gate (reqs 105–107)
1. **Gate 1:** the GATE procedure with the conftest guard. `known_failures.txt` has none of the 12 S0 entries.
2. **Gate 2:**
   - `python -m pytest tests/evals/test_e2e_mocked.py -q` passes. It covers all 6 configurations.
   - CLI SMOKE for each configuration:
     - `FUSION` ∈ {linear, rrf} × `FTS_MODE` ∈ {and, or}, with `passthrough`;
     - `rrf`/`or` with `$env:RERANK_PROVIDER="voyage"` (and `"cohere"`), the dummy key and `RERANK_MODEL` = an S5-0 id.
   - Every result file has `offline = true`, and `check_results --retrieval-only --smoke` prints only the offline rejection.
3. **Gate 3:** the e2e forced-timeout case passes.
4. **Scope checks:**
   - Compute `$BASE` now (Conventions, A30).
   - `git diff $BASE -- backend/app/agent frontend` is empty (req 64, frontend out of scope).
   - `git diff $BASE -- backend/Dockerfile Dockerfile` is empty (req 114).
   - Both `git log --oneline $BASE..HEAD -- …` cross-checks list no commit.
5. **Manual verification 4:** record every command, test count and result file.

Then:

### S8-2: phase1-exit.md
- **Files:** C `docs/evals/phase1-exit.md`. It holds:
  - the gate commands, counts and result files;
  - the Deferred measurements M1–M11 still open (the checklist below);
  - **the answers-baseline change (A30.3):**
    - Phase 0's answers baseline (`answers-20261209T194854Z-…`, chat models `gpt-4o`/`gpt-4o-mini`) cannot be re-run once those models shut down on 2027-01-14.
    - The final session's `run_answers` with `gpt-6-luna` becomes the new answers baseline.
    - The Phase 0 answer numbers are kept for reference only and are not compared as a gate;
  - the A12 M4 narrowing (Cohere and rerank-2.5-lite dropped);
  - the switch-over runbook for reqs 115–117: the Railway pgvector check, the one-day LangSmith canary (>99% `applied`, `retrieval` p95 minus embed < 600 ms) and the rollback (`RERANK_PROVIDER=passthrough`, then `FUSION=linear`, `FTS_MODE=and`).
- **Depends on:** G-END. **Req:** 108, 115–117 (written only), A30.3.
- **Verify:** every Gate 1–3 number in the file matches `$S\gate-END.txt` and the result files.
- **Commit:** `docs(evals): record Phase 1 code exit gate and deferred measurements` [~150]

---

## Deferred measurements checklist (final measurement session; not run in Phase 1)

**Session rules (spec):**
- One SHA, clean tree.
- Rungs run in order, one process each, selected by environment variables only.
- No `--offline`; `check_results` on each file.
- Record file names, date, model ids and the vendor-terms check.

**Cost model (revision 3): retrieval is $0.**
- **Embeddings** go through GitHub Models, if it serves `text-embedding-3-small`. The S1-6 settings select it: `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY` (a GitHub token) and `EMBEDDING_MODEL_ID` with the id GitHub lists, for example `openai/text-embedding-3-small`. The chat models stay on OpenAI.
  - The query cache (S1-7) is filled once and reused by every rung.
  - The corpus is re-embedded with `EMBEDDING_BATCH_SIZE=80`, about 40 requests of ≤ 64k tokens each.
  - If GitHub Models fails the parity check or is unavailable, fall back to OpenAI for embeddings, at a few cents.
- **Reranking** uses Voyage's free-tier allowance (rerank-3 and rerank-3-lite) plus the local cross-encoder. **Cohere is dropped from M4.** Its provider code stays, and it still gets its offline smoke at G-END.
- **Judging** goes through step J (external judge): no paid judge calls.
- **The only paid item:** one `run_answers` with the app's own models, at the final manual testing. M10's one UI chat is part of that same manual testing (A28).

**Budget gate (before any live call):**
1. **Free tiers first.** Before adding any billing, read and record each of these:
   - GitHub Models: does it serve `text-embedding-3-small`, under what model id, and with what per-request token, per-minute and per-day limits for your plan?
   - Voyage's free allowance and rate limits for rerank-3 and rerank-3-lite. Accounts without a payment method can have token-per-minute limits below one 40k-token rerank request. Under the M4 rule a 429 fallback disqualifies a candidate (A27).
   - The OpenAI credit balance.

   Add a payment method only where a free tier cannot carry the planned volume, and record that charges are expected to stay $0 inside the allowance.
2. **Written total.** Write a budget note (`docs/evals/final-session-budget.md`, kept uncommitted until the session ends). It lists:
   - every item, with calls, tokens or units, and unit price with the date read;
   - which free tier covers it;
   - its cost;
   - the session total.

   **Arnav approves the total in writing** before the session starts. No live call happens before that approval.
3. **Per-rung "go".** Before each item below (EMB-1 … M10, and each Phase 0 item), print its estimated cost and free-tier usage against the approved budget, then wait for Arnav's "go". If anything would exceed the approved budget or a free-tier limit, stop: any change is a new decision.

**Prices and limits** below are as I remember them, **not verified**. Step B re-reads them.
- GitHub Models embeddings: free, with low request limits (about 15 per minute and 150 per day; ≤ 64k tokens per request).
- Voyage: a free token allowance per model family, then ≈ $0.02–0.05 per 1M tokens.
- OpenAI fallback: `text-embedding-3-small` ≈ $0.02 per 1M tokens.
- `run_answers` with `gpt-6-luna` (A30): ≈ $0.10–0.30 per run. Step B re-checks this against luna's price on the session date. The Phase 0 estimate of $3–6 was for `gpt-4o`.

**Per-run volume:**
- A golden v2 run makes 3 `retrieve` calls per answerable question: 156 calls, plus 8 more with `--include-unanswerable`. Each needs one query embedding, served from the cache after the first fill.
- With a hosted reranker, each call sends about 50 × 800 ≈ 40k tokens, so about 6.3M tokens per run.

| # | What runs | Config | Calls / runs | Est. cost | Est. time |
|---|---|---|---|---|---|
| B | Budget gate (above): free tiers, written total, Arnav's approval | — | — | $0 | 15 min |
| PRE | Full suite and offline gates on the final SHA | — | — | $0 | 10 min |
| EMB-1 | Parity: `python -m evals.embed_parity --n 5` against the **pre-reseed** golden DB, whose stored vectors came from OpenAI. Pass means all cosines ≥ 0.999; otherwise use the OpenAI fallback for every embedding below | GitHub Models settings | 1 request | $0 | 1 min |
| EMB-2 | Corpus re-embed: `seed_corpus seed --reset` with `EMBEDDING_BATCH_SIZE=80`, then `golden.validate`. Phase 2 changes chunk text, so this reseeds | same | ≈ 40 requests, ≈ 2.2–2.5M tokens, plus EDGAR downloads | $0 (fallback ≈ $0.05) | ≈ 5–10 min (rate-limited) |
| EMB-3 | Query cache fill: M1 run 1 with `--embed-cache evals/results/embed-cache.json` | same | ≈ 60 calls (one per question) | $0 (fallback < $0.01) | ≈ 4 min at 15/min |
| M1 | Baseline rung; compare its @5 means with the Phase 0 cross-check values (Step 1) | `linear`/`and`/`passthrough`, cache | 3 runs, 0 new embeddings | $0 | ≈ 3 min each |
| M2 | RRF rung | `rrf`/`and`/`passthrough`, cache | 3 | $0 | ≈ 3 min each |
| M3 | FTS OR keep/revert | `rrf`/`or`/`passthrough`, cache | 3 | $0 | ≈ 3 min each |
| M4 | Bake-off: Voyage rerank-3, Voyage rerank-3-lite (ids per S5-0; A12) and local (dev venv with the extra); the passthrough control reuses M3 | `rrf` + M3's `FTS_MODE`, cache | 3 × 3 runs; Voyage ≈ 38M tokens | $0 within the Voyage allowance (otherwise ≈ $1–2, needs approval) | ≈ 4–6 min each |
| M5 | Floor calibration with `--include-unanswerable`, then `calibrate_floor.py` | M4 winner | 1 run, ≈ 6.6M tokens; the 8 unanswerable questions add ≤ 8 embeddings | $0 within allowance | ≈ 5 min |
| M6 | Quality gate: min of 3 `ndcg@10` > max of M1's | M4 winner + M5 floor | 3 runs, ≈ 19M tokens | $0 within allowance | ≈ 4–6 min each |
| M7 | Latency gates from M1, M3 and M6 `k10.timings_ms` (A10). GitHub-hosted embeddings are excluded by the formula (total − embed), and cache hits make embed ≈ 0 | — | 0 | $0 | 10 min |
| M8 | Live forced timeout (`RERANK_TIMEOUT_S=0.001`, `--smoke`) | M4 winner | 1 | ≈ $0 | 1 min |
| M9 | EXPLAIN and `ann_truncated_count` from the M1 and M6 snapshots | — | 0 | $0 | 5 min |
| M10 | One UI chat: badge in the cosine range, spans carry no text. Part of the final manual testing | M6 config | 1 chat | cents (app models) | 10 min |
| M11 | Choose production flags; then the runbook (reqs 115–117) after the session | — | — | $0 | — |

**Phase 0 items in the same session (from `baseline.md` "Pending"):**

| Item | How | Cost |
|---|---|---|
| Answers run | **One** `run_answers --judge external` at the final manual testing, with the app's own models (`gpt-6-luna` after the migration). This is the only paid item. This run is the **new answers baseline** (A30.3) | ≈ $0.10–0.30 |
| Judging | Step J: `judge_external export`, then the external judge, then `ingest --label <label>`, then `check_results` | $0 |
| Judge parity | Re-judge the Phase 0 answers file (`answers-20261209T194854Z-…`) through step J and compare with its recorded `gpt-4o` judge scores. This checks the judge only: the Phase 0 answers are kept for reference (A30.3) | $0 |
| Replay | `run_retrieval --replay <that answers file> --embed-cache …`; the agent's queries add ≈ 100 cache misses (A26) | $0 (fallback cents) |
| nDCG@10 | Comes from M1 | $0 |
| A25 figure_match re-score | Only if E0 deferred it; offline | $0 |

- **Session total:** ≈ $0.10–0.30 for the one `run_answers` (`gpt-6-luna`; A30), plus cents for M10, plus a few cents only if the OpenAI embedding fallback is used. Retrieval rungs, reranking and judging are $0 if the free tiers verified at step B hold.
- **Embedding request budget:** EMB-1 + EMB-2 + EMB-3 + replay ≈ 1 + 40 + 60 + 100 ≈ 200 requests. That can exceed GitHub Models' daily limit (about 150), so the replay may move to a second day or to the OpenAI fallback (A26).

---

## Traceability

### Requirements → step
| Req | Step | Req | Step | Req | Step |
|---|---|---|---|---|---|
| 1 | whole plan order | 37 | S3-6 (lazy), S3-9 | 72–74 | S1-3 |
| 2 | step-end checks S1–S7, G-END | 38 | S3-6, S3-7 | 75, 76 | S3-4, S3-6 |
| 2a | S2-3, CLI SMOKE | 39, 40, 41a, 41b, 42 | S3-5, S3-6 | 77 | S5-4b |
| 3 | S1-2, S3-2…S3-10, S4-2, S5-4a/b/c (D2) | 41 | S3-8 | 78 | S3-4, S5-4b |
| 4 | S0-1, S0-2 | 43 | S3-5, S3-6, S3-8 | 79 | S3-4 |
| 5 | S3-1, S3-6 | 44 | S3-6 (kept; existing attribution tests) | 80 | S3-6 |
| 6 | S6-1 | 45 | S5-4b | 81 | S1-4, S3-6, S4-2, S5-4a |
| 7 | S3-6, S5-4a | 46 | S3-8 | 82 | S5-4a, S5-4c |
| 8 | every commit body | 47 | S3-2, S3-7, S5-4b | 83 | S2-2 |
| 9–13 | S5-1 | 48 | S1-2, S1-6 (amended, A22) | 84 | S3-10 |
| 14, 15 | S5-3a | 49 | S3-6 | 85, 86, 88 | S7-1 |
| 16 | S5-0, S5-3a | 50 | S5-4b | 87 | S7-2 |
| 17 | S5-3b | 51–53 | S4-1 | 89 | S1-3, S3-6, S5-4a, S7-1 |
| 18 | S5-1 | 54 | S4-2 | 90 | S5-4a |
| 19–23 | S5-2 | 55 | S3-10 | 91 | S3-10 (diff check) |
| 24 | S5-1 | 56–60, 60a | S3-11 | 91a | S1-2 |
| 25 | S5-5 | 61 | S3-2 | 91b | S5-3a |
| 26 | S3-2, S5-1 | 62 | S3-8, S5-4b | 91c | S1-2, S5-1 |
| 27 | S5-4a | 63 | S3-2 | 91d | S1-4, S5-4b |
| 28 | S3-2, S3-6 | 64 | S3-11, G-END (diff check) | 91e | S1-1 |
| 28a | S3-2, S5-1 | 65–68 | S2-1 | 92 | S1-3, S5-1, S7-1, S7-2 |
| 29 | S3-6, S3-10 | 69, 70 | S2-2 | 93–94, 96, 97 | **Deferred M4/M5 (no Phase 1 step, by design)** ⚑ |
| 30 | S3-6, S5-4c | 71 | S2-2 (grep) | 95 | S1-3 (timings recorded); computed at M1/M4/M7 |
| 31, 34 | S5-4b | 98 | S5-3a, S5-4a | 99 | S5-2, S5-3a |
| 32, 33 | S5-4c | 100 | S3-3, S5-4b | 101 | S8-1 |
| 35, 36 | S3-5, S3-6 | 102 | S5-3a | 103 | **Deferred M7** ⚑ |
| 104 | S3-7 | 105–107 | G-END | 108 | S8-2 |
| 108a | S1-5, S6-1, S6-2, S7-2 | 109 | S3-6, S5-4b | 110 | S5-2 |
| 111 | S3-3 | 112–114 | S5-5 | 115–117 | S8-2 (runbook written); **executed only after the final session** ⚑ |

- ⚑ marks requirements with no Phase 1 execution step: 93–94, 96, 97 and 103 were moved to Deferred measurements by D12, and 115–117 run after M11. Every other requirement has a step.
- Requirements with no step and no deferral: **none**.

### Tests → step
| Test (spec testing plan) | Step |
|---|---|
| `test_rerankers.py`: protocol and validation / timeout, retry and breaker / providers, instruction and error text / local sigmoid | S5-1 / S5-2 / S5-3a / S5-3b |
| `test_fts_terms.py` | S4-1 |
| `test_fakes.py`: fake_embed / transport | S1-2 / S5-3a |
| `test_calibrate_floor.py` | S7-2 |
| schemas/tool table (doc_type, ticker, top_k clamp, fiscal_year) | S3-11 |
| `test_linear_and_passthrough_parity_with_v1` | S3-1 (record), S3-6 (v2 passes) |
| `test_linear_fusion_scores` | S3-7 |
| `test_network_guard_blocks_outbound` (sync, httpx sync and async, asyncio selector and Proactor, getaddrinfo; localhost asyncpg allowed) | S1-1 |
| `test_e2e_mocked.py` | S1-5, S3-8, S4-2, S6-1, S6-2, S7-2 |
| `test_rrf_scores_and_ranks`, `test_rrf_ties_broken_by_chunk_id`, `test_prefix_property`, `test_cosine_for_fts_only_candidate` | S3-8 |
| `test_or_fts_matches_partial_terms` | S4-2 |
| `test_filters_ticker_and_form_type` | S3-10 |
| `test_tool_filter_end_to_end` | S3-11 |
| `test_result_count_rules` | S3-6 (cap), S5-4c (floor) |
| `test_single_session_used` | S3-7 |
| `test_forced_timeout_falls_back_and_traces`, `test_circuit_open_mode` | S5-4b |
| `test_trace_holds_no_content_or_query` (extended) | S3-4, S5-4b |
| `test_spans_parent_and_three_children_metadata_only` | S3-3 |
| `test_ingestion_writes_filter_columns` | S2-2 |
| Eval harness tests: k10 / ann_truncated and pool / replay filters / check_results per version / snapshot keys and secrets / `--offline` / `--include-unanswerable` | S1-3 / S3-4 / S3-10 / S1-3, S3-6, S5-4a, S7-1 / S3-6, S5-4a / S1-4 / S7-1 |
| `test_migrations.py` round trip | S2-1 |
| Manual 1 / 2 / 3 / 4 | S2-3 / G-S3 / S5-5 / G-END |

Tests not in the spec's testing plan:

| Test | Step | Covers |
|---|---|---|
| X1 defaults | S3-2, S5-1 | 28a |
| X2 `TOOL_MAX_TOP_K == RERANK_MAX` | S3-11 | 60a (named in the spec text) |
| X3 lifespan rejects invalid config | S5-5 | 25 |
| X4 runners exit 2 on invalid config | S5-5 | 25 |
| X5 pgvector detection | S3-9 | 37 |
| X6 `FTS_MODE=or` rejected before S4 | S3-2 (removed in S4-2) | 26 |
| X7 statement builders | S3-5 | 39–42 |
| X8 offline file rejected by check_results | S1-4 | 91d |
| X9 figure_match precision guard | E0 | plan amendment A25 |
| X10 `check_results --retrieval-only` | S1-4 | A8 |
| X11 embedding endpoint settings and batch size | S1-6 | revision 3 item 2 |
| X12 query-embedding cache (including zero `_embed_query` calls on a full hit) | S1-7 | revision 3 item 1 |
| X13 `embed_parity` | S1-8 | revision 3 item 3 |
| X14a external-judge export, rubric and `--judge external` | J-1 | revision 3 item 4 |
| X14b external-judge ingest, check_results and Phase 0 parity | J-2 | revision 3 item 4 |

E0 (plan amendment A25), S1-6 to S1-8 and J-1/J-2 implement your review items, not retrieval-v2 requirements, so they have no rows in the requirements table. The one exception is S1-6's amendment of req 48 (A22).

---

## Ambiguities and spec conflicts (listed, not guessed)
- **A1. "TBD from baseline.md" no longer exists.** Commit `9488d5b` removed it. Resolved at review: Step 1 records cross-check values.
- **A2. S0 gate before the guard exists.** Resolved: the scratchpad `netblock` plugin.
- **A3. Offline smoke check before S6.** Req 2 points at `test_e2e_mocked.py`, which the spec creates in S6. Resolved: a minimal version in S1-5.
- **A4. Req 81 lists `fts_stoplist_sha256` under S3,** but the stoplist arrives in S4. The plan records it as `null` in S3-6 and fills it in S4-2, which avoids an extra schema bump.
- **A5. Req 108a's "Unanswerable and floor" case is in the S6 test** but needs the S7 tooling. It is added in S7-2.
- **A6. `fake_rerank_transport` sits in `fakes.py` (S1),** but vendor request shapes are only confirmed in S5 (req 16). It is built in S5-3a, and `--offline` installs it from S5-4b. Until then `--offline` fakes embeddings only.
- **A7. The spec names `backend/.env.example`,** but only the root `.env.example` exists, and it has no RERANK/HYBRID lines. The plan edits the root file.
- **A8. `check_results` CLI requires both `--retrieval` and `--answers`,** and offline smoke has no answers file. Resolved in revision 2: S1-4 adds `--retrieval-only`, and CLI SMOKE and G-END use it.
- **A9. Req 80's `config.explain.dense_leg` is a single plan,** but under `FUSION=linear` the dense limit depends on `top_k`. The plan explains the leg the k10 call uses (linear: 30; rrf: 100) and drops `top_k_5`/`top_k_50` in schema 3.
- **A10. Typing conflicts.** Req 75 types `fts_term_count: int`, but req 41b says it is None under `and`. The plan uses `int | None`, and likewise for `fts_terms_dropped`. `hnsw_ef_search` is also `int | None` during S3-4 and S3-5. Separately, M1 and M7 need p50/p95 latency, and no harness summary field holds it. The final session computes it from per-question `k10.timings_ms`, and no field is added.
- **A11. Manual check 3 needs "a venv without the extra",** but the worktree venv has `sentence-transformers 6.3.0`. Resolved in revision 2: the check simulates the missing extra with `sys.modules['sentence_transformers']=None`, and nothing is uninstalled or reinstalled.
- **A12. R7 model ids are unverified** ("Voyage rerank-3" may not exist under that name). S5-0 reads vendor docs, not APIs. An unconfirmable id is recorded and dropped from M4.
  - Revision 3 narrows M4 to Voyage rerank-3 and rerank-3-lite plus local.
  - If neither Voyage id can be confirmed, M4 has no hosted candidate. That is a new decision for you, not a fallback the plan picks.
  - This narrowing differs from spec R7 and M4, which list Cohere and rerank-2.5-lite. S8-2's `phase1-exit.md` records the change, and the spec text is not edited in Phase 1.
- **A13. Alembic defaults to the dev DB.** `alembic/env.py` falls back to `…/fincopilot` when `DATABASE_URL` is unset. The guards are in Conventions and STOP-MIG-1.
- **A14. Postgres client tools exist only in the container** (`fincopilot-20-postgres-1`). The copy and checks use `docker exec`. The source DB is assumed to be `fincopilot`, which `baseline.md` calls the seeded dev DB used for Phase 0. Confirm at STOP-MIG-2.
- **A15. The eval manifests are gitignored** and live only in `..\fincopilot-rag\backend\evals\golden\`. They are copied into this worktree at S2-3. If `manifest.smoke.json` does not verify against the copy (the smoke conversation is missing), CLI SMOKE runs golden-mode `--offline` with `manifest.json` instead, and this is noted.
- **A16. Commit size versus D2/rule 5.** Keeping each commit ≤300 lines needs unwired builders (S3-5) and a separate dead-code deletion (S3-7). Every commit that changes behaviour (S3-6, S3-8, S4-2, S5-4a/b/c) still carries its evals changes. S3-4, S3-6, S3-7, S5-2 and S5-3a are close to the limit and have named split points.
- **A17. The tiktoken cache.** The guard blocks the cl100k_base download, so the cached file must stay in `%LOCALAPPDATA%\Temp\data-gym-cache`, which the pre-flight checks.
- **A18. The E0 re-score data does not all come from the answers file.** Your condition was that the saved answers file holds the answer text and the expected figures.
  - It holds `final_output` and `rag_used`, but not the expected figures; those are in `backend/evals/golden/v1.jsonl`.
  - The plan treats the condition as met only when the run's recorded `golden_sha256` equals the current file's hash, which held on 2026-12-11, **and** the pre-change recompute reproduces every recorded per-example `figure_match`.
  - If you want the condition read strictly (figures must be in the answers file), the re-score is deferred to the final session instead.
- **A19. How the A25 rule is read.** Your rule says implied scaling applies with "≥3 significant digits or an explicit %, $ or scale word". The current code (`evaluators.py:120-122`) never applies implicit scales to a percentage or a number with a scale word: % numbers match only `pct` figures, and a scale word fixes the scale explicitly.
  - The plan keeps both behaviours, so `"4%"` is never ×1e3.
  - It reads the rule as: implicit scales apply when **≥3 significant digits or a `$` sign**; % and scale-word numbers use their explicit or stated scale; everything else matches only at its stated scale.
  - This replaces A24's follow-up wording ("never to numbers written with % or $") for `$`: `"$4.7"` in a billions table matches. Say so if `$` should block implicit scaling instead.
- **A20. The A24 test at `test_evaluators.py:122`** (`"4.7 (millions of …)"`) has 2 significant digits. It stays a match only if the extractor reads the parenthetical "millions" as a scale word. E0 checks this first. If it is currently matched through implicit scaling, E0 either widens the scale-word detection to that parenthetical form or changes the test. Either way the commit body says which, and A25 records it.
- **A21. Step numbering in revision 3.** You named the cache S1-6. The plan puts the endpoint settings first (S1-6), then the cache (S1-7), then the parity tool (S1-8), because the cache key needs `EMBEDDING_MODEL_ID` and the base-URL host. The new config keys are written from their own step but become required only in schema 3 (S3-6), which keeps one schema bump per S-step.
- **A22. Req 48 is amended.** It said the embedding model string appears once, as `_EMBEDDING_MODEL`. It now appears once, as the default of `settings.EMBEDDING_MODEL_ID`, and `_EMBEDDING_MODEL` and `evals/common.py` read the setting. The recorded `embedding_model` therefore shows GitHub's id (for example `openai/text-embedding-3-small`) in the final session. Comparability with Phase 0 rests on the EMB-1 parity check, not on the string.
- **A23. GitHub Models is unverified.** I cannot check from here whether it serves `text-embedding-3-small`, its model id, or its limits. Step B checks them, and EMB-1's cosine ≥ 0.999 decides whether it is used. Any GitHub-side change after EMB-1 is caught by the cache header (host and model id) and by a re-run of EMB-1.
- (IDs A24 and A25 are skipped to avoid confusion with plan amendments A24/A25.)
- **A26. Embedding request budget.** About 200 requests in total (parity, corpus, questions, replay queries) may exceed GitHub Models' daily limit. The replay is scheduled last. It moves to a second day or to the OpenAI fallback (cents), with your "go".
- **A27. Voyage's free tier.** A new account without a payment method may have token-per-minute limits below one 50-document rerank request (about 40k tokens). Every M4 call would then fall back with `http_429`, which disqualifies the candidate. Step B checks this. Adding a payment method may be needed even when charges stay $0 inside the allowance.
- **A28. M10 is a paid app call.** The UI chat uses the app's own models. You said the only paid item is one `run_answers`, so the plan counts M10 as part of the same final manual testing, at cents. Say so if M10 should be dropped instead.
- **A30. Model migration (amendment, 2026-12-11).** This happens on a separate branch, `fix/model-migration`, merged to `main` before Phase 1 ends. None of that branch's work is in this plan.
  1. **Diff base.** Every scope check that used `9488d5b` (S3-11, G-S3 review, S5-5, G-END) now uses `$BASE = git merge-base HEAD origin/main`, computed when the check runs (Conventions).
     - After Phase 1 is rebased onto a `main` that contains the migration, a diff from `9488d5b` would show the migration's `backend/app/agent` changes.
     - Phase 1's own commits must still not touch `backend/app/agent`.
  2. **Costs.** The app's chat models move to `gpt-6-luna`, because `gpt-4o` and `gpt-4o-mini` shut down on 2027-01-14.
     - `run_answers` ≈ $0.10–0.30 per run, re-checked at step B.
     - The internal judge model is also being migrated, but step J stays the default for judging.
  3. **Answers baseline.** Phase 0's answers baseline was produced with `gpt-4o` and cannot be re-run after 2027-01-14.
     - The final session's answers run (luna) is the new answers baseline.
     - The Phase 0 numbers stay for reference only.
     - S8-2 records this in `phase1-exit.md`.
  4. **Flagged, not guessed.** Your earlier note said `main` may not contain Phase 0 yet. If, when a check runs, `9488d5b` (or its rebased copy) is not an ancestor of `$BASE`, then `$BASE` is older than Phase 0, and `git diff $BASE` also shows Phase 0's own changes.
     - In that case the `git log --oneline $BASE..HEAD -- <paths>` cross-check decides: the check passes only if every listed commit is outside Phase 1, that is, no subject from this plan's commit list.
     - The plan reports which case applied.
  5. **No effect on the code or measurement steps in this plan.** Nothing in this plan reads the chat or judge model names.
     - `run_answers` records `model`/`judge_model` from its CLI arguments, so `gpt-6-luna` is recorded once the migration changes those defaults.
     - J-1's rubric texts are copied from the prompt constants at J-1 time. If the migration branch changes those prompts before J-1, the rubric takes the new text, and its SHAs record that.
- **A29. The external judge's output format is defined by this plan.** It is one record per exported example: `{id, rubric_id, faithfulness, abstained}`. That matches what the internal judges produce today, so merged files score exactly as internal ones would. Who or what acts as the external judge is out of scope, and only the `--label` records it.
- **A31. Test-debt and temp-file amendment (2026-12-12, from the G-S0 review).**
  1. **S0-3** fixes the `test_document_status_stream.py` tests that fail only because of stale fixtures (`documents.conversation_id` NOT NULL, and the task's `file_type`/`conversation_id` arguments). Tests only, ≤ ~100 lines; anything needing an app change stays in `known_failures.txt` with a reason.
  2. **F1** fixes the app defect S0-1 recorded: `ingest_document` deleted the temp file only when `retries >= max_retries`, so a successful or non-retryable run leaked the file into `%TEMP%`. The file is now deleted on every exit except a scheduled retry, through one flag-guarded `finally` path. F1 is the only `backend/app` change outside the S-steps, and it does not touch retrieval code.
  3. **Gate wording.** The GATE procedure's `Select-String` is `-CaseSensitive`, and Step 1's `baseline.md` line references are corrected (`explain.uses_hnsw` line 59, `ann_truncated_count` line 92).
- **A32. Empty and whitespace tickers in the `0012` backfill (amendment, 2026-12-13, from the STOP-MIG-1 review).**
  1. **Change.** Req 66's backfill `SET ticker = upper(btrim(d.ticker))` becomes `SET ticker = NULLIF(upper(btrim(d.ticker, E' \t\r\n')), '')`. Without it, a document whose ticker is `''` or spaces gives its chunks `''`, while ingestion (req 70) writes None for the same document, and a ticker filter would treat the two differently.
  2. **Test.** `test_0012_round_trip` inserts six documents with tickers `" aapl "`, NULL, `""`, `"   "`, `"\t\t"` and `"\r\n"` (two chunks each). After `upgrade head` the chunks hold `AAPL` and then NULL for the other five, and the log line reads `6 documents, 12 chunk rows updated`.
  3. **Ingestion (S2-2).** Req 70's "non-empty" is read after stripping: `ticker = doc.ticker.strip().upper() or None`, so a whitespace-only ticker is None at ingestion too.
  4. **Resolved (2026-12-13).** Postgres `btrim(x)` strips spaces only, so the first approved form `NULLIF(upper(btrim(d.ticker)), '')` left tab- or newline-only tickers as strings while ingestion made them None. The backfill now trims `E' \t\r\n'` explicitly. `str.strip()` also strips `\f`, `\v` and Unicode whitespace; those are not covered, and no document in `fincopilot` has any whitespace-only ticker.
  5. **S2-3 consistency check** uses the same expression: `SELECT count(*) FROM document_chunks c JOIN documents d ON d.id = c.document_id WHERE c.ticker IS DISTINCT FROM NULLIF(upper(btrim(d.ticker, E' \t\r\n')), '') OR c.form_type IS DISTINCT FROM d.doc_type` returns 0. On `fincopilot` data, `ticker IS NULL` counts 288 chunks (16 documents without a ticker), not 0 as step 4 first said.
- **A33. Deviations accepted at G-S3 (2026-12-13).**
  1. **S3-7 exceeded the commit limit.** `6af7c87` changed 384 lines (70 added, 314 deleted), over the 300-line rule; the size was checked in the same command as the commit, not before it. The commit stays (no history rewrite). From S4 on, every commit's size is checked before `git commit` runs.
  2. **Startup pgvector detection is non-fatal (S3-9).** The spec does not say what happens when detection fails at startup. The lifespan logs WARNING `pgvector_detection_failed` and continues; the first `retrieve` then detects the version lazily on its own session (req 37's fallback).
  3. **Offline CLI SMOKE coverage numbers are not meaningful.** They come from `fake_embed` vectors. `merged_stage_coverage` reads 0.25 instead of S2's 1.0 because req 79 now uses the first 50 of the fused pool; `pool_recall` is unchanged.
  4. **Split commits without a named split point.** S3-5 (`75abfa2` prelude and dense leg, `85cd468` search statement) and S3-6 (`813c18c` retrieve switch, `df590e2` harness schema 3) were split to stay under 300 lines, as S3-4 was at its named split point (`584842a`, `27aca11`). Between `813c18c` and `df590e2` the harness still EXPLAINed the v1 vector statement.
  5. **Small interface choices.** `dense_leg_statement` takes the query vector as a third argument (the plan's signature omitted it). The v2 body keeps the name `_retrieve_v2` after S3-7. `ticker`/`doc_type` normalisers live in `app/schemas/tools/document_retrieval.py` (S3-10) and are shared by the tool validators and replay.
- **A34. The `RERANK_ENABLED` grep in S5-4a (2026-12-13).** The plan's check "`git grep RERANK_ENABLED` prints nothing" cannot hold literally: `check_results` must still require `RERANK_ENABLED` in schema 1–3 files (req 89), so the key name stays in its v1–3 key set, in comments and in the tests that pin those schemas. The check is read as "no setting reads it": `git grep -nE "settings\.RERANK_ENABLED|RERANK_ENABLED:"` prints nothing (`97ae228`).
- **A35. A rerank response must hold exactly `top_n` items (2026-12-13).** Req 16 rejects more than `top_n`; fewer would leave `final` shorter than req 30's result count, so `parse_ranked` also treats a short list as `invalid_response` and the fused order stands (`bae6adb`).
- **A36. Test seams in the mocked end-to-end test (2026-12-13).**
  1. **FTS-only chunk (S6-1).** The 108a corpus has 40 chunks, fewer than `DENSE_K = 100`, so the dense leg returns every chunk and no chunk can be FTS-only. The test cuts `retrieval.DENSE_K` to 3, as S3-8's `test_cosine_for_fts_only_candidate` cuts it to 2. One distractor slot (10-Q chunk 9) holds the designed chunk "Shipments of iPhones rose over successive quarters.": fake cosine 0 against e002, FTS `or` match through `iphon`, no `and` match.
  2. **Breaker versus gate 3 (S6-2).** A smoke run makes 9 rerank calls (3 answerable questions × k5/k10/k50), so with a failing fake the breaker opens after the 5th call and e003's k10 call (the 8th) is `circuit_open`, not `fallback`. Req 107 reads every question's k10 trace, so the fallback cases raise `client.BREAKER_THRESHOLD`; the breaker keeps its own case at the default threshold (5 failing calls, then no transport request). The same interaction applies to M8's live forced-timeout smoke (5 questions × 3 calls): from the 6th call on, traces read `circuit_open`; M8 should read the first questions' traces or expect the breaker.
  3. **Fast timeout.** The timeout case sets `RERANK_TIMEOUT_S = 0.05`; the fake sleeps an hour, so the deadline is what ends each call.
- **A37. External judge `faithfulness` rule (decided 2026-12-14; replaces J-2's "required for answerable examples and null for unanswerable ones").**
  - **Where the rubric applies.** "Applies" is the internal judge's condition: answerable, `rag_used` and a non-empty answer. The export marks it per example (`faithfulness_applies`). Where it applies, `faithfulness` is a number in [0, 1], or null only together with `no_factual_claims: true` (the rubric's 0/0 case, which has no number). Null without the marker is rejected.
  - **Where it does not apply** (unanswerable, no retrieved chunks, empty answer): `faithfulness` is null; a number or the marker is rejected. The key is required on every record; `no_factual_claims`, when present, is a boolean.
  - **Parity.** `recorded_judge_output` rebuilds judge output from an internally judged file; a recorded 0/0 claim count (Phase 0's q022) becomes the marker, and Phase 0 metrics reproduce exactly. Phase 0's q012 and q013 (`rag_used=false`) need null.
  - `rubrics/v1.json` documents the marker in `record` and in the faithfulness `output`; the rubric texts and their SHAs are unchanged.
