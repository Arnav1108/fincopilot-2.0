"""Quote normalisation, the relevance predicate and ranking metrics (spec reqs 33-41).

Pure functions with no I/O. Relevance is quote-based only (audit F1/F2): a chunk is
relevant to an evidence item when a window of the item's normalised ``answer_quote``
appears in the chunk's normalised text.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Collection, Hashable, Sequence

# Window length for long quotes (spec req 34).
WINDOW = 60


def normalise(text: str) -> str:
    """Normalise text for quote matching (spec req 33).

    In order: Unicode NFKC, lowercase, delete every punctuation (``P*``) and symbol
    (``S*``) character, then collapse all whitespace runs to one space.
    """
    text = unicodedata.normalize("NFKC", text).lower()
    text = "".join(ch for ch in text if not unicodedata.category(ch).startswith(("P", "S")))
    return " ".join(text.split())


def quote_windows(answer_quote: str) -> tuple[str, ...]:
    """The substrings of the normalised quote that ``is_relevant`` looks for (spec req 34).

    Every 60-character slice at stride 1 when the normalised quote is at least 60
    characters long; otherwise the whole normalised quote. Duplicates are dropped.
    An empty normalised quote has no windows and is never relevant.
    """
    quote = normalise(answer_quote)
    if not quote:
        return ()
    if len(quote) < WINDOW:
        return (quote,)
    return tuple(dict.fromkeys(quote[i : i + WINDOW] for i in range(len(quote) - WINDOW + 1)))


def matches_windows(normalised_chunk: str, windows: Collection[str]) -> bool:
    """True if any window is a substring of an already-normalised chunk text.

    Lets callers that score many chunks against one quote normalise each side once.
    """
    return any(window in normalised_chunk for window in windows)


def is_relevant(chunk_text: str, answer_quote: str) -> bool:
    """True iff some window of the normalised quote is in the normalised chunk (spec req 34)."""
    return matches_windows(normalise(chunk_text), quote_windows(answer_quote))


def first_ranks(
    returned_ids: Sequence[Hashable],
    relevant_sets: Sequence[Collection[Hashable]],
) -> list[int | None]:
    """1-based rank of the first returned id relevant to each evidence item (spec req 35).

    ``relevant_sets[i]`` holds the chunk ids relevant to evidence item ``i``. The
    result has one entry per item: its first rank in ``returned_ids``, or ``None``.
    """
    ranks: list[int | None] = []
    for relevant in relevant_sets:
        rank = next((r for r, cid in enumerate(returned_ids, start=1) if cid in relevant), None)
        ranks.append(rank)
    return ranks
