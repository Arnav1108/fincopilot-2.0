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


# ── Targets, variants and the call budget (R13-R17, R19, R23; Q10, Q15, A1, A2, A5) ──

FILTER_KEYS = ("ticker", "doc_type", "fiscal_year")
TOOL_MAX_K = 10  # the tool clamps to TOOL_MAX_TOP_K; a split group's k never exceeds it (R23)


@dataclass(frozen=True)
class Flags:
    rewrite: str = "off"  # QUERY_REWRITE
    split: bool = False  # QUERY_ENTITY_SPLIT == "on"
    max_rewrites: int = 2  # QUERY_REWRITE_MAX_VARIANTS (A1)
    cap: int = 10  # SYNTH_CHUNK_CAP


@dataclass(frozen=True)
class Variant:
    kind: str  # "original", "keyword" (a rewrite of a non-split target) or "entity" (of a split target)
    query: str


@dataclass
class Target:
    original: str
    rewrites: tuple[str, ...] = ()
    split: bool = False
    k: int = 5
    doc_ids: list | None = None
    ticker: str | None = None
    doc_type: str | None = None
    fiscal_year: int | None = None
    derived: tuple[str, ...] = ()  # filter keys the rewriter supplied (relaxed by R15)
    variants: list[Variant] = field(default_factory=list)

    def filters(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in FILTER_KEYS}


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def variants(target: Target, mode: str, max_rewrites: int) -> list[Variant]:
    """R16 as amended: keyword = the first rewrite (else the original, A2); multi = the
    original plus up to ``max_rewrites`` rewrites, de-duplicated; off (split on) = the
    original, or for a split target its first entity rewrite."""
    kind = "entity" if target.split else "keyword"
    if mode == "keyword":
        return [Variant(kind, target.rewrites[0])] if target.rewrites else [Variant("original", target.original)]
    if mode == "multi":
        out = [Variant("original", target.original)]
        for text in target.rewrites[:max_rewrites]:
            if _norm(text) not in {_norm(v.query) for v in out}:
                out.append(Variant(kind, text))
        return out
    if target.split and target.rewrites:
        return [Variant("entity", target.rewrites[0])]
    return [Variant("original", target.original)]


def _fill(base: dict[str, Any], entity: Any) -> dict[str, Any]:
    """R14: the step's own filters win; the entity fills only missing keys (marked derived)."""
    out, derived = dict(base), []
    for key, value in (("ticker", entity.ticker), ("doc_type", entity.form_type), ("fiscal_year", entity.fiscal_year)):
        if out[key] is None and value is not None:
            out[key] = value
            derived.append(key)
    return {**out, "derived": tuple(derived)}


def build_targets(step_input: dict, understanding: Any, flags: Flags) -> list[Target]:
    """R13, R14, Q15. ``step_input`` is the validated step (query already cut, top_k set).

    Rewriter filters apply only with split on; a step with ``doc_ids`` or ``ticker`` is
    never split; only entities with distinct tickers are split off (one target each,
    ``k = min(10, ceil(cap / G))``); a step without a usable ticker stays one target.
    """
    base = {key: step_input.get(key) for key in FILTER_KEYS}
    common = {"original": step_input["query"], "k": int(step_input.get("top_k") or 5),
              "doc_ids": step_input.get("doc_ids") or None}
    entities = list(understanding.entities)
    top_level = tuple(understanding.keyword_queries)
    targets: list[Target]
    if common["doc_ids"] or base["ticker"]:
        targets = [Target(rewrites=top_level, **common, **base)]
    elif flags.split and len({e.ticker for e in entities if e.ticker}) >= 2:
        chosen, seen = [], set()
        for e in entities:
            if e.ticker and e.ticker not in seen:
                seen.add(e.ticker)
                chosen.append(e)
        common["k"] = min(TOOL_MAX_K, -(-flags.cap // len(chosen)))
        targets = [Target(rewrites=e.keyword_queries, split=True, **common, **_fill(base, e)) for e in chosen]
    elif len(entities) == 1:
        e = entities[0]
        filled = _fill(base, e) if flags.split else {**base, "derived": ()}
        targets = [Target(rewrites=top_level or e.keyword_queries, **common, **filled)]
    else:
        targets = [Target(rewrites=top_level, **common, **base)]
    for t in targets:
        t.variants = variants(t, flags.rewrite, flags.max_rewrites)
    return targets


@dataclass
class Budget:
    targets: list[Target]
    dropped: int  # variant calls removed
    exceeded: bool  # one call per target is still more than the budget


def apply_budget(targets: list[Target], calls_max: int) -> Budget:
    """Fit the targets' variant calls into ``calls_max`` (R19 edge case, amended by Q5).

    Drop order: the last rewrites first (a target keeps its first rewrite), then the
    original where a rewrite remains, then the variants of the lowest-priority (last)
    targets. Every target keeps one call; each pass scans from the last target.
    """
    total = sum(len(t.variants) for t in targets)
    dropped = 0

    def rewrites(t: Target) -> int:
        return sum(1 for v in t.variants if v.kind != "original")

    def last_rewrite(t: Target) -> bool:
        if len(t.variants) > 1 and rewrites(t) > 1 and t.variants[-1].kind != "original":
            t.variants.pop()
            return True
        return False

    def original(t: Target) -> bool:
        if len(t.variants) > 1 and t.variants[0].kind == "original" and rewrites(t):
            t.variants.pop(0)
            return True
        return False

    def any_variant(t: Target) -> bool:
        if len(t.variants) > 1:
            t.variants.pop()
            return True
        return False

    for rule in (last_rewrite, original, any_variant):
        progressed = True
        while total > calls_max and progressed:
            progressed = False
            for t in reversed(targets):
                if total <= calls_max:
                    break
                if rule(t):
                    total -= 1
                    dropped += 1
                    progressed = True
    return Budget(targets=targets, dropped=dropped, exceeded=total > calls_max)
