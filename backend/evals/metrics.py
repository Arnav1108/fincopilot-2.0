"""Quote normalisation, the relevance predicate and ranking metrics (spec reqs 33-41).

Pure functions with no I/O. Relevance is quote-based only (audit F1/F2): a chunk is
relevant to an evidence item when a window of the item's normalised ``answer_quote``
appears in the chunk's normalised text.
"""
from __future__ import annotations

import math
import unicodedata
from collections.abc import Collection, Hashable, Iterable, Mapping, Sequence
from typing import Any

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


# ── Rank metrics (spec reqs 36-40) ─────────────────────────────────────────
# The rank-based metrics take the output of ``first_ranks``. Every question they
# score has at least one evidence item; an empty list raises ValueError, because
# unanswerable questions are never scored (spec req 46).

def _check(n_items: int, k: int) -> None:
    if n_items == 0:
        raise ValueError("a scored question needs at least one evidence item")
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")


def _found(ranks: Sequence[int | None], k: int) -> list[bool]:
    _check(len(ranks), k)
    return [r is not None and r <= k for r in ranks]


def hit_at_k(ranks: Sequence[int | None], k: int) -> int:
    """1 if every evidence item has ``first_rank <= k``, else 0 (spec req 36, headline)."""
    return int(all(_found(ranks, k)))


def any_hit_at_k(ranks: Sequence[int | None], k: int) -> int:
    """1 if at least one evidence item has ``first_rank <= k``, else 0 (spec req 36a, diagnostic)."""
    return int(any(_found(ranks, k)))


def mrr_at_k(ranks: Sequence[int | None], k: int) -> float:
    """``1 / min(first_rank)`` over items found within k, else 0 (spec req 37)."""
    found = [r for r, ok in zip(ranks, _found(ranks, k)) if ok]
    return 1.0 / min(found) if found else 0.0


def evidence_coverage_at_k(ranks: Sequence[int | None], k: int) -> float:
    """Fraction of evidence items with ``first_rank <= k`` (spec req 39)."""
    found = _found(ranks, k)
    return sum(found) / len(found)


def ndcg_at_k(
    returned_ids: Sequence[Hashable],
    relevant_sets: Sequence[Collection[Hashable]],
    k: int,
) -> float:
    """Binary nDCG@k, collapsed per quote (spec req 38).

    Walking ranks 1..k, a rank earns gain 1 when its chunk is relevant to an evidence
    item not yet credited, and credits the lowest-index such item. So duplicate chunks
    for one quote earn nothing after the first, and nDCG never exceeds 1.
    """
    _check(len(relevant_sets), k)
    credited: set[int] = set()
    dcg = 0.0
    for rank, cid in enumerate(returned_ids[:k], start=1):
        item = next(
            (i for i, rel in enumerate(relevant_sets) if i not in credited and cid in rel),
            None,
        )
        if item is not None:
            credited.add(item)
            dcg += 1.0 / math.log2(rank + 1)
    idcg = sum(1.0 / math.log2(r + 1) for r in range(1, min(len(relevant_sets), k) + 1))
    return dcg / idcg


def doc_matched_hit_at_k(
    returned: Sequence[tuple[Hashable, Hashable]],
    relevant_sets: Sequence[Collection[Hashable]],
    evidence_doc_ids: Sequence[Hashable],
    k: int,
) -> int:
    """Hit@k where a chunk counts only if it comes from the item's own document (spec req 40).

    ``returned`` is the ranked ``(chunk_id, document_id)`` list. ``evidence_doc_ids[i]`` is
    the manifest document id of evidence item ``i``. Diagnostic only.
    """
    if len(evidence_doc_ids) != len(relevant_sets):
        raise ValueError("evidence_doc_ids and relevant_sets differ in length")
    ranks: list[int | None] = []
    for relevant, doc_id in zip(relevant_sets, evidence_doc_ids):
        rank = next(
            (r for r, (cid, did) in enumerate(returned, start=1) if cid in relevant and did == doc_id),
            None,
        )
        ranks.append(rank)
    return hit_at_k(ranks, k)


def score_at_k(
    returned_ids: Sequence[Hashable],
    relevant_sets: Sequence[Collection[Hashable]],
    k: int,
) -> dict[str, Any]:
    """All per-question rank metrics for one ranked list at one k.

    ``returned_ids`` must come from a call made at this k (spec req 45); only its first
    k entries are scored.
    """
    ranks = first_ranks(returned_ids[:k], relevant_sets)
    return {
        "first_ranks": ranks,
        "hit": hit_at_k(ranks, k),
        "any_hit": any_hit_at_k(ranks, k),
        "mrr": mrr_at_k(ranks, k),
        "ndcg": ndcg_at_k(returned_ids, relevant_sets, k),
        "evidence_coverage": evidence_coverage_at_k(ranks, k),
    }


# ── Aggregation (spec req 41) ──────────────────────────────────────────────

def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _group(records: list[Mapping[str, Any]], keys: Sequence[str]) -> dict[str, Any]:
    ok = [r for r in records if not r.get("error")]
    out: dict[str, Any] = {"n": len(ok), "n_errors": len(records) - len(ok)}
    for key in keys:
        values = [float(r[key]) for r in ok if r.get(key) is not None]
        out[key] = _mean(values)
    return out


def aggregate(records: Iterable[Mapping[str, Any]], keys: Sequence[str]) -> dict[str, Any]:
    """Arithmetic means of ``keys`` over questions, overall and per category (spec req 41).

    Each record is a flat mapping with ``category``, an optional ``error`` and the metric
    values. Records with a truthy ``error`` are excluded from every mean and counted in
    ``n_errors``. A ``None`` metric value (for example an unscored judge) is left out of
    that key's mean only. ``n`` is the number of non-errored questions; a key with no
    values has mean ``None``.

    Returns ``{"overall": group, "by_category": {category: group}}`` where each group is
    ``{"n", "n_errors", <key>: mean, ...}``. Categories are sorted.
    """
    records = list(records)
    categories = sorted({r["category"] for r in records})
    return {
        "overall": _group(records, keys),
        "by_category": {
            cat: _group([r for r in records if r["category"] == cat], keys) for cat in categories
        },
    }
