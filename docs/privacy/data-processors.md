# Data processors

Third parties that receive user or document data from FinCopilot, what they receive,
and their training and retention terms as read on the date given. Spec
`docs/specs/retrieval-v2.md` req 101 (F-P1-19).

| Processor | Used for | Data sent | Enabled by |
|---|---|---|---|
| OpenAI | Chat models (router, planner, tool selector, synthesizer, summary, title, memory extraction, eval judge) and query/document embeddings (`text-embedding-3-small`) | User queries, conversation context, retrieved document chunks, document text at ingestion | Always (`OPENAI_API_KEY`) |
| LangSmith | Tracing and eval experiments | Agent traces. Retrieval spans carry ids, ranks, scores and timings only, never chunk text or the query | `LANGCHAIN_TRACING_V2=true` |
| Voyage AI (candidate) | Reranking | The user's query and up to 50 retrieved chunk texts per retrieval call | `RERANK_PROVIDER=voyage` |
| Cohere (candidate) | Reranking | The same as Voyage | `RERANK_PROVIDER=cohere` |

`RERANK_PROVIDER=passthrough` (the default) and `local` send nothing to a reranker vendor.

## Retained uploads (ingestion v2, decision Q1)

- **What and where.** With `RETAIN_UPLOADS=true` (the default) the raw bytes of an
  uploaded document (one with no `source_url`) up to `RETAIN_UPLOADS_MAX_BYTES`
  (50 MB) are stored in the `document_sources` table of FinCopilot's own Postgres
  database, with their size and SHA-256. Logs carry only the size and hash, never the
  bytes. Filings fetched from SEC EDGAR are not retained; their `source_url` is kept.
- **How long.** As long as the document exists.
- **How deleted.** Deleting the document deletes its row (`ON DELETE CASCADE`), and so
  does deleting its conversation or its user, which delete the document.
  `RETAIN_UPLOADS=false` stops new rows; rows already stored stay until their
  document is deleted.
- **No new processor.** The bytes never leave the database. Re-ingestion
  (`python -m app.maintenance.reingest`) sends the document text to the embedding
  endpoint, as the first ingestion did (OpenAI above). A filing with no retained
  bytes is downloaded again from sec.gov, a public source, with the EDGAR User-Agent.

## Rerank vendor terms (read 2026-12-13, documentation pages only)

- **Voyage AI.** Customers can opt out of training in the dashboard (needs a payment
  method and an organisation admin; the opt-out is one-way), which also gives zero-day
  retention. The default appears to be opted in; this is inferred, because the terms of
  service page did not load. Models confirmed: `rerank-3`, `rerank-3-lite`.
- **Cohere.** Training opt-out is in the dashboard's Data Controls; Enterprise Data
  Commitments cover paying customers (card on file). The default for trial keys is not
  stated. Logged prompts are deleted after 30 days. Model confirmed: `rerank-v5.0-fast`.

**Before enabling either vendor in production:** turn the training opt-out on for the
account, re-read the terms on that date and record them here.

## Final selection

**Pending M4** (the reranker bake-off in the final measurement session). The Phase 1
plan narrows M4 to Voyage `rerank-3` and `rerank-3-lite` plus the local cross-encoder
(plan A12); Cohere stays selectable but is not measured. No vendor is enabled in
production until M4 and M11 choose one.
