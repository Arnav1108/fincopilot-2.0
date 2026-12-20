# gpt-6-luna live smoke run (model migration, L-1)

- **Spec:** `docs/specs/model-migration.md` (live verification, D6, D8). **Plan:** `docs/specs/model-migration-plan.md` (STOP-LIVE, L-1, S7).
- **Date:** 2026-12-13 local (runs started 2026-12-12T18:46Z UTC). Approved by "go" with a hard cap of $0.10.
- **Code:** git SHA `0f132999f85bab8cbc10164fabcea2ba65d51782` on `fix/model-migration`, `git_dirty: false`.
- **Database:** `fincopilot_mig_eval`, a `pg_dump | pg_restore` copy of `fincopilot` made at E-1, behind the `EndsWith('/fincopilot_mig_eval')` guard. `fincopilot` was not used.

## Prices (re-read 2026-12-12, gpt-6-luna model page and pricing page)

| item | price per 1M tokens |
|---|---|
| gpt-6-luna input / cached input / output (Standard) | $0.10 / $0.01 / $0.50 |
| gpt-6-luna over 272K input tokens | $0.20 / $0.02 / $0.75 |
| text-embedding-3-small | $0.02 |

The two pages agree; neither shows a last-updated date.

## Commands

From `backend\`. Each command ran in its own PowerShell call, so the env lines were repeated before each one and removed after it.

```
$env:DATABASE_URL = ((Get-Content .env | Select-String -CaseSensitive '^DATABASE_URL=').Line.Split('=',2)[1]) -replace '/fincopilot$','/fincopilot_mig_eval'
if (-not $env:DATABASE_URL.EndsWith('/fincopilot_mig_eval')) { throw 'wrong DB' }
$env:LANGCHAIN_TRACING_V2 = "false"; $env:LANGSMITH_API_KEY = "lsv2-dummy-offline"
.\venv\Scripts\python.exe -m evals.run_retrieval --smoke --no-trace
.\venv\Scripts\python.exe -m evals.run_answers --smoke --no-langsmith --no-trace
.\venv\Scripts\python.exe -m evals.check_results --smoke --no-langsmith --retrieval evals\results\retrieval-smoke-20261212T184618Z-0f13299.json --answers evals\results\answers-smoke-20261212T184703Z-0f13299.json
Remove-Item Env:DATABASE_URL, Env:LANGCHAIN_TRACING_V2, Env:LANGSMITH_API_KEY
```

Each command ran once. Nothing was re-run.

## Result

| command | exit | notes |
|---|---|---|
| `run_retrieval --smoke` | 0 | 4 answerable, 0 errors, 11.1 s |
| `run_answers --smoke` | 0 | 5 examples, 0 errors, 0 judge errors, 29.6 s |
| `check_results --smoke` | 0 | "pass every check" |

- No OpenAI 400 or 404, no traceback, and no `[error]` or `[warning]` lines in any of the three logs.
- Result files (gitignored, in `backend/evals/results/`):
  - `retrieval-smoke-20261212T184618Z-0f13299.json` / `.md`
  - `answers-smoke-20261212T184703Z-0f13299.json` / `.md` (run_id `e21e1dd2-5210-476d-8f5b-323fbc779e98`)

### Metrics vs B0 (`docs/evals/baseline.md`, smoke on the baseline SHA, gpt-4o / gpt-4o-mini)

| metric | B0 | gpt-6-luna |
|---|---|---|
| errors | 0 | 0 |
| figure_match_rate | 1.000 | **0.667** (2 of 3) |
| faithfulness_mean | 1.000 | 1.000 |
| correct_abstention_rate | 1.000 | 1.000 |
| false_abstention_rate | not recorded in baseline.md | 0.250 (q001) |
| retrieval Hit@5 / MRR@5 (`run_retrieval`) | 0.750 / 0.500 | 0.750 / 0.500 |

**The one drop: q001** (figure_text, "How many full-time equivalent employees did Apple have at the end of fiscal 2026?").
- The tool selector (router: `simple`) sent the question unchanged as the retrieval query. The agent's retrieval was a miss (`retrieval_outcome: retrieval_miss`): the gold chunk was not in the 5 chunks given to the synthesizer.
- The synthesizer then declined: "The provided excerpts do not state Apple's full-time-equivalent employee count at the end of fiscal 2026…". That is faithful to the chunks it had (no unsupported claims), but it counts as a figure_match miss and a false abstention.
- `run_retrieval` scores the raw golden questions without any model, and its Hit@5 matches B0. So the drop comes from the agent path, most likely the tool selector's query or the synthesizer's willingness to answer. This run can't tell which: B0's per-question records are in a result file this worktree doesn't hold. With 5 questions, one miss moves figure_match by 0.333.
- **Note 2026-12-20.** Read from the result files: luna routed q001 `simple` and the tool selector passed the question verbatim. B0 (`answers-smoke-20261209T153213Z-409b11b.json`, planner `gpt-4o-mini`) routed it `complex`, and the planner sent `full-time equivalent employees`: retrieval hit, figure correct.

### Config snapshot (from the answers result file)

- `ROUTER_MODEL`, `PLANNER_MODEL`, `TOOL_SELECTOR_MODEL`, `SYNTHESIZER_MODEL`, `JUDGE_MODEL`, `SUMMARY_MODEL`, `MEMORY_EXTRACTION_MODEL`, `TITLE_MODEL`: all `gpt-6-luna`; `model` and `judge_model`: `gpt-6-luna`.
- `*_REASONING_EFFORT`: `none` for every step except `JUDGE_REASONING_EFFORT: low`.
- `*_TEMPERATURE`: all `null` (not sent).
- `embedding_model: text-embedding-3-small`; `live_tools: false`; stubbed tools `company_comparator`, `document_finder`, `financial_data`, `web_search`.
- `document_count: 1`, `chunk_count: 103` (smoke scope); `manifest_sha256: b424dbd3…`; `golden_question_count: 5`.

## Cost

- **Observed cost: not captured.** Result files record no token usage, and the OpenAI usage page was not read.
- **Estimate:** about $0.025 (about 145K input and 10K output tokens for the agent, about 5K judge reasoning tokens, and under 5K embedding tokens). This is under the $0.10 cap, but the cap was not measured.

## Deviations

- `LANGSMITH_API_KEY` was set to the dummy value on every run. This was a standing instruction, but the command list shown at STOP-LIVE left it out.
- Title, summary and memory extraction are not in the eval graph and were not exercised. The production smoke check in the spec covers them.
