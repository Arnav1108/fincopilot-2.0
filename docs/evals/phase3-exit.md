# Phase 3 exit: agent v2 code gate and deferred measurements

Phase 3 (`docs/specs/agent-v2.md`, plan `docs/specs/agent-v2-plan.md`) ships agent v2 behind
flags: the rewriter step (`QUERY_REWRITE`), per-company retrieval (`QUERY_ENTITY_SPLIT`,
`RETRIEVAL_MERGE`), the v2 planner, selector and synthesizer prompts, the synthesizer context
settings, and grounding checks (`GROUNDING_CHECKS` `off`/`observe`/`enforce`). Every default
reproduces the v1 agent, which the P3-0 parity fixture pins. The router keyword override now
matches whole words (Q6, unflagged). Under D12, Phase 3 made no live OpenAI, EDGAR, Voyage or
GitHub Models call and seeded nothing. Every quality, cost and latency number is a deferred
measurement (below). Phase 2's exit record is `docs/evals/phase2-exit.md`; its final session
runs first.

## Code exit gate (G-END)

Gate 1 ran on `576253c` (branch `rag/p3-query`, clean tree), 2026-12-24, from `backend/`, with
dummy keys, `TEST_DATABASE_NAME=fincopilot_test_p2` and
`TIKTOKEN_CACHE_DIR=C:\Users\KIIT0001\.cache\tiktoken` (deviation 11). The only commit after it,
`dca4f20`, changes `README.md` and `docs/ARCHITECTURE.md` only. The suite's conftest blocks
every non-loopback connection.

Each part is `python -m pytest -q -rfE -p no:cacheprovider` over one set of tests, run as
consecutive foreground processes (never in parallel). Part c runs as two calls, c1 then c2
(deviation 12): c1 is the first 17 top-level `tests/test_*.py` files by name, and c2 is part c
with those 17 ignored. The combined log is compared case-sensitively with `known_failures.txt`.

| Gate | Command | Result |
|---|---|---|
| 1a | `… tests/evals` | 716 passed (3 min 30 s) |
| 1b | `… tests/agent tests/tools` | 468 passed, 7 failed (2 min 8 s) |
| 1c1 | `… tests/test_agent_stream.py … tests/test_llm_params.py` (17 files) | 501 passed, 5 failed (36 s) |
| 1c2 | `… tests --ignore=tests/evals --ignore=tests/agent --ignore=tests/tools --ignore=<the 17>` | 280 passed, 2 failed (2 min 38 s) |
| 1 | the four combined | 1965 passed, 14 failed = `known_failures.txt` exactly; no collection errors, no network blocks |
| 2 | `tests/agent/test_agent_v2_graph.py` (T28), `tests/agent/test_agent_v1_parity.py` (R1), `tests/evals/test_e2e_mocked.py`, with `tests/test_no_legacy_models.py` | 37 passed |
| 3 | `python -c "import app.agent.query_understanding, app.agent.retrieval_plan, app.agent.grounding, app.services.figures, evals.compare_answers"` in a fresh interpreter | exit 0 |
| Migrations | no new file under `backend/alembic/versions` | none; no migration |

**Gates during the phase** (each: 14 failed = `known_failures.txt` exactly, nothing new, no known
failure passing, no collection error, no network block):

| Gate | After | Passed | Parts |
|---|---|---|---|
| PRE-0 | Setup | 1492 | a 672, b 179, c 641; one tool call that went to the background after a and b (deviation 2) |
| P6 | P3-6b | 1791 | a 672, b 338, c 781 (c took 548 s) |
| P12 | P3-12b | 1922 | a 676, b 465, c1 501, c2 280 |
| P14 | P3-15 | 1962 | a 716, b 465, c1 501, c2 280 |
| END | P3-16b | 1965 | a 716, b 468, c1 501, c2 280 |

`known_failures.txt` has 14 entries, unchanged in Phase 3: 5 in `test_agent_stream.py`, 2 in
`test_memories_api.py`, 4 in `tests/tools/test_document_finder.py`, 3 in
`tests/tools/test_sec_filing.py`. Every P3 commit has at most 295 changed lines (34 commits,
limit 300).

**Scope checks** against `$BASE = 41d4331` (`git merge-base HEAD origin/main` from the local
ref; `git fetch` was skipped because it contacts GitHub):
- `git diff $BASE -- backend/app/services/retrieval.py backend/app/services/rerankers
  backend/app/ingestion backend/app/tasks backend/app/maintenance backend/app/api backend/alembic
  backend/evals/golden backend/evals/rubrics`: empty; `git log --oneline $BASE..HEAD` over the
  same paths: no commit.
- `git diff $BASE --name-only -- backend/app backend/evals`: 16 files, each in a plan step's Files
  line: `app/agent/` `executor.py` (P3-3b, P3-6), `grounding.py` (P3-10), `planner.py` and
  `tool_selector.py` (P3-7), `query_understanding.py` (P3-4), `retrieval_plan.py` (P3-5),
  `router.py` (P3-8), `state.py` (P3-6a), `synthesizer.py` (P3-3, P3-9, P3-11, P3-12);
  `app/config.py` (P3-1); `app/services/figures.py` (P3-2); `evals/` `check_results.py` (P3-13a),
  `common.py` (P3-1, P3-13a), `compare_answers.py` (P3-14), `evaluators.py` (P3-2, P3-3a, P3-8),
  `run_answers.py` (P3-3a, P3-8, P3-13).
- `git diff $BASE -- backend/app/tools`: empty.
- `git diff $BASE --name-only -- frontend`: exactly `frontend/lib/api.ts`,
  `frontend/hooks/useStream.ts` and `frontend/app/(shell)/chat/[id]/page.tsx`.
- `git grep -n "OpenAI(\|requests\.\|httpx\." -- backend/app/agent`: no match; the agent calls
  OpenAI only through `app/services/openai_client.py`. Control: the same pattern over
  `backend/app/services` matches `openai_client.py:10`, so the empty result is real.
- `git diff 8a3efb3 -- backend/tests/agent/fixtures/`: empty (the parity fixture was never
  re-recorded).

**Frontend (Q7).** `DEFAULT_MODEL` is gone (`git grep` finds nothing) and `API_BASE` is still used
in both importing files. The backend reads `model` as `Form(None)`, so dropping the field changes
nothing server-side. `npx tsc --noEmit`, `npm run lint` and `npm run build` are **deferred**:
there is no `node_modules`, and nothing was installed. Run them before the frontend change ships.

## Commits

- **Setup (before the run):** `94a098d`, `6f9ed64`, `2455509`, `002255b`, `936a127`, `c2dafd3`
- **P3-0 to P3-6:** `8a3efb3` P3-0; `5b72d35` P3-1; `d52c756`, `51a685e`, `6bf4e4d` P3-2;
  `66c7958`, `0500dbb` P3-3; `34e2e94`, `1f9bf45`, `259ef36` P3-4; `6469004` P3-5a; `f6d6c35`
  P3-5b; `b31bb95` P3-6a1; `15a5282` P3-6a2; `b1b9911` P3-6b (+ GATE P6)
- **P3-7 to P3-12:** `81feb17` P3-7; `75df7a3` plan convention (`TIKTOKEN_CACHE_DIR`); `cff490d`
  P3-8; `d00d5df` P3-9; `baa321c` P3-10a; `3248ea3` P3-10b1; `8ee6c28` P3-10b2; `0a48c36`
  P3-11; `2f033a4` P3-12a; `9661ade` P3-12b (+ GATE P12)
- **P3-13 to P3-16:** `41886d0` P3-13a; `394a752` P3-13b; `5e7737a` P3-13c; `a0b2049` P3-14a;
  `506d844` P3-14b; `211990a` P3-15 (+ GATE P14); `c01a0f2` P3-16a; `576253c` P3-16b (GATE END
  ran here); `dca4f20` docs correction after review
- **P3-17:** this record, then the spec amendments below.

## Deviations from the plan

Copied verbatim from the G-END report (2026-12-24); "I" is the implementing session and "you"
is Arnav.

1. I recreated the network block in my scratchpad (it was missing). Its self-check blocked 3 non-loopback connections and allowed 2 loopback ones.
2. The PRE-0 gate ran as one tool call. The 600 s tool limit pushed it into the background after parts a and b. Nothing else ran alongside it, and every later gate part ran as its own foreground call.
3. I split P3-4a in two to stay within 300 lines. The T10 prompt tests went with the T8 table into the second commit.
4. T8 says "annual" is rejected, but R9.3 maps it to 10-K. I followed the plan: "annual" becomes 10-K, while "annual report" and "transcript" become null. A test pins both.
5. I split P3-6a into a1 (the executor core and T14 a, b, c, e, g) and a2 (five more executor tests, the trace and the events).
6. `test_run_answers` now excludes the two new optional state keys from its initial-state test. That test file wasn't in P3-6a's file list.
7. **AGENT_TOP_K:** the tool selector always stores `top_k=5`, so `AGENT_TOP_K` only reaches planner steps. I built it per the plan text and pinned it with a test. This is a candidate amendment; options are below.
8. The R22 finder follow-up retrieves with the user's question and no entity filters. A failed follow-up records no envelope and logs `executor_finder_retrieval_failed`.
9. R15 relaxation only applies to a target that carries derived filters, had a call succeed, and fused to nothing. It retries once, inside the call budget, with only the first variant.
10. The selector v2 comparison rule sits in the rules list, after the "prefer document_retrieval" rule. Its examples use the v1 escaping. The planner v2 prompt matches the spec plus Appendix C byte for byte.
11. The tiktoken cache disappeared from Temp. You restored it, and all my scripts now set `TIKTOKEN_CACHE_DIR`. The plan's Conventions record it.
12. Approved: gate part c may run as two foreground calls, c1 then c2.
13. Grounding citations: a marker anywhere on the line counts only for bullets and table rows; paragraphs are checked sentence by sentence. Sentence splitting uses only the spec's list of protected tokens, so "Jan." ends a sentence. Year exclusion reuses `figures._is_year_like`. A number from the question is excluded when the base and the % flag match.
14. Repair problem lines write `[none]` when no marker is present, and the sentence start is cut at 160 characters. `annotate_inline` finds figures with the figures tokenizer on a masked copy of the answer, so markdown and positions are preserved.
15. If the checker raises under observe, the record is `{"mode": "observe", "check_error": <type>}` plus a warning. The record uses Q3's field names (`draft_ok`, `repaired`, `annotated`, `repair_error`).
16. **R48 formulas:** the spec names the fields but not their formulas. All rates are over answerable, non-errored examples and read only full grounding reports; under enforce they count the draft.
    - `uncited_claim_rate` is uncited claims over claim sentences.
    - `ungrounded_figure_rate` is ungrounded figures over checked figures.
    - `out_of_range_rate` and `abstained_heuristic_rate` are per example.
    - `repair_rate` is the share of enforce examples whose draft failed.
    - The p50 and p95 latencies use nearest rank.
    - Two extra per-example keys carry counts: `filters_relaxed_calls`, and `understanding_failed`. The second is counted by `watch_understanding`, a wrapper around the rewriter call, because the trace can't tell a failure from a reply without keyword queries.
17. `config.rewrite_cache` records path, the SHA when loaded, entries loaded, the SHA as written, and entries; R49 asks only for the file's SHA. The file is written atomically with sorted keys, even when the run raises.
18. `compare_answers` compares the clauses at 4 decimals and rounds the noise term before taking the max with 0.03, as `compare_chunkers` does. It prints a win/loss table for each of the four OFF×ON pairs.
19. The keys that must match across all four files go beyond the plan's list. "A different SHA" covers git, golden, manifest and corpus. The judge fields, model, embedding model and batch size, rerank model, smoke, offline and the tool stub settings must also match.
20. In `api.ts` I deleted lines 6 to 8 (the doc comment, the constant and the blank line), not only line 7.
21. T28(a): the fixture records nodes, not a graph run. Through `compiled_graph` I compare the router, selector and executor updates and the router and selector call arguments. The synthesizer is compared only on `final_output`, which matches by construction because the tokens are mocked. Synthesizer parity still rests on parity test T4.
22. The c1/c2 split ran at P12, P14 and END. c1 is the first 17 top-level test files by name and c2 is the rest: the same 788 tests as part c.
23. A review before G-END found three wrong doc claims, fixed in dca4f20:
    - Only the planner v2 prompt has the fiscal-year rule.
    - The rewriter range-checks the fiscal year.
    - Enforce makes a repair call only when the check fails.

## Candidate amendments and their resolution

As listed in the G-END report:

- **AGENT_TOP_K (deviation 7).** The options:
  - (a) Treat `top_k=5` as unset whenever `AGENT_TOP_K` isn't 5. This would also override a step that chose 5 on purpose.
  - (b) Have the selector leave `top_k` out unless the model set it, but only when the flag differs from its default.
  - (c) Keep the current behaviour.

  Under (c), the optional P3-F arm ("AGENT_TOP_K 5 and 8") can only measure planner steps; simple-path steps stay at 5. My recommendation is (c) now with no code change. If you pick P3-F at the budget gate, I'd first build (b) as a small amendment with a test (about 20 lines).
- **T8 "annual" vs R9.3 (deviation 4):** the spec text should say "annual" maps to 10-K.
- **R48 formulas (deviation 16):** the spec should state the formulas I chose.

**Resolved at G-END approval (2026-12-24):**
- **AGENT_TOP_K:** option (c) now, no code change. Build (b) (about 20 lines plus a test) only if
  the optional P3-F arm is chosen at the budget gate, and before that arm runs.
- **T8 "annual":** `docs/specs/agent-v2.md` T8 now says "annual" maps to 10-K and "annual report"
  and "transcript" become null, as R9.3 and the code already do.
- **R48 formulas:** `docs/specs/agent-v2.md` R48 now states the formulas as implemented.

## Known limits (accepted, not fixed)

- **"Jan." ends a sentence in grounding.** Sentence splitting protects only the spec's token
  list (R35), so an abbreviated month splits a sentence, and a citation can be misjudged around
  an abbreviated date (a marker counted for the wrong half). The impact is observe-only: it
  skews the recorded `uncited_claim_rate` and never changes an answer under `observe`. Under
  `enforce` (an optional arm, never a default) the same miscount could trigger an unneeded
  repair call.
- **The UI ignores the enforce-mode `status` event** (see Backlog).

## Final measurement session — Phase 3 items

These run after `phase2-exit.md`'s combined items 1–14 (including CH-9, item 13a, now
required), under that file's session rules.

- **When:** after Phase 2's combined items 1–14, including the now-required CH-9.
- **Required runs:** OFF ×2 at Phase 3 defaults and ON ×2. ON is `multi`, entity split on, `quota`, v2 prompts, `SYNTH_RETRIEVAL_JSON=omit`, `SOURCES_MATCH_SYNTH=true` and `GROUNDING_CHECKS=observe`. Each ON run gets its own `--rewrite-cache` file, and they run back to back.
- **Settings for every arm:** `--judge external` with `gpt-6-luna`, the M6 retrieval config, the adopted corpus, the label CH-9 adopts, and one embedding host. Then the external judge export, the judging itself, and `ingest --label`.
- **New constraints from deviation 19:** all four files need the same judge label and git SHA. OFF1 can only be ANS-2 if it matches on both.
- **Verdict:** `compare_answers --off OFF1 OFF2 --on ON1 ON2`. Exit 0 adopts ON; exit 1 keeps every flag at its default; exit 3 means quality passed but added p95 latency is over 1.5 s, so adoption needs your decision; exit 2 means the inputs were refused.
- **Also:** q001 is recorded from replay.
- **Cost:** about $0.65–1.25 for the four runs.
- **Optional arms**, chosen at the budget gate: P3-A, B, C, E, F, G, H and ENF (enforce, with latency reported separately), at about $0.15–0.33 per run.

**P3-F and AGENT_TOP_K.** If P3-F is chosen at the budget gate, AGENT_TOP_K option (b) is built
and tested first (see "Candidate amendments"); otherwise P3-F measures `AGENT_TOP_K` on planner
steps only.

### Adoption rule (Q4 + Q14)

`evals/compare_answers.py --off OFF1 OFF2 --on ON1 ON2` uses the mean of the two runs per arm
over answerable questions. All three quality clauses must hold:
- figure_match(ON) − figure_match(OFF) > max(2 × |OFF1 − OFF2|, 0.03);
- faithfulness_mean(OFF) − faithfulness_mean(ON) ≤ 0.02;
- false_abstention_rate(ON) ≤ false_abstention_rate(OFF).

Latency is not a veto (Q14). Exit codes:
- **0:** every quality clause passes and the added p95 latency is ≤ 1.5 s: adopt ON.
- **1:** a quality clause fails: every Phase 3 flag stays at its default.
- **3:** the quality clauses pass but the added p95 is > 1.5 s: adoption needs Arnav's explicit
  decision.
- **2:** refused input: wrong kind, schema below 3, errors, partial or incomplete files,
  different question sets, Phase 3 flags that differ within an arm, or any shared setting that
  differs across the four files (deviation 19).

The per-question win/loss table for each of the four OFF×ON pairs, per-category results,
correct_abstention, the R48 grounding fields and retrieval_calls are printed, not gated. The
`enforce` arm (ENF), if run, is reported separately.

### q001 facts (verified 2026-12-20 from the result files)

- **B0** (`answers-smoke-20261209T153213Z-409b11b.json`; planner and selector `gpt-4o-mini`):
  router `complex`, planner query "full-time equivalent employees", retrieval hit, correct
  answer (figure_match 1).
- **`gpt-6-luna` smoke** (`answers-smoke-20261212T184703Z-0f13299.json`): router `simple`; the
  tool selector (not the planner, as `model-migration-smoke.md:59` says) passed the question
  verbatim; retrieval miss, faithful decline (figure_match 0).
- **Unverified:** both runs are smoke scope (1 document, 103 chunks). The full-corpus rank of
  q001's gold chunk for the raw question, the selector's query and each rewrite is recorded from
  replay in the final session.

## Backlog

- **Enforce-mode status in the UI.** `frontend/components/chat/AgentStatus.tsx` and
  `frontend/hooks/useStream.ts` ignore the enforce-mode `status` event (`checking_sources`), so
  the UI shows nothing while the answer is checked. Showing it is a later frontend change.
