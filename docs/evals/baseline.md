# RAG Phase 0 baseline

> **Status.** The **retrieval** baseline is final: two full runs with run-to-run variance. The **answers** baseline is **PROVISIONAL**: one full run, recorded before plan A23, in which `document_retrieval` timed out inside the agent for 4 questions (q009, q010, q012, q013). 2 of them (q012, q013) counted as `routed_away`. The second answers run, the replays and the remaining measurements are deferred to the final measurement session (see [Pending](#pending-for-the-final-measurement-session)).

All runs are on git SHA `409b11bd5a0540a08997fbc54c3ed11bdd9b3f77` with a clean tree, against the same seeded dev DB (10 filings, 3116 chunks) and golden set v1 (60 questions: 52 answerable, 8 unanswerable). Spec: `docs/specs/rag-eval-harness.md`; plan: `docs/specs/rag-eval-harness-plan.md` (step B2). Result files live in `backend/evals/results/`, which is gitignored.

## Runs used

| run | file | run_id | started (UTC) | duration_s | errors | complete |
|---|---|---|---|---|---|---|
| retrieval run 1 | `retrieval-20261209T194023Z-409b11b.json` | `555d77fa-70e4-4452-b478-5b35ca727f78` | 2026-12-09T19:37:41Z | 156.7 | 0 | true |
| retrieval run 2 | `retrieval-20261209T194215Z-409b11b.json` | `3751b26f-c112-4c63-b503-653fd9a2d3cf` | 2026-12-09T19:40:26Z | 101.8 | 0 | true |
| answers run 1 (provisional) | `answers-20261209T194854Z-409b11b.json` | `407ce41d-d509-47da-81f0-580d2b412581` | 2026-12-09T19:42:27Z | 387.0 | 0 | true |

- `python -m evals.check_results --retrieval retrieval-20261209T194023Z-409b11b.json --answers answers-20261209T194854Z-409b11b.json` exits 0.
- LangSmith experiment of answers run 1: `rag-p0-b38baea8` (dataset `fincopilot-rag-golden-v1`).
- Not used: two retrieval runs that overlapped by accident (moved aside; same metrics, durations not comparable), and two answers run-2 attempts that failed on network errors and then on exhausted OpenAI credit (22 of 60 then 0 of 60 completed).

## Smoke run on the baseline SHA (B0)

- Retrieval: `retrieval-smoke-20261209T153113Z-409b11b.json` (Hit@5 0.750, MRR@5 0.500)
- Answers: `answers-smoke-20261209T153213Z-409b11b.json` (errors 0, figure_match 1.000, faithfulness 1.000, correct_abstention 1.000)
- Git SHA `409b11bd5a0540a08997fbc54c3ed11bdd9b3f77`, git_dirty false. `seed --smoke --reset`, `validate --smoke` and `check_results --smoke` all exited 0; seed, validate and both runners took about 2 minutes.

## Config snapshot

From each run's `config` (spec reqs 74–78). `—` marks a key that runner does not record. The `explain` plans are summarised under [Baseline notes](#baseline-notes).

| key | retrieval 1 | retrieval 2 | answers 1 |
|---|---|---|---|
| `git_sha` | `409b11bd5a0540a08997fbc54c3ed11bdd9b3f77` | `409b11bd5a0540a08997fbc54c3ed11bdd9b3f77` | `409b11bd5a0540a08997fbc54c3ed11bdd9b3f77` |
| `git_dirty` | false | false | false |
| `timestamp_utc` | `2026-12-09T19:37:41Z` | `2026-12-09T19:40:26Z` | `2026-12-09T19:42:27Z` |
| `python_version` | `3.11.9` | `3.11.9` | `3.11.9` |
| `langsmith_version` | `0.16.8` | `0.16.8` | `0.16.8` |
| `ROUTER_MODEL` | `gpt-4o-mini` | `gpt-4o-mini` | `gpt-4o-mini` |
| `PLANNER_MODEL` | `gpt-4o-mini` | `gpt-4o-mini` | `gpt-4o-mini` |
| `TOOL_SELECTOR_MODEL` | `gpt-4o-mini` | `gpt-4o-mini` | `gpt-4o-mini` |
| `SYNTHESIZER_MODEL` | `gpt-4o` | `gpt-4o` | `gpt-4o` |
| `model` | — | — | `gpt-4o` |
| `judge_model` | — | — | `gpt-4o` |
| `embedding_model` | `text-embedding-3-small` | `text-embedding-3-small` | `text-embedding-3-small` |
| `HYBRID_SEARCH_ALPHA` | 0.700 | 0.700 | 0.700 |
| `RERANK_ENABLED` | false | false | false |
| `hnsw_ef_search` | `40` | `40` | `40` |
| `pgvector_version` | `0.8.2` | `0.8.2` | `0.8.2` |
| `document_count` | 10 | 10 | 10 |
| `chunk_count` | 3116 | 3116 | 3116 |
| `golden_sha256` | `836d2c5e5c15d959c9e19ff79d6e1e38325ca12b7d32446577d2d4d83c287574` | `836d2c5e5c15d959c9e19ff79d6e1e38325ca12b7d32446577d2d4d83c287574` | `836d2c5e5c15d959c9e19ff79d6e1e38325ca12b7d32446577d2d4d83c287574` |
| `golden_question_count` | 60 | 60 | 60 |
| `manifest_sha256` | `d27109814749484493bafefa196b7e2aecbd00143dbd66839292ff786e121d80` | `d27109814749484493bafefa196b7e2aecbd00143dbd66839292ff786e121d80` | `d27109814749484493bafefa196b7e2aecbd00143dbd66839292ff786e121d80` |
| `corpus_sha256` | `efcfe8e8f2f9ce95c139854527c3ff8d4443d8efe1afb5c5e9235463a8f5038a` | `efcfe8e8f2f9ce95c139854527c3ff8d4443d8efe1afb5c5e9235463a8f5038a` | `efcfe8e8f2f9ce95c139854527c3ff8d4443d8efe1afb5c5e9235463a8f5038a` |
| `judge_prompt_sha256` | — | — | faithfulness: `9b98dcd87e7088e06cd1da6fd53fa27d3234bd38225e8fd312e79f427bb3b034`<br>abstention: `2eb8f6de79bcbff0c1aab5ca0f37fd6d5044adead1541d95314672bdba5ddd78` |
| `live_tools` | — | — | false |
| `stubbed_tools` | — | — | `company_comparator`, `document_finder`, `financial_data`, `web_search` |
| `not_registered` | — | — | `news_fetch` |
| `smoke` | false | false | false |
| `cli_args` | golden: `evals/golden/v1.jsonl`<br>manifest: `evals/golden/manifest.json`<br>out: `None`<br>replay: `None`<br>smoke: `False`<br>no_trace: `False`<br>ls_project: `None` | golden: `evals/golden/v1.jsonl`<br>manifest: `evals/golden/manifest.json`<br>out: `None`<br>replay: `None`<br>smoke: `False`<br>no_trace: `False`<br>ls_project: `None` | golden: `evals/golden/v1.jsonl`<br>manifest: `evals/golden/manifest.json`<br>out: `None`<br>model: `gpt-4o`<br>judge_model: `gpt-4o`<br>concurrency: `2`<br>smoke: `False`<br>live_tools: `False`<br>no_langsmith: `False`<br>no_trace: `False`<br>ls_project: `None`<br>limit: `None`<br>stubbed_tools: `['company_comparator', 'document_finder', 'financial_data', 'web_search']`<br>not_registered: `['news_fetch']` |
| `explain.uses_hnsw` | false | false | false |

### Corpus (pinned in `backend/evals/golden/corpus.json`)

| document | form | period | accession | sha256 (A21) | chunks |
|---|---|---|---|---|---|
| `AAPL_10-K_2026-09-26.htm` | 10-K | 2026-09-26 | 0000320193-26-000026 | `bc6e71908b83b5260b23271176e4b8b709094670cb0f3bd8a9a44a9c91df8cbb` | 103 |
| `AAPL_10-Q_2026-06-27.htm` | 10-Q | 2026-06-27 | 0000320193-26-000020 | `4ad5bea67cedfa7542d623900355cc8d143ef95c1acc135a597f2eedabdb9177` | 46 |
| `MSFT_10-K_2026-06-30.htm` | 10-K | 2026-06-30 | 0001193125-26-323660 | `4bcf2da2871acc19e32c5a62f36f6d83d6aae03cdc4aaa9a86a9a21ee8223f02` | 297 |
| `MSFT_10-Q_2026-09-30.htm` | 10-Q | 2026-09-30 | 0001193125-26-436133 | `d10f941a8e6d228803e8fb250308384b34a6add1d0d83dee9693a25f9fdb61ae` | 178 |
| `NVDA_10-K_2026-01-25.htm` | 10-K | 2026-01-25 | 0001045810-26-000021 | `73d81f5a111abcf72426c840871e76f5f5edc9631f436d495a86b6f87306d58b` | 130 |
| `NVDA_10-Q_2026-07-26.htm` | 10-Q | 2026-07-26 | 0001045810-26-000075 | `e2634e509c241c5f45e3f6c115dc38a85645e5fdbee760b4a04f5e9035f6f7a9` | 76 |
| `JPM_10-K_2025-12-31.htm` | 10-K | 2025-12-31 | 0001628280-26-008131 | `4d9febdbc2038dcdca8726053286df4cbbfd48885051cbd781efcc3becb66a23` | 1145 |
| `JPM_10-Q_2026-09-30.htm` | 10-Q | 2026-09-30 | 0001628280-26-069523 | `3d08b6c5f4b5d8ea82b96dec6d620757783f3abb10d593655ffbc176fda02bf4` | 657 |
| `XOM_10-K_2025-12-31.htm` | 10-K | 2025-12-31 | 0000034088-26-000045 | `3591db2246ab14c52465d32f69b459b000919c141a5656c81cf59acf0a805be8` | 249 |
| `XOM_10-Q_2026-06-30.htm` | 10-Q | 2026-06-30 | 0000034088-26-000093 | `a258b9e876acf7c68dd26a64d1cc51dbe9b6aae76fd1b6ad5b37c83e5721de13` | 235 |

## Retrieval baseline (raw golden questions)

`top_k=5` headline and `top_k=50` diagnostic pass; n = 52 answerable questions (the 8 unanswerable are skipped). any_hit@5 and doc_matched_hit@5 are diagnostics.

| metric | run 1 | run 2 | mean | |Δ| |
|---|---|---|---|---|
| Hit@5 | 0.558 | 0.558 | 0.558 | 0.000 |
| MRR@5 | 0.485 | 0.485 | 0.485 | 0.000 |
| nDCG@5 | 0.504 | 0.504 | 0.504 | 0.000 |
| evidence_coverage@5 | 0.625 | 0.625 | 0.625 | 0.000 |
| any_hit@5 | 0.692 | 0.692 | 0.692 | 0.000 |
| doc_matched_hit@5 | 0.558 | 0.558 | 0.558 | 0.000 |
| pool Recall@50 | 0.875 | 0.875 | 0.875 | 0.000 |
| vector stage coverage@50 | 0.962 | 0.962 | 0.962 | 0.000 |
| FTS stage coverage@50 | 0.279 | 0.279 | 0.279 | 0.000 |
| merged stage coverage@50 | 0.962 | 0.962 | 0.962 | 0.000 |
| ann_truncated_count | 0 | 0 | — | — |

### Retrieval by category (mean of runs 1 and 2)

| category | n | Hit@5 | MRR@5 | nDCG@5 | evidence_coverage@5 | any_hit@5 | pool Recall@50 | FTS coverage@50 | max |Δ| (run 1 vs 2) |
|---|---|---|---|---|---|---|---|---|---|
| figure_text | 12 | 0.667 | 0.478 | 0.523 | 0.667 | 0.667 | 1.000 | 0.333 | 0.000 |
| figure_table | 12 | 0.583 | 0.378 | 0.429 | 0.583 | 0.583 | 0.917 | 0.333 | 0.000 |
| narrative | 12 | 0.917 | 0.806 | 0.833 | 0.917 | 0.917 | 0.917 | 0.333 | 0.000 |
| cross_period | 8 | 0.375 | 0.323 | 0.365 | 0.562 | 0.750 | 0.812 | 0.125 | 0.000 |
| cross_company | 8 | 0.000 | 0.338 | 0.231 | 0.250 | 0.500 | 0.625 | 0.188 | 0.000 |

### Questions with `hit_at_5 == 0` in both runs (23 of 52)

| id | category | any_hit@5 | first rank @50 per evidence item | question |
|---|---|---|---|---|
| q001 | figure_text | 0 | 38 | How many full-time equivalent employees did Apple have at the end of fiscal 2026? |
| q007 | figure_text | 0 | 10 | How much did Apple spend repurchasing its common stock in the third quarter of fiscal 2026? |
| q011 | figure_text | 0 | 1 | How many full-time employees did Microsoft have as of June 30, 2026? |
| q019 | cross_period | 0 | 7, 9 | How did Microsoft Cloud revenue in the first quarter of fiscal 2027 compare with its full fiscal 2026 total? |
| q022 | figure_text | 0 | 9 | How many employees did NVIDIA have at the end of fiscal 2026? |
| q025 | figure_table | 0 | — | What were NVIDIA's diluted earnings per share for fiscal 2026? |
| q027 | narrative | 0 | — | Why did NVIDIA's gross margin decline in fiscal 2026? |
| q029 | cross_period | 1 | —, 4 | How did NVIDIA's revenue for the first half of fiscal 2027 compare with its revenue for all of fiscal 2026? |
| q030 | cross_period | 0 | — | How did NVIDIA's gross margin in fiscal 2026 compare with fiscal 2025? |
| q035 | figure_table | 0 | 16 | What was JPMorgan Chase's net income for the first nine months of 2026? |
| q036 | figure_table | 0 | 50 | What was JPMorgan Chase's Standardized CET1 capital ratio at September 30, 2026? |
| q037 | figure_table | 0 | 8 | What was JPMorgan Chase's provision for credit losses in 2025? |
| q040 | cross_period | 1 | 10, 4 | How did JPMorgan Chase's net interest income growth in the third quarter of 2026 compare with its growth for full-year 2025? |
| q045 | figure_table | 0 | 44 | What was ExxonMobil's U.S. net liquids production in the second quarter of 2026? |
| q050 | cross_period | 1 | 10, 2 | How did ExxonMobil's oil-equivalent production in the second quarter of 2026 compare with its full-year 2025 level? |
| q053 | cross_company | 0 | —, — | Which had more full-time employees at the end of its latest fiscal year, Apple or Microsoft? |
| q054 | cross_company | 0 | —, 3 | Which grew operating income faster in its fiscal 2026, NVIDIA or Microsoft? |
| q055 | cross_company | 1 | —, 2 | Compare ExxonMobil's and JPMorgan Chase's net income for 2025. |
| q056 | cross_company | 1 | 18, — | Whose total gross margin percentage was higher in fiscal 2026, Apple's or NVIDIA's? |
| q057 | cross_company | 0 | 12, 36 | Which reported more revenue in its most recent quarter: Apple for the quarter ended June 27, 2026, or Microsoft for the quarter ended September 30, 2026? |
| q058 | cross_company | 0 | 33, — | For the quarter ended September 30, 2026, which earned more net income, JPMorgan Chase or Microsoft? |
| q059 | cross_company | 1 | 12, 1 | Compare NVIDIA's net income for its second quarter of fiscal 2027 with ExxonMobil's second-quarter 2026 earnings. |
| q060 | cross_company | 1 | 41, 1 | How did ExxonMobil's year-end 2025 workforce compare in size with JPMorgan Chase's? |

`—` means the evidence item has no relevant chunk in the top 50.

## Answers baseline: PROVISIONAL (one run)

Headless agent, live-data tools stubbed, judge `gpt-4o`, `--concurrency 2`, n = 60. Faithfulness is averaged over answerable questions only (A22). `routed_away_rate` sits beside `retrieval_miss_rate` and `retrieval_miss_rate_given_routed` (req 80).

| metric | run 1 (as recorded) |
|---|---|
| error_rate | 0.000 |
| figure_match_rate | 0.700 |
| figure_recall | 0.762 |
| faithfulness_mean (answerable) | 0.882 |
| correct_abstention_rate | 1.000 |
| false_abstention_rate | 0.135 |
| rag_used_rate (answerable) | 0.962 |
| routed_away_rate | 0.038 |
| retrieval_miss_rate | 0.346 |
| retrieval_miss_rate_given_routed | 0.360 |
| retrieval_empty_rate | 0.000 |
| retrieval_hit_rate | 0.615 |

- figure_match 0.700 was scored under the pre-A25 rule (implicit scales for any number without a scale word).
- figure_match re-scored offline (A25): 0.700 (was 0.700). Per-question flips: none (0 of 40 examples with key figures). Source: this run's answers file with `golden/v1.jsonl` (SHA-256 matches the run's `golden_sha256`); the pre-change recompute reproduced every recorded score. `figure_recall` was not re-scored. See `rag-eval-harness-plan.md` A25.

### Counters

| counter | run 1 |
|---|---|
| n | 60 |
| error_count | 0 |
| router_override_hits | 0 |
| filters_used_count | 0 |
| citations_out_of_range_total | 0 |
| judge_errors | 0 |
| stubbed_tool_calls | {} |
| live_tools | false |
| ann_truncated_count (retrieval runs 1 / 2) | 0 / 0 |
| explain.uses_hnsw (retrieval runs 1 / 2) | false / false |

### Answers by category (run 1)

| category | n | figure_match | figure_recall | faithfulness | correct_abstention | false_abstention | routed_away | retrieval_miss | rag_used | error_rate |
|---|---|---|---|---|---|---|---|---|---|---|
| figure_text | 12 | 0.750 | 0.750 | 0.900 | n/a | 0.167 | 0.083 | 0.333 | 0.917 | 0.000 |
| figure_table | 12 | 0.833 | 0.833 | 0.879 | n/a | 0.083 | 0.083 | 0.333 | 0.917 | 0.000 |
| narrative | 12 | n/a | n/a | 0.922 | n/a | 0.083 | 0.000 | 0.083 | 1.000 | 0.000 |
| cross_period | 8 | 0.625 | 0.688 | 0.823 | n/a | 0.125 | 0.000 | 0.375 | 1.000 | 0.000 |
| cross_company | 8 | 0.500 | 0.750 | 0.863 | n/a | 0.250 | 0.000 | 0.750 | 1.000 | 0.000 |
| unanswerable | 8 | n/a | n/a | n/a | 1.000 | n/a | n/a | n/a | n/a | 0.000 |

### Why it is provisional: retrieval timeouts inside the agent

The run predates plan A23. In these questions a `document_retrieval` call raised `APITimeoutError` ("Request timed out.", from the B1 log) and the executor recorded an error envelope, so the example was not marked errored:

| id | category | document_retrieval steps (status) | recorded outcome | figure_match | counted as routed_away |
|---|---|---|---|---|---|
| q009 | narrative | step_0: error, step_1: ok | retrieval_hit | n/a | no |
| q010 | cross_period | step_0: error, step_1: ok | retrieval_miss | 0 | no |
| q012 | figure_text | step_0: error, step_1: error | routed_away | 0 | **yes** |
| q013 | figure_table | step_0: error, step_1: error | routed_away | 0 | **yes** |

Under A23 these 4 examples would be errored and excluded from the outcome rates. Recomputed offline from the same file (no new run):

| metric | as recorded | A23 applied (4 errored) |
|---|---|---|
| error_count | 0 | 4 |
| routed_away_rate | 0.038 | 0.000 |
| retrieval_miss_rate | 0.346 | 0.354 |
| retrieval_miss_rate_given_routed | 0.360 | 0.354 |
| retrieval_empty_rate | 0.000 | 0.000 |
| retrieval_hit_rate | 0.615 | 0.646 |

Under A23 the errored examples would also fail figure match where they have key figures, and drop out of the other means. The final measurement session measures that directly instead of patching this file.

## Run-to-run variance

Retrieval: the two runs side by side for every headline and diagnostic metric (also in the `|Δ|` column above).

| metric | run 1 | run 2 | |Δ| |
|---|---|---|---|
| retrieval Hit@5 | 0.558 | 0.558 | 0.000 |
| retrieval MRR@5 | 0.485 | 0.485 | 0.000 |
| retrieval nDCG@5 | 0.504 | 0.504 | 0.000 |
| retrieval evidence_coverage@5 | 0.625 | 0.625 | 0.000 |
| retrieval any_hit@5 | 0.692 | 0.692 | 0.000 |
| retrieval doc_matched_hit@5 | 0.558 | 0.558 | 0.000 |
| retrieval pool Recall@50 | 0.875 | 0.875 | 0.000 |
| retrieval vector stage coverage@50 | 0.962 | 0.962 | 0.000 |
| retrieval FTS stage coverage@50 | 0.279 | 0.279 | 0.000 |
| retrieval merged stage coverage@50 | 0.962 | 0.962 | 0.000 |
| answers error_rate | 0.000 | pending | pending |
| answers figure_match_rate | 0.700 | pending | pending |
| answers figure_recall | 0.762 | pending | pending |
| answers faithfulness_mean (answerable) | 0.882 | pending | pending |
| answers correct_abstention_rate | 1.000 | pending | pending |
| answers false_abstention_rate | 0.135 | pending | pending |
| answers rag_used_rate (answerable) | 0.962 | pending | pending |
| answers routed_away_rate | 0.038 | pending | pending |
| answers retrieval_miss_rate | 0.346 | pending | pending |
| answers retrieval_miss_rate_given_routed | 0.360 | pending | pending |
| answers retrieval_empty_rate | 0.000 | pending | pending |
| answers retrieval_hit_rate | 0.615 | pending | pending |

Questions whose per-question result differs between runs (req 80):

| field | count | ids |
|---|---|---|
| `hit_at_5` (retrieval) | 0 | — |
| `figure_match` (answers) | pending | needs a second answers run |
| `abstention_correct` (answers) | pending | needs a second answers run |

Retrieval is deterministic for a fixed corpus and query embedding, so zero variance is expected; answers variance comes from the LLM calls and is what the second run measures.

## Replay vs raw-question retrieval

**Not run (pending).** Replay (`run_retrieval --replay <answers.json>`, req 47) re-embeds the queries the agent sent to `document_retrieval`, which needs OpenAI. For reference, the raw-question numbers it will be compared with: Hit@5 0.558, any_hit@5 0.692.

## Durations vs requirements 81–83 (measured, not gated; A11)

| what | measured | requirement | met |
|---|---|---|---|
| `run_retrieval` runs 1 / 2 (52 questions, 104 `retrieve` calls) | 156.7 s / 101.8 s | ≤ 10 min (req 81) | yes |
| `run_answers` run 1 (60 questions, `--concurrency 2`) | 387.0 s | ≤ 60 min (req 82) | yes |
| `seed` (10 filings, G1, whole-run `elapsed_s`) | 239.0 s | ≤ 30 min, cached downloads excluded (req 83) | yes |

The seed time includes downloading 9 of the 10 filings, so it is an upper bound for req 83.

## Cost

Not captured: result files record no token usage. Spend for the B1 window (retrieval runs, answers run 1 and the failed run-2 attempts) is only visible on the OpenAI billing page, and the account ran out of credit during B1. The STOP-4 estimate was $6–12 for two answers runs; retrieval runs pay only for query embeddings.

## Secrets scan (req 7)

- Scanned all 18 files in `backend/evals/results/` (B0 smoke, B1 full runs and earlier smoke runs) for the configured values of `CLERK_SECRET_KEY`, `DATABASE_URL`, `LANGSMITH_API_KEY`, `OPENAI_API_KEY`, `REDIS_URL`, `SEC_EDGAR_CONTACT_EMAIL`, `SERPER_API_KEY`, and for the generic shapes: OpenAI key shape `sk-…`; LangSmith key shape `lsv2_…`; Postgres URL `postgres…://`.
- Result: **no match in any file.**

## Baseline notes

- **`explain.uses_hnsw` is false: exact search.** At this corpus size the planner filters on `ix_document_chunks_user_id_document_id` and sorts by cosine distance instead of using the HNSW index. Vector retrieval is an exact nearest-neighbour search, `hnsw_ef_search` (40) has no effect, and `ann_truncated_count` is 0 by construction. The baseline measures retrieval without ANN approximation. **Phase 1 input:** re-check the plan, and `ef_search`, once the corpus is large enough for HNSW to be chosen.
- **Rerank off** (`RERANK_ENABLED=false`); hybrid alpha 0.7.
- **Live-data tools stubbed** (`company_comparator`, `document_finder`, `financial_data`, `web_search`); `stubbed_tool_calls` counts how often the agent reached for them.
- **Relevance is quote-based** (req 34): a chunk is relevant when it contains a 60-character window of the normalised evidence quote. Parser duplication (audit F5) makes several chunks match one quote.
- **@50 ranks are not @5 ranks.** The hybrid pool is `candidate_k = top_k × 3` and BM25 is min-max normalised within that pool, so the two passes can order the same chunks differently. In 3 of 52 questions they disagree: q011 item 1 (@5 —, @50 1); q054 item 2 (@5 —, @50 3); q056 item 1 (@5 5, @50 18). q011 is a Hit@5 miss whose evidence is rank 1 in the @50 pass. **Phase 1 input**, and relevant to the pending nDCG@10 measurement: a deeper `top_k` changes the ranking, not only the cut-off.

## Pending for the final measurement session

Deferred because no OpenAI credit was available; run on one SHA with a clean tree, one run at a time:

1. `python -m evals.run_answers` twice on a HEAD that includes A23 (`a1c2095`). They replace the provisional answers baseline and give its run-to-run variance and the `figure_match` / `abstention_correct` flip counts.
2. `python -m evals.run_retrieval --replay <answers.json>` for each of those two runs, for the replay vs raw comparison.
3. The nDCG@10 measurement.
4. `check_results` on each retrieval/answers pair, then update this file and drop the PROVISIONAL label.

## Findings carried to later phases

From plan A22 and the A15/A16/A18/A20 follow-ups; none is fixed in Phase 0.

- **Phase 1, FTS recall.** `websearch_to_tsquery` ANDs every term of a natural-language question, so FTS often returns nothing and the merged pool is the vector pool. FTS stage coverage@50 here is 0.279 against vector 0.962. Evaluate OR semantics or term selection.
- **Phase 1, exact vs ANN search.** `uses_hnsw=false`; see Baseline notes.
- **Phase 1, pool-dependent ranking.** Ranks change with `top_k`; see Baseline notes.
- **Phase 3, router.** The router classified every smoke question `complex`; `router_override_hits` is 0 here, so all 60 classifications come from the LLM.
- **Phase 2, parser duplication (audit F5).** `_parse_html`'s nested `find_all` emits the same text several times.
- **A15.** LangSmith `read_run()` and `list_runs()` are deprecated, with removal after 2027-01-31; migrate before then. Add a lock file in Phase 5.
- **A16.** Set `SEC_EDGAR_CONTACT_EMAIL` on Railway; otherwise production sends a placeholder contact in the EDGAR User-Agent.
- **A18.** Circular import `app.services.sec_edgar` → `app.tools` → `document_finder` → `sec_edgar`.
- **A20.** The EDGAR filing-index hotfix `764d7e3` still has to be cherry-picked to `main`.
- **A23 limits.** Tool errors are matched on message text, so an empty-message timeout, a 429 or a 5xx is not treated as a network failure.

