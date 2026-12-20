"""Fixed v2 chunker constants (spec reqs 7, 25, 28; decision Q3).

The sizes are defaults only: the values in force come from settings through
``ChunkerConfig`` (Q3) and are recorded in the eval manifest at seed time. The
values here were fixed before any measurement and are not tuned on golden results.
"""

# Context header format (req 28). Bump when format_header's output changes.
HEADER_FORMAT_VERSION = 1
HEADER_MAX_CHARS = 200

# Default sizes in cl100k_base tokens (settings CHUNK_TEXT_TARGET_TOKENS,
# CHUNK_MAX_TOKENS, TABLE_MAX_TOKENS, EMBEDDING_INPUT_MAX_TOKENS).
TEXT_TARGET_TOKENS = 600
CHUNK_MAX_TOKENS = 800
TABLE_MAX_TOKENS = 3000
EMBED_INPUT_MAX_TOKENS = 8000

# A text chunk below this many tokens merges into the previous chunk of its section (req 25).
MIN_CHUNK_TOKENS = 20

# Per-request embedding token cap used by v2 when EMBEDDING_BATCH_MAX_TOKENS is 0 (req 38).
EMBED_BATCH_MAX_TOKENS_DEFAULT = 60_000

# A text block of at most this many characters can be a table title or a section heading.
SHORT_BLOCK_MAX_CHARS = 200
