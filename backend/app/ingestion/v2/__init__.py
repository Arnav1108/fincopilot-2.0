"""Structure-aware ingestion v2 (docs/specs/ingestion-v2.md).

Pure functions only (D-P2-7): parsing and chunking take bytes and return chunk
drafts, with no database, no embedding call, no network and no settings read.
``ChunkerConfig.from_settings`` is the one place settings are read, by the caller.
"""
