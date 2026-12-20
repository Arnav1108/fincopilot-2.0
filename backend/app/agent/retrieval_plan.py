"""Retrieval plan for agent v2: fusion, merge, targets, variants and budget (pure functions).

Agent-v2 spec R13-R20, R23 as amended by decisions Q10, Q13, Q15 and plan A1, A2, A5.
No I/O and no settings reads here: the executor passes every value in.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

# The reciprocal-rank constant of this module (R18); not retrieval's RRF_K.
FUSION_RRF_K = 60


def fuse_ranked(lists: Sequence[Sequence[Any]], k: int) -> list[Any]:
    """Reciprocal-rank fusion of ranked ``ChunkResult`` lists keyed by ``chunk_id`` (R18).

    ``score = sum(1 / (60 + rank))`` with 1-based ranks. Ties go to the better best
    single rank, then to the earlier variant. A fused chunk keeps its first occurrence's
    content and metadata and its best-ranked occurrence's ``similarity_score``. Returns
    the top ``k``.
    """
    score: dict[str, float] = {}
    best: dict[str, tuple[int, int]] = {}  # chunk_id -> (best rank, variant index of it)
    first: dict[str, Any] = {}
    best_chunk: dict[str, Any] = {}
    for variant, ranked in enumerate(lists):
        for rank, chunk in enumerate(ranked, start=1):
            cid = str(chunk.chunk_id)
            score[cid] = score.get(cid, 0.0) + 1.0 / (FUSION_RRF_K + rank)
            first.setdefault(cid, chunk)
            if cid not in best or (rank, variant) < best[cid]:
                best[cid] = (rank, variant)
                best_chunk[cid] = chunk
    order = sorted(score, key=lambda cid: (-score[cid], best[cid][0], best[cid][1]))
    return [
        first[cid].model_copy(update={"similarity_score": best_chunk[cid].similarity_score})
        for cid in order[: max(k, 0)]
    ]


@dataclass
class Group:
    """One plan step's fused list, or one entity target's list, in rank order (R20)."""

    chunks: list[dict]
    ticker: str | None = None


@dataclass
class Merged:
    chunks: list[dict]
    mode: str  # the mode actually applied: "concat" or "quota"
    quota: list[int] = field(default_factory=list)  # slots per non-empty group (quota only)
    selected: list[int] = field(default_factory=list)  # chunks taken per non-empty group


def _content_dedup(chunks: Sequence[dict]) -> list[dict]:
    """Today's ``executor._dedup_chunks``: first occurrence of each content wins."""
    seen: set[str] = set()
    out = []
    for chunk in chunks:
        if chunk["content"] not in seen:
            seen.add(chunk["content"])
            out.append(chunk)
    return out


def quota_slots(groups: int, cap: int) -> list[int]:
    """``cap // G`` each, the first ``cap % G`` groups one more (R20.2)."""
    return [cap // groups + (1 if i < cap % groups else 0) for i in range(groups)]


def merge_groups(groups: Sequence[Group], cap: int, mode: str) -> Merged:
    """Merge groups into the list the synthesizer numbers (R20, Q15).

    ``concat`` is today's behaviour: every chunk in group order, deduplicated by content,
    uncut. ``quota`` applies only when at least two groups have chunks and every such
    group carries a ticker (Q15); otherwise it is ``concat``. Under quota each group gets
    its slots, picked by rank and skipping a chunk whose ``chunk_id`` or content is
    already taken; slots a group cannot fill go round-robin, in group order, to groups
    that still have chunks. The result is group-major.
    """
    nonempty = [g for g in groups if g.chunks]
    if mode != "quota" or len(nonempty) < 2 or not all(g.ticker for g in nonempty):
        return Merged(chunks=_content_dedup([c for g in groups for c in g.chunks]), mode="concat")

    slots = quota_slots(len(nonempty), cap)
    seen_ids: set[str] = set()
    seen_content: set[str] = set()
    picked: list[list[dict]] = [[] for _ in nonempty]
    cursor = [0] * len(nonempty)

    def take(gi: int) -> bool:
        chunks = nonempty[gi].chunks
        while cursor[gi] < len(chunks):
            chunk = chunks[cursor[gi]]
            cursor[gi] += 1
            cid = (chunk.get("metadata") or {}).get("chunk_id")
            if (cid is not None and cid in seen_ids) or chunk["content"] in seen_content:
                continue
            if cid is not None:
                seen_ids.add(cid)
            seen_content.add(chunk["content"])
            picked[gi].append(chunk)
            return True
        return False

    free = 0
    for gi, n in enumerate(slots):
        got = 0
        while got < n and take(gi):
            got += 1
        free += n - got
    while free > 0:
        progressed = False
        for gi in range(len(nonempty)):
            if free == 0:
                break
            if take(gi):
                free -= 1
                progressed = True
        if not progressed:
            break
    return Merged(chunks=[c for p in picked for c in p], mode="quota", quota=slots,
                  selected=[len(p) for p in picked])
