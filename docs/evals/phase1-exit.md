# Phase 1 exit: retrieval v2 code gate and deferred measurements

Phase 2 (ingestion v2) has its own exit record: `docs/evals/phase2-exit.md`.

Phase 1 (`docs/specs/retrieval-v2.md`, plan `docs/specs/retrieval-v2-plan.md`) ships retrieval
v2 behind settings, with every default equal to Phase 0 behaviour (`FUSION=linear`,
`FTS_MODE=and`, `RERANK_PROVIDER=passthrough`). Under D12, Phase 1 made no live OpenAI,
rerank-vendor or EDGAR call. Every quality and latency number is a deferred measurement (below).

## Code exit gate (G-END, reqs 105–107)

Run on `4e6b769` (branch `rag/p1-retrieval`), 2026-12-14, from `backend/`, with dummy keys
(`OPENAI_API_KEY=sk-dummy-offline`, `LANGSMITH_API_KEY=lsv2-dummy-offline`,
`VOYAGE_API_KEY=dummy-voyage`, `COHERE_API_KEY=dummy-cohere`, `LANGCHAIN_TRACING_V2=false`).
The suite's conftest blocks every non-loopback connection; CLI runs add the same netblock via
`PYTHONPATH`. The DB for CLI runs is the eval copy `fincopilot_p1_eval` (Alembic 0012).

| Gate | Command | Result |
|---|---|---|
| 1 | `python -m pytest -q -rfE -p no:cacheprovider` | 1204 passed, 14 failed = `known_failures.txt` exactly; no collection errors, no network blocks (21 min 47 s) |
| 2a | `python -m pytest tests/evals/test_e2e_mocked.py -q` (6 ladder configs, OR-only chunk, overlap rerank, 3 fallbacks, breaker, calibrate_floor feed) | 15 passed |
| 2b | CLI SMOKE matrix (below) | every run exit 0, `offline = true`; `check_results --retrieval-only --smoke` prints only the offline rejection |
| 3 | forced-timeout e2e case (`test_rerank_failure_falls_back_to_the_fused_order[timeout]`) | passed (with the http_503, http_401 and invalid fallbacks: 4 passed) |

`known_failures.txt` has 14 entries (none of the 12 S0 entries); gate 1 fails exactly those.

**CLI SMOKE matrix** (`python -m evals.run_retrieval --smoke --offline --no-trace`, then
`python -m evals.check_results --retrieval-only --smoke --retrieval <file>`):

| FUSION | FTS_MODE | RERANK_PROVIDER / MODEL | run exit | check exit | result file |
|---|---|---|---|---|---|
| linear | and | passthrough | 0 | 1 (offline only) | `retrieval-smoke-20261214T161915Z-4e6b769.json` |
| linear | or | passthrough | 0 | 1 (offline only) | `retrieval-smoke-20261214T161933Z-4e6b769.json` |
| rrf | and | passthrough | 0 | 1 (offline only) | `retrieval-smoke-20261214T161950Z-4e6b769.json` |
| rrf | or | passthrough | 0 | 1 (offline only) | `retrieval-smoke-20261214T162009Z-4e6b769.json` |
| rrf | or | voyage / `rerank-3` | 0 | 1 (offline only) | `retrieval-smoke-20261214T162028Z-4e6b769.json` |
| rrf | or | cohere / `rerank-v5.0-fast` | 0 | 1 (offline only) | `retrieval-smoke-20261214T162047Z-4e6b769.json` |

**Scope checks** against `$BASE = git merge-base HEAD origin/main` = `01ad1f7`:
`git diff $BASE -- backend/app/agent frontend` and `git diff $BASE -- backend/Dockerfile Dockerfile`
are empty, and `git log --oneline $BASE..HEAD` on the same paths lists no commit.
`backend/pyproject.toml` drops `sentence-transformers` from the runtime dependencies and adds the
optional extra `rerank-local`.

## Changes to the measurement plan

- **Answers baseline (A30.3).** Phase 0's answers baseline (`answers-20261209T194854Z-409b11b.json`,
  chat models `gpt-4o` / `gpt-4o-mini`) cannot be re-run once those models shut down on
  2027-01-14. The final session's `run_answers --judge external` with `gpt-6-luna` becomes the
  new answers baseline. The Phase 0 answer numbers are kept for reference only and are not
  compared as a gate. The judge itself is checked by re-judging the Phase 0 file through step J
  ("Judge parity" below).
- **M4 narrowed (A12).** The bake-off measures Voyage `rerank-3` and `rerank-3-lite` (both
  confirmed in S5-0) plus the local cross-encoder. Cohere and `rerank-2.5-lite`, listed in spec
  R7 and M4, are dropped from M4; Cohere's provider stays and passed its offline smoke above.
- **External judge (J-1, J-2, A37).** Judging runs outside the harness: `judge_external export`,
  the external judge with `rubrics/v1.json` (`rag-judge-v1`), then `judge_external ingest
  --label <label>`. Faithfulness is a number where the rubric applies (null only with
  `no_factual_claims: true`) and null elsewhere. Re-judging the Phase 0 file with its recorded
  scores reproduces its summary exactly (faithfulness_mean 0.88197).

## Deferred measurements (final measurement session; none run in Phase 1)

Session rules, cost model and budget gate: plan "Deferred measurements checklist". No live call
happens before Arnav approves the written budget, and each rung needs its own "go".

- [ ] **B** budget gate: free tiers read, written total approved
- [ ] **PRE** full suite and offline gates on the final SHA
- [ ] **EMB-1** embedding parity (`evals.embed_parity --n 5`, all cosines ≥ 0.999)
- [ ] **EMB-2** corpus re-embed (`seed_corpus seed --reset`, `EMBEDDING_BATCH_SIZE=80`) and `golden.validate`
- [ ] **EMB-3** query cache fill (`--embed-cache`)
- [ ] **M1** baseline rung `linear`/`and`/`passthrough` ×3, compared with the Phase 0 cross-check values
- [ ] **M2** RRF rung `rrf`/`and`/`passthrough` ×3
- [ ] **M3** FTS OR keep/revert `rrf`/`or`/`passthrough` ×3
- [ ] **M4** reranker bake-off: Voyage `rerank-3`, `rerank-3-lite`, local ×3 each. Watch q001 (below).
- [ ] **M5** floor calibration: `--include-unanswerable`, then `evals.calibrate_floor`
- [ ] **M6** quality gate: min of 3 `ndcg@10` > max of M1's
- [ ] **M7** latency gates from M1, M3, M6 `k10.timings_ms`
- [ ] **M8** live forced timeout (`RERANK_TIMEOUT_S=0.001`, `--smoke`); from the 6th call traces read `circuit_open` (A36.2)
- [ ] **M9** EXPLAIN and `ann_truncated_count` from M1 and M6
- [ ] **M10** one UI chat: badge in the cosine range, spans carry no text
- [ ] **M11** choose production flags
- [ ] **ANS-1** `run_answers --judge external` on `gpt-6-luna` with the M1 retrieval config (`linear`/`and`/`passthrough`): the new answers baseline (A30.3)
- [ ] **ANS-2** the same run on `gpt-6-luna` with the final M6 config. The model is fixed across ANS-1 and ANS-2, so the difference is the answer-level gain from retrieval alone. Each run goes through `judge_external export`, the external judge and `ingest`.
- [ ] Phase 0 items: judging (step J), judge parity, replay, nDCG@10 from M1, A25 re-score if deferred

**Cost of ANS-1 and ANS-2:** about $0.30–0.60 in total for the two runs (`gpt-6-luna` at $0.10 / $0.50 per 1M input / output tokens, plus the external judge). This is an estimate. It goes into the written budget at gate B and is not approved until Arnav approves that budget.

**Known case to watch in M4: q001** ("How many full-time equivalent employees did Apple have at the end of fiscal 2026?").
`docs/evals/model-migration-smoke.md` shows the agent missing q001's gold chunk in the top 5 on
`gpt-6-luna`, with the tool selector sending the raw question as the query. `docs/evals/baseline.md`
puts the first gold rank for the raw question at 38 of 50 (full corpus, Phase 0). The expected
rank of 22 of 50 is in neither file; confirm it from the M1 result and record it here. In M4,
record q001's rank for each candidate and whether the winner lifts it into the top 5 (Hit@5 = 1).

## Switch-over runbook (reqs 115–117; written only, run after the final session)

1. **pgvector on the production host (TBD; req 115).** The Railway trial has expired, so the host is not chosen yet. This step does not depend on the host: run `SELECT extversion FROM pg_extension WHERE extname='vector'`
   and record it here. Below 0.8.0 there is no `hnsw.iterative_scan`, so filtered dense legs may
   return fewer than 100 rows.
2. **Switch (req 116).** Set the M11 choices on the production host: `FUSION`, `FTS_MODE`,
   `RERANK_PROVIDER`, `RERANK_MODEL`, the vendor key and `RERANK_FLOOR` (from M5). Turn on the
   vendor's training opt-out first (`docs/privacy/data-processors.md`).
3. **One-day canary.** Watch the LangSmith `retrieval.rerank` spans. Pass: `rerank_mode="applied"`
   on more than 99% of calls (`fallback` plus `circuit_open` under 1%), and the `retrieval` span
   p95 minus `retrieval.embed` under 600 ms.
4. **Rollback (req 117).** Set `RERANK_PROVIDER=passthrough` and redeploy. If fusion or FTS is
   suspected, also set `FUSION=linear` and `FTS_MODE=and`. No code or schema change is needed.
5. Record the canary result, or the rollback and its reason, here.

## Input to Phase 2

- Every phase's change must stay switchable (a setting whose default is the previous behaviour),
  so the end-of-project measurement can turn each one on and off against the same corpus.
- Phase 2's chunker therefore needs a version setting (for example `CHUNKER_VERSION`) and a
  per-chunk `chunker_version` column, so chunks from different chunker versions can be told apart
  and compared or re-ingested selectively.
