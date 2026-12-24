# FinCopilot — Agent & RAG Architecture

This document describes the runtime behaviour of the backend agent pipeline as it
is actually implemented in `backend/app/`. It traces a single chat request from
the HTTP boundary through the LangGraph agent, the RAG retrieval stack, and back
out over Server-Sent Events (SSE), and explains how an uploaded document becomes
queryable.

It is derived directly from the source. Key files referenced throughout:

| Concern | File |
| --- | --- |
| SSE endpoint + orchestration | `app/api/v1/chat.py` |
| Agent state contract | `app/agent/state.py` |
| Graph topology | `app/agent/graph.py` |
| Nodes | `app/agent/router.py`, `planner.py`, `tool_selector.py`, `executor.py`, `synthesizer.py` |
| SSE event bus | `app/agent/stream_context.py` |
| RAG retrieval | `app/services/retrieval.py` |
| Tools | `app/tools/*.py` |
| Document ingestion | `app/tasks/ingestion.py`; v2 parsing and chunking in `app/ingestion/v2/` |
| Re-ingestion (operator CLI) | `app/maintenance/reingest.py` |

> **Model configuration** (`app/config.py`, `app/services/llm_params.py`): each
> chat step (router, planner, tool selector, synthesizer + chart extraction,
> summary, memory extraction, title, eval judge) has `<STEP>_MODEL` (default
> `gpt-6-luna`), `<STEP>_REASONING_EFFORT` (default `none`; judge `low`) and
> `<STEP>_TEMPERATURE` (default unset = not sent), all settable by env var. Steps
> with an output cap under 256 tokens (router, title) must use effort `none` or
> startup fails. The server chooses the synthesizer model; a client `model` form
> field is ignored (`docs/specs/model-migration.md`).
> Embeddings use `text-embedding-3-small` (1536-dim). Retrieval v2 settings:
> `FUSION` (`linear` default, `rrf`), `FTS_MODE` (`and` default, `or`),
> `HYBRID_SEARCH_ALPHA = 0.7` (linear only) and `RERANK_PROVIDER` (`passthrough`
> default; `voyage`, `cohere`; `local` is test-only). See §4.

---

## 1. End-to-end request sequence (message → SSE close)

The endpoint is `POST /api/v1/chat/{conversation_id}/stream` (multipart form:
`message`, optional `model`, optional `files[]`). The handler does synchronous
validation/persistence first, then returns a `StreamingResponse` whose generator
(`_stream_events`) drives the agent and emits SSE frames.

The agent nodes never touch the HTTP layer directly. They push events into an
`asyncio.Queue` stored in a `ContextVar` (`stream_context.emit_event`); the
streaming generator drains that queue and serialises each event as an SSE frame.

```mermaid
sequenceDiagram
    autonumber
    actor U as Browser
    participant EP as stream_chat (chat.py)
    participant DB as Postgres
    participant Q as Celery (ingestion)
    participant GEN as _stream_events generator
    participant GR as compiled_graph (LangGraph)
    participant RT as router_node
    participant PL as planner_node
    participant TS as tool_selector_node
    participant EX as executor_node
    participant RS as RetrievalService
    participant TOOL as Tool(s)
    participant OAI as OpenAI
    participant SY as synthesizer_node

    U->>EP: POST /{conv}/stream (message, model, files?)
    EP->>EP: validate message not blank
    EP->>EP: regex-test CONFIRM:yes|no:<uuid> (HIL reply?)

    alt message is a CONFIRM reply
        EP->>DB: redis EXISTS confirm:<token>:pending
        EP-->>U: SSE confirmed → done  (no agent run)
    else normal message
        EP->>DB: SELECT conversation (owner + not deleted)
        EP->>DB: INSERT user Message; UPDATE conversation.updated_at
        EP->>DB: COUNT user messages (is_first?)
        EP->>DB: MemoryManager.load_memory (rolling_summary + last 3 msgs)
        EP->>DB: load_user_memories (UserMemory rows → analyst_profile)
        EP->>DB: SELECT ready Documents for conversation (limit 20)
        opt first user message
            EP->>OAI: generate_title (background task)
        end
        opt files attached
            loop each file
                EP->>EP: validate ext + size (≤100MB)
                EP->>DB: INSERT Document(status=pending)
                EP->>EP: write /app/uploads/<id>.<ext>
                EP->>Q: ingest_document.delay(...)
            end
        end
        EP-->>U: 200 StreamingResponse (text/event-stream)

        Note over GEN: Phase 1 — wait for ingestion (only if files)
        loop until all docs ready/failed or 300s timeout
            GEN-->>U: SSE ingest_progress {total,pending,ready,failed}
            GEN->>DB: SELECT Document status for pending ids
        end
        GEN-->>U: SSE ingest_complete (or error + return)

        Note over GEN: Phase 2 — run the agent graph
        GEN->>GEN: set_stream_queue(Queue) in ContextVar
        GEN->>GR: ainvoke(initial_state) as background task
        GR->>RT: router_node(state)
        RT-->>GEN: emit node_update(router_node, running)
        RT->>OAI: chat.completions (ROUTER_MODEL, max_tokens=10)
        OAI-->>RT: "simple" | "complex" | "ingest"

        alt classification == ingest
            GR-->>GR: route_after_router → END
        else classification == complex
            GR->>PL: planner_node(state)
            PL-->>GEN: emit node_update(planner_node, running)
            PL->>OAI: chat.completions (PLANNER_MODEL, json_object) → steps[]
            GR->>EX: executor_node(state)
        else classification == simple
            GR->>TS: tool_selector_node(state)
            TS-->>GEN: emit node_update(tool_selector_node, running)
            TS->>OAI: chat.completions (TOOL_SELECTOR_MODEL, json_object) → one tool or null
            GR->>EX: executor_node(state)
        end

        EX-->>GEN: emit node_update(executor_node, running)
        Note over EX: document_retrieval steps run first (sequential),<br/>other steps concurrently (Semaphore≤4)
        loop each plan step
            EX-->>GEN: emit tool_call(tool, step_id, running)
            EX->>TOOL: TOOL_REGISTRY[tool](validated_input)
            alt tool == document_retrieval
                TOOL->>RS: retrieve(query, top_k, doc_ids)
                RS->>OAI: embeddings.create (query vector)
                RS->>DB: one statement: dense leg + FTS leg, fused (FUSION)
                RS->>RS: rerank (RERANK_PROVIDER; fused order on failure) → ≤ RERANK_MAX
                RS-->>TOOL: list[ChunkResult]
            else external tool
                TOOL->>OAI: (none) — yfinance / Serper / SEC / Tavily / DB
            end
            EX-->>GEN: emit tool_call(tool, step_id, complete|error)
        end
        opt document_finder returned ready/duplicate
            EX->>TOOL: follow-up document_retrieval (so new doc is queryable)
        end
        opt any chunks collected
            EX-->>GEN: emit sources {chunks}
        end

        GR->>SY: synthesizer_node(state)
        SY-->>GEN: emit node_update(synthesizer_node, running)
        alt no chunks + no tool data + document-specific query
            SY-->>GEN: emit token ("No documents uploaded yet…")
        else
            SY->>OAI: chat.completions (SYNTHESIZER_MODEL, stream=True)
            loop each delta
                SY-->>GEN: emit token {token}
            end
            opt tool-result path (not RAG, not LLM-only)
                SY->>OAI: chart extraction (json_object) → chart_data|null
            end
        end
        GR-->>GEN: graph done → queue.put(None) sentinel

        Note over GEN: Phase 3-6 — finalize
        GEN->>GEN: drain queue until None, yield each as SSE
        alt fatal error & no output
            GEN-->>U: SSE error; return
        else ingest classification
            GEN-->>U: SSE done (message_id=null); return
        else normal
            GEN->>GEN: relevance_score = mean(chunk scores) if rag_used
            GEN->>DB: INSERT assistant Message (rag_used, relevance, chunk_ids, chart_data)
            GEN->>Q: extract_memories.delay(user, conv)
            GEN->>OAI: (after 1s) LangSmith read_run → trace url
            GEN->>DB: UPDATE Message.agent_trace
            GEN->>DB: COUNT messages; if ≡0 mod 6 → regenerate rolling_summary
            opt chart_data present
                GEN-->>U: SSE chart_data {...}
            end
            GEN-->>U: SSE done {message_id, conversation_id}
        end
        GEN->>GEN: reset_stream_queue(token); cancel task if running
    end
```

### SSE event vocabulary

| Event | Emitted by | Payload |
| --- | --- | --- |
| `ingest_progress` | `_stream_events` Phase 1 | `{total, pending, ready, failed}` |
| `ingest_complete` | `_stream_events` Phase 1 | `{document_count}` |
| `node_update` | every node (first line) | `{node, status:"running"}` |
| `tool_call` | executor per step | `{tool_name, step_id, status:"running"\|"complete"\|"error"}` |
| `sources` | executor (if chunks) | `{chunks:[ChunkDict]}` |
| `confirmation_required` | `document_finder` (HIL) | `{token, ticker, filing_type, period, description}` |
| `confirmed` | `_handle_confirmation` | `{token, answer}` |
| `token` | synthesizer (streamed) | `{token}` |
| `status` | synthesizer, `GROUNDING_CHECKS=enforce` only | `{stage:"checking_sources", message:"Checking sources"}`, once, when buffering starts |
| `chart_data` | `_stream_events` Phase 6 | the chart payload |
| `error` | various | `{message}` / `{code, message, ...}` |
| `done` | `_stream_events` | `{message_id, conversation_id}` |

---

## 2. LangGraph node topology

The graph is built in `app/agent/graph.py` and compiled once at import time
(`compiled_graph`). Entry point is `router_node`. Every conditional edge first
checks `state["error"]` — any node that writes `error` short-circuits to `END`,
where `chat.py` decides whether to surface it.

```mermaid
flowchart TD
    START([entry]) --> R[router_node]

    R -->|error| E1([END])
    R -->|classification == ingest| E2([END])
    R -->|classification == complex| P[planner_node]
    R -->|classification == simple| T[tool_selector_node]

    P -->|error| E3([END])
    P -->|ok| X[executor_node]

    T -->|error| E4([END])
    T -->|ok| X

    X -->|error| E5([END])
    X -->|ok| S[synthesizer_node]

    S --> E6([END])

    classDef node fill:#1f2937,stroke:#60a5fa,color:#e5e7eb;
    classDef terminal fill:#374151,stroke:#9ca3af,color:#e5e7eb;
    class R,P,T,X,S node;
    class START,E1,E2,E3,E4,E5,E6 terminal;
```

Routing functions (all in `graph.py`):

- `route_after_router` → `END` (error or `ingest`), `planner_node` (complex),
  else `tool_selector_node` (simple — the default fallback).
- `route_after_planner` / `route_after_tool_selector` → `executor_node` (or `END` on error).
- `route_after_executor` → `synthesizer_node` (or `END` on error).
- `synthesizer_node` → unconditional `END`.

Note the **two mutually exclusive plan-producers**: `planner_node` (multi-step,
complex) and `tool_selector_node` (single tool or none, simple). Both write the
same `state["plan"]` shape consumed by `executor_node`.

---

## 3. Agent nodes — reads, writes, decisions

All node functions are `async def node(state: AgentState) -> dict` and return a
**partial** state update that LangGraph merges. Every node calls
`emit_event({"type":"node_update", ...})` as its first action. State is strictly
JSON-serializable (see the serialization contract at the top of `state.py` —
UUIDs are stringified, datetimes ISO-formatted before entering state).

### `router_node` (`router.py`)
- **Reads:** `query`, `has_uploaded_documents`, `conversation_summary`,
  `recent_messages`.
- **Builds context:** prefixes `[has_documents: true]`, the rolling summary, and
  the last few messages onto the query before classifying.
- **Calls:** OpenAI `ROUTER_MODEL`, `max_tokens=10`, `temperature=0`.
- **Decision:** classifies into `simple` / `complex` / `ingest`. Unknown output
  falls back to `complex`. Documents already ingested are never `ingest`.
- **Writes:** `classification` (or `error`).

### `planner_node` (`planner.py`) — complex path
- **Reads:** `classification`, `query`, `has_uploaded_documents`,
  `available_documents`.
- **Guard:** returns `{"plan": []}` immediately if classification isn't `complex`.
- **Builds context:** injects `[has_documents: true]` and a compact JSON
  `[available_documents: ...]` block so the model can target specific doc UUIDs.
- **Calls:** OpenAI `PLANNER_MODEL`, `response_format=json_object`, `temperature=0`.
- **Decision:** decomposes the query into an ordered list of up to 6 independent
  tool calls. `_extract_raw_steps` tolerates several JSON shapes (`{"steps":[...]}`,
  a bare list, a single step dict, or any other wrapped list). Steps whose
  `tool_name` is not in `TOOL_REGISTRY` are dropped; the list is truncated to 6.
- **Writes:** `plan` (list of `{tool_name, input}`) — or `error`.

### `tool_selector_node` (`tool_selector.py`) — simple path
- **Reads:** `classification`, `query`, `has_uploaded_documents`,
  `available_documents`, `user_id`, `conversation_id`.
- **Guard:** returns `{"plan": []}` if classification isn't `simple`.
- **Calls:** OpenAI `TOOL_SELECTOR_MODEL`, `response_format=json_object`,
  `temperature=0`, `max_tokens=300`.
- **Decision:** picks exactly one tool or `null` (null → empty plan → synthesizer
  answers from LLM knowledge). Injects `user_id` / `conversation_id` for
  `document_retrieval`, `document_finder`, `portfolio_analysis`. Validates the
  input against the tool's Pydantic schema; on `ValidationError` returns an empty
  plan rather than erroring.
- **Writes:** `plan` of length 0 or 1 (validated, `model_dump(mode="json")`).

### `executor_node` (`executor.py`)
- **Reads:** `plan`, `user_id`, `conversation_id`, `available_documents`, `query`.
- **Empty-plan path:** returns empty results with `rag_used=False`.
- **Ordering strategy:**
  1. **`document_retrieval` steps run first, sequentially**, so RAG context is
     authoritative before the synthesizer and chunk counts are stable.
  2. **All other steps run concurrently** under `asyncio.Semaphore(4)` via
     `asyncio.gather`.
- **Per-step (`_run_step`):** re-injects auth IDs, truncates retrieval queries to
  500 chars, validates and drops `doc_ids` not present in `available_documents`,
  validates input against the tool schema, invokes the tool, and wraps the result
  in a success/error envelope (`{tool_name, status, data|error}`). Never raises —
  a failed step yields an error envelope so siblings still run. Emits
  `tool_call` running/complete/error events around each invocation.
- **`document_finder` follow-up:** if a finder step returns `ready`/`duplicate`,
  the executor immediately runs a `document_retrieval` against the just-ingested
  doc so it's queryable in the same turn (`step_N_retrieval` key).
- **Chunk handling:** `_normalize_chunks` unwraps `DocumentRetrievalOutput` into
  `ChunkDict`s (carrying `chunk_id`, `document_id`, filename, type, score);
  `_dedup_chunks` removes duplicates by content. Emits a `sources` event when any
  chunks exist.
- **Writes:** `tool_results`, `retrieved_chunks`, `reranked_chunks`, `rag_used`.

  > **Note on reranking:** the executor sets `reranked_chunks = all_chunks` with a
  > `# TODO: replace with real reranker`. Fusion and any reranking already
  > happened **inside `RetrievalService.retrieve`** (§4). So
  > `reranked_chunks` here is a passthrough of chunks the retrieval service already
  > ranked — not a second rerank.

### `synthesizer_node` (`synthesizer.py`)
- **Reads:** `tool_results`, `reranked_chunks`, `query`, `conversation_summary`,
  `recent_messages`, `analyst_profile`, `model`.
- **Splits** tool results into `successful` / `failed` envelopes.
- **No-docs guard:** if there are no chunks, no successful tools, and the query is
  document-specific (`_is_document_specific` keyword match), it emits a single
  "No documents uploaded yet" token and stops — no LLM call.
- **System-prompt selection (priority order):**
  1. `reranked_chunks` present → **RAG prompt** (answer only from chunks, cite
     `[N]` by source label).
  2. else successful tool data → **tools prompt** (compute arithmetic from the
     numbers, acknowledge failed tools).
  3. else → **LLM-only prompt** (general knowledge, no fabricated figures).
- **Builds user message** from: rolling summary, last 3 messages, analyst profile,
  the query, a truncated (`≤500` char) tool-results section, and up to 10
  source-labelled chunks.
- **Calls:** OpenAI `model` (request override or `SYNTHESIZER_MODEL`),
  `stream=True`, `temperature=0.2`; emits each delta as a `token` event and
  accumulates `final_output`.
- **Chart extraction:** only on the tool-result path (never RAG / LLM-only).
  A second OpenAI call (`_extract_chart_data`, `json_object`) decides if the tool
  data is chartable (`line`/`bar`/`pie`) and returns a series spec, else `null`.
- **Writes:** `final_output`, `chart_data` (or `error` + `chart_data=None`).

### Agent v2 flags (Phase 3, `docs/specs/agent-v2.md`)
Every flag below defaults to the Phase 2 behaviour. With all of them at their
defaults the graph makes exactly the calls it made before Phase 3: no rewriter
call, no `retrieval_trace` and no `grounding` key. The parity fixture
`tests/agent/fixtures/agent_v1_parity.json` pins this. One change is not flagged:
the router's keyword override now matches whole words only (`target` no longer
matches `get`).

**Rewriter step (`query_understanding.py`).** When `QUERY_REWRITE` is not `off` or
`QUERY_ENTITY_SPLIT=on`, the executor makes one `REWRITER_MODEL` call per retrieval
step (effort `REWRITER_REASONING_EFFORT`, deadline `QUERY_UNDERSTAND_TIMEOUT_S`). The
call returns keyword queries and, per company, a ticker (kept only if it is one of
the available documents' tickers), a form type and a range-checked fiscal year. A timeout, an error or a bad reply gives
an empty result, and the step runs as with the flags off. The query is never logged.

**Retrieval plan (`retrieval_plan.py`, `executor.py`).**
- `QUERY_REWRITE=keyword` retrieves with the first rewrite.
- `multi` retrieves with the original plus up to `QUERY_REWRITE_MAX_VARIANTS`
  rewrites, each `QUERY_VARIANT_DEPTH` deep, and fuses them by reciprocal rank fusion.
- `QUERY_ENTITY_SPLIT=on` makes one target per company when a step names none and
  the question names two or more.
- `RETRIEVAL_MERGE=quota` gives each company group an equal share of
  `SYNTH_CHUNK_CAP`; `concat` keeps the Phase 2 order.
- The calls of one step run concurrently, up to `QUERY_MAX_CONCURRENCY`. One turn
  makes at most `RETRIEVAL_CALLS_MAX` calls.
- A target that returns nothing with rewriter-derived filters is retried once
  without them (`filters_relaxed`).
- `AGENT_TOP_K` fills `top_k` for a retrieval step that sets none.
- When a flag is on, the executor returns `retrieval_trace`: one entry per call.
  It is state only and never persisted.

**Prompts.** `AGENT_PROMPTS=v2` selects the v2 planner and tool-selector prompts.
Both advertise the retrieval filters. The planner sets `fiscal_year` only when the
question says "fiscal" or "FY" with a year, and the selector keeps a single
retrieval step for a company comparison.
`SYNTH_PROMPT=v2` selects the v2 RAG prompt (answer first, exact
figures, a citation on each claim, partial evidence). The tools and LLM-only
prompts are unchanged.

**Synthesizer inputs.**
- `SYNTH_CHUNK_CAP` sets how many chunks are numbered for the model, and so for
  the judge.
- `SYNTH_RETRIEVAL_JSON=omit` drops the retrieval envelopes from "Tool Results".
- `SYNTH_TOOL_JSON_MAX_CHARS` caps each envelope.
- `SOURCES_MATCH_SYNTH=true` makes the `sources` event carry only the numbered
  chunks.

**Grounding (`grounding.py`, `GROUNDING_CHECKS`).** The check is offline: no model
call. It splits the answer into units and checks each figure against the excerpts
its `[N]` markers cite (rounding, scale, `%` and simple derived figures allowed).
It also flags claim sentences without a marker and markers outside the numbered
range.
- `off` (default): no check.
- `observe`: the answer streams as before and is checked afterwards. The report
  goes to `state["grounding"]` and to a `grounding_checked` log event, counts only.
  The answer never changes.
- `enforce`: the answer is buffered, and the `status` event above is sent once.
  - If the check passes, the answer is sent unchanged.
  - If it fails, one non-streamed repair call (`chat_params("synthesizer")`)
    rewrites the draft against the excerpts, and the result is checked again.
  - If that check also fails, or the repair call errors, each unverified figure is
    marked inline with ` (unverified)`.
  - The final text goes out as one `token` event and is the text persisted.

### Post-graph finalization (`chat.py` `_stream_events`, Phases 3–6)
Not a graph node, but where durable state is written:
- Computes `relevance_score` = mean cosine similarity of retrieved chunks (only
  when `rag_used`), and collects `retrieved_chunk_ids` for provenance.
- Persists the assistant `Message` (with `rag_used`, `relevance_score`,
  `retrieved_chunk_ids`, `chart_data`) and bumps `conversation.updated_at`.
- Fires `extract_memories.delay(...)` (cross-session memory, non-blocking).
- Best-effort LangSmith trace URL → `Message.agent_trace`.
- Every 6th message, regenerates the conversation `rolling_summary`
  (`MemoryManager.regenerate_summary`, `SUMMARY_MODEL`).
- Emits `chart_data` (if any) then `done`.

---

## 4. RAG pipeline — embedding → dense + FTS legs → fusion → rerank → synthesis

Implemented in `RetrievalService.retrieve` (`app/services/retrieval.py`, retrieval
v2: `docs/specs/retrieval-v2.md`), invoked by the `document_retrieval` tool. All
retrieval is scoped to a single `(user_id, conversation_id)` and optionally to
`doc_ids`, a ticker and a form type. Every stage is chosen by settings alone.

```mermaid
flowchart LR
    Q[query string] --> EMB[OpenAI embeddings<br/>text-embedding-3-small<br/>1536-dim]
    EMB --> SQL
    Q --> TERMS[FTS_MODE=or: non-stopword<br/>terms joined with OR]
    TERMS --> SQL
    subgraph SQL[one statement, one session]
        DENSE[dense leg<br/>HNSW cosine distance<br/>ef_search, iterative_scan]
        FTS[FTS leg<br/>ts_rank_cd on content_tsv<br/>and: websearch_to_tsquery<br/>or: to_tsquery of OR terms]
        DENSE --> FUSE[FUSION<br/>linear: α·cosine + 1-α·fts_norm<br/>rrf: Σ 1/60+rank]
        FTS --> FUSE
    end
    FUSE --> RR{RERANK_PROVIDER}
    RR -->|passthrough default| OUT[≤ RERANK_MAX ChunkResult]
    RR -->|voyage / cohere| API[hosted rerank<br/>deadline, 1 retry, breaker]
    API -->|applied, optional floor| OUT
    API -->|timeout / error / circuit open| OUT
    OUT --> SYN[synthesizer<br/>cite N by source label]
```

Step by step:

1. **Embed the query** with `text-embedding-3-small` (a 1536-dim vector).
2. **Prelude.** Per transaction, `hnsw.ef_search = max(100, dense leg limit)` and,
   on pgvector ≥ 0.8 (detected at startup), `hnsw.iterative_scan = strict_order`.
3. **Two legs in one SQL statement**, both filtered in SQL by user, conversation,
   `doc_ids`, ticker and form type:
   - *dense*: cosine distance on the HNSW index;
   - *FTS*: `websearch_to_tsquery('english', query)` (`FTS_MODE=and`, every term) or
     `to_tsquery` of the query's non-stopword terms joined by OR (`FTS_MODE=or`; at
     most 32 terms; the conversation's tickers are dropped), ranked by `ts_rank_cd`.
4. **Fusion** (`FUSION`):
   - `linear` (default, Phase 0 ranking): each leg and the pool are `top_k × 3`; FTS
     scores are min-max normalised and the union is scored `α·cosine + (1−α)·fts_norm`
     with `α = HYBRID_SEARCH_ALPHA = 0.7`;
   - `rrf`: legs of up to 100 each, scored `Σ 1/(60 + rank)` over the legs a chunk
     appears in; the top `RERANK_CANDIDATES` (50) form the pool. Cosine is computed
     for every pooled chunk, FTS-only ones included.
   Ties break by `chunk_id`.
5. **Rerank** (`RERANK_PROVIDER`): `passthrough` (default) keeps the fused order.
   `voyage` / `cohere` send the pool to the vendor with `RERANK_TIMEOUT_S` as the
   deadline, one jittered retry for 429/5xx/connection errors, and a per-model circuit
   breaker (5 failures in 60 s open it for 60 s). On any failure the fused order is
   returned (`rerank_mode = fallback` or `circuit_open` in the trace). `RERANK_FLOOR`
   drops low applied scores but keeps at least `RERANK_MIN`. `local` (MiniLM
   cross-encoder) is test-only, needs the `rerank-local` extra and is refused in
   production. An invalid reranker config stops startup. Each document sent to a
   reranker is capped at `RERANK_DOC_MAX_TOKENS` (1500; 0 = no cap), and with
   `RERANK_WITH_HEADER=true` a v2 chunk is sent as `header + "\n" + content`.
6. **Result** — at most `RERANK_MAX` (10) chunks; the tool clamps `top_k` to the same
   value. A `fiscal_year` filter applies only when `FISCAL_FILTER` is not `off` (the
   default, which logs and ignores it): `lenient` keeps that year's chunks and those
   with no fiscal year (all v1 chunks), `strict` only that year's.
7. **Trace and spans** — `retrieve(..., return_trace=True)` returns a metadata-only
   `RetrievalTrace` (ids, ranks, scores, modes, timings; never chunk text or the query),
   and LangSmith child spans `retrieval.embed`, `retrieval.search` and
   `retrieval.rerank` carry the same metadata.

8. **Synthesis.** The executor normalizes `ChunkResult`s into `ChunkDict`s; the
   synthesizer formats up to 10 as `[N] [Source: filename] content` (with
   `SYNTH_CHUNK_LABEL=header`, a v2 chunk's context header replaces the filename)
   and instructs the model to cite inline `[N]` and answer **only** from the chunks.

---

## 5. Document data flow — upload → ingestion → retrieval → synthesis

Two ingestion entry points feed the same Celery task and the same chunk table:

- **User upload** (`chat.py` `_ingest_files`): validates extension
  (`pdf/docx/csv/txt/html`) and size (≤100 MB), inserts a `pending` `Document`,
  writes the bytes to `/app/uploads/<id>.<ext>`, and enqueues
  `ingest_document.delay(...)`. The SSE generator then **polls** the DB (Phase 1)
  until every doc is `ready`/`failed` or the 300 s timeout fires.
- **Agent-fetched** (`document_finder` tool): resolves a filing from SEC EDGAR
  (10-K/10-Q) or the web via Tavily, asks the user to confirm (HIL over Redis),
  downloads it, inserts a `Document`, enqueues the same task, then **subscribes to
  a Redis pub/sub channel** (`document.<id>.status`) and waits up to 600 s.

```mermaid
flowchart TD
    subgraph Upload paths
      A1[User uploads files<br/>chat.py _ingest_files] -->|validate ext+size| D1[(INSERT Document<br/>status=pending)]
      A1 -->|write bytes| FS[/app/uploads/&lt;id&gt;.ext/]
      A2[Agent: document_finder] -->|SEC EDGAR / Tavily + HIL confirm| FS
      A2 --> D1
    end

    D1 --> ENQ[[ingest_document.delay<br/>Celery + Redis broker]]
    FS --> ENQ

    subgraph Celery worker — ingestion.py
      ENQ --> P1[status=processing<br/>publish redis status]
      P1 --> P2[_extract_pages<br/>pdf/docx/csv/txt/html<br/>→ list page_num,text]
      P2 --> G{full_text ≥ 50 chars?}
      G -->|no| FAIL[status=failed<br/>no extractable text]
      G -->|yes| P3[CHUNKER v1: _build_chunks<br/>800 tokens / 100 overlap<br/>v2 HTML/PDF: sections, tables,<br/>context header + page_numbers]
      P3 --> P4[OpenAI embeddings<br/>text-embedding-3-small<br/>batches of 200<br/>retry×3 on API/RateLimit]
      P4 --> P5[(replace DocumentChunk rows<br/>one locked transaction<br/>embedding Vector1536<br/>content_tsv computed)]
      P5 --> P6[Document.chunk_count<br/>status=ready<br/>publish redis status]
    end

    P6 --> WAIT{caller waits}
    WAIT -->|upload path| POLL[chat.py polls DB<br/>SSE ingest_progress]
    WAIT -->|finder path| SUB[document_finder<br/>redis pub/sub listen]

    POLL --> RET
    SUB --> RET[document_retrieval tool<br/>→ RetrievalService.retrieve]
    RET --> RAG[[embed → pgvector → FTS → hybrid → rerank]]
    RAG --> SYN[synthesizer_node<br/>cite N from chunks]
    SYN --> MSG[(assistant Message<br/>rag_used, relevance_score,<br/>retrieved_chunk_ids)]
```

Ingestion task detail (`app/tasks/ingestion.py`, sync SQLAlchemy + sync OpenAI):

1. **Status → processing**, publish to `document.<id>.status`.
2. **Parse** format-specifically into `(page_num, text)` tuples. DOCX preserves
   heading levels as Markdown and flattens tables/textboxes; CSV groups 10 rows
   per "page"; PDF is one tuple per page; TXT/HTML collapse to a single page.
3. **Guard:** if `< 50` extractable chars → `failed` ("no extractable text").
4. **Chunk** with `tiktoken` `cl100k_base`, by `CHUNKER` (the task's
   `chunker_version` argument overrides it):
   - **v1** (the default, and always for DOCX/CSV/TXT): 800-token sliding window,
     100-token overlap. A token→char offset map assigns the source `page_numbers`
     to each chunk.
   - **v2** (HTML and PDF): the file is parsed into blocks (headings, paragraphs,
     tables; `app/ingestion/v2/html_blocks.py`, `pdf_blocks.py`); 10-K/10-Q
     Part/Item sections are detected, with canonical SEC item titles (the raw
     title is kept in `raw_section_title`). Chunks never cross a section; text is
     packed to `CHUNK_TEXT_TARGET_TOKENS` (600), at most `CHUNK_MAX_TOKENS` (800),
     with no overlap; a table is one `chunk_type="table"` chunk up to
     `TABLE_MAX_TOKENS` (3000), else row-boundary parts that repeat its header
     rows. Each chunk has a context header (`ticker | form | fiscal | section`
     plus `Table: title`, at most 200 characters) in the `context_header` column;
     the embedding input is `header + "\n" + content`, and `content` never holds
     the header. An input over `EMBEDDING_INPUT_MAX_TOKENS` (8000) is split, never
     truncated. Fiscal year, period and period end are read from inline-XBRL
     `dei` facts and written to the document and its chunks.
5. **Embed** chunk inputs in batches of `EMBEDDING_BATCH_SIZE` (200;
   `text-embedding-3-small`), and for v2 at most `EMBEDDING_BATCH_MAX_TOKENS`
   tokens a batch (0 means 60,000), sleeping 1 s between batches. Retryable
   errors (429, 5xx, timeouts, connection errors) retry up to 3× with
   exponential backoff (`30·2^retries` s); any other API error, or the final
   retry, marks the document `failed`.
6. **Replace** the document's chunks in one transaction (`_replace_chunks`):
   lock the `documents` row (`SELECT … FOR UPDATE`), delete its chunks, insert
   the new `DocumentChunk` rows (1536-dim `embedding`, `chunker_version`,
   `chunk_metadata` JSONB with page numbers/filename/file type, plus v2's
   section, fiscal and table fields) and set the document's fields. A failure
   before the commit leaves the old chunks. `content_tsv` is a Postgres
   `Computed` column (`to_tsvector('english', content)`, persisted) — the FTS
   index is maintained by the database, not the task.
7. **Status → ready** with `chunk_count`, publish to Redis. The temp file is
   removed only when not retrying.

### Retention and re-ingestion

- **Retained uploads.** With `RETAIN_UPLOADS=true` (the default) an upload (a
  document with no `source_url`) up to `RETAIN_UPLOADS_MAX_BYTES` (50 MB) keeps
  its raw bytes in `document_sources`, written in step 6's transaction; the log
  records only its size and SHA-256. The row is deleted with its document
  (`ON DELETE CASCADE`). Fetched filings are not retained: their `source_url` is
  the source.
- **Re-ingestion** is an operator CLI, not a Celery task (no queue, so the
  single-worker constraint does not apply), run on the machine that holds the
  database:
  `python -m app.maintenance.reingest --conversation <uuid> --to {v1,v2} [--apply] [--limit N]`.
  By default it is a dry run that lists each document's filename, current
  version, source and an estimate of its embedding tokens (`chunk_count × 800`)
  and writes nothing. With `--apply`, each document is rebuilt from its retained
  upload, else from its `source_url` when that is an `https` URL on `sec.gov` or
  `www.sec.gov` (fetched with the EDGAR User-Agent, no redirects); it is parsed,
  chunked and embedded before any write, then swapped in by `_replace_chunks`,
  which re-checks the version under the row lock. Results are `replaced`,
  `skipped_current`, `skipped_no_source` (an upload that predates retention
  stays at its version),
  `skipped_unsupported_source` or `failed` (nothing changed). Exit 0 only when
  no document failed. It refuses a `DATABASE_URL` whose database is
  `fincopilot` unless `--i-know-this-is-production` is passed.
- **Mixed corpora.** Changing `CHUNKER` affects only documents ingested after
  the change; each chunk records its `chunker_version`. Rollback is `CHUNKER=v1`
  and `--to v1`.

Once `ready`, chunks are visible to `RetrievalService.retrieve` (§4) for any
message in that conversation, and the synthesizer cites them in its answer.

---

## Appendix — `AgentState` fields (from `state.py`)

| Field | Written by | Notes |
| --- | --- | --- |
| `user_id`, `conversation_id` | `chat.py` init | stringified UUIDs |
| `query`, `model` | `chat.py` init | raw user message; synth model override |
| `analyst_profile` | `chat.py` (`load_user_memories`) | cross-session memory bullets |
| `conversation_summary`, `recent_messages` | `chat.py` (`load_memory`) | rolling summary + last 3 |
| `has_uploaded_documents`, `available_documents` | `chat.py` init | ready docs for the conversation |
| `classification` | `router_node` | `simple`/`complex`/`ingest` |
| `plan` | `planner_node` *or* `tool_selector_node` | list of `{tool_name, input}` |
| `tool_results` | `executor_node` | `step_N` → ok/error envelope |
| `retrieved_chunks`, `reranked_chunks`, `rag_used` | `executor_node` | normalized `ChunkDict`s |
| `final_output`, `chart_data` | `synthesizer_node` | streamed answer + optional chart |
| `relevance_score` | `chat.py` post-graph | mean cosine of chunks |
| `error` | any node | non-null → conditional edge routes to `END` |
| `retrieval_quality_score`, `retry_count` | `chat.py` init | initialized but not currently mutated by the live graph |
| `portfolio_data` | `chat.py` init (`None`) | reserved; portfolio data currently flows via `tool_results` |
