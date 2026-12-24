"""Pure retrieval-plan functions (agent-v2 spec R13-R20, R23; plan P3-5, Q10, Q15, A1, A2, A5; T11-T13)."""
from __future__ import annotations

import uuid

import pytest

from app.agent import retrieval_plan as rp
from app.schemas.document import ChunkResult

DOC = uuid.UUID("00000000-0000-4000-8000-0000000000d1")


def _cr(n: int, score: float = 0.5, content: str | None = None) -> ChunkResult:
    return ChunkResult(chunk_id=uuid.UUID(int=n), document_id=DOC, similarity_score=score,
                       content=content or f"chunk {n}", metadata={"n": n})


def _ids(chunks) -> list[int]:
    return [c.chunk_id.int for c in chunks]


# ── T11: fuse_ranked (R18) ────────────────────────────────────────────────────

def test_t11_shared_chunk_ranks_first():
    fused = rp.fuse_ranked([[_cr(1), _cr(2)], [_cr(3), _cr(2)]], 10)
    assert _ids(fused) == [2, 1, 3]


def test_t11_ties_by_best_rank_then_variant_order():
    # 1 and 3 both have one rank-1 occurrence: variant order decides; 2 and 4 alike.
    assert _ids(rp.fuse_ranked([[_cr(1), _cr(2)], [_cr(3), _cr(4)]], 10)) == [1, 3, 2, 4]
    # The same lists in the other variant order flip each tie.
    assert _ids(rp.fuse_ranked([[_cr(3), _cr(4)], [_cr(1), _cr(2)]], 10)) == [3, 1, 4, 2]


def test_t11_k_cut_and_empty_lists():
    assert _ids(rp.fuse_ranked([[_cr(1), _cr(2), _cr(3)]], 2)) == [1, 2]
    assert rp.fuse_ranked([], 5) == [] and rp.fuse_ranked([[], []], 5) == []


def test_t11_one_list_equals_itself():
    chunks = [_cr(i, 0.9 - i / 10) for i in range(5)]
    assert rp.fuse_ranked([chunks], 5) == chunks


def test_t11_content_from_first_occurrence_score_from_best_rank():
    a = _cr(7, score=0.11, content="first text")
    b = _cr(7, score=0.99, content="second text")
    fused = rp.fuse_ranked([[_cr(1), _cr(2), a], [b]], 10)
    (seven,) = [c for c in fused if c.chunk_id.int == 7]
    assert seven.content == "first text" and seven.similarity_score == 0.99
    assert a.similarity_score == 0.11  # inputs are not mutated


# ── T12: merge_groups (R20, Q15) ──────────────────────────────────────────────

def _cd(tag: str, i: int, chunk_id: str | None = None, content: str | None = None) -> dict:
    return {"content": content or f"{tag}{i}", "score": 1.0 - i / 100,
            "metadata": {"chunk_id": chunk_id or f"{tag}{i}"}}


def _g(tag: str, n: int, ticker: str | None = "T") -> rp.Group:
    return rp.Group(chunks=[_cd(tag, i) for i in range(n)], ticker=ticker and f"{ticker}{tag}")


def _tags(merged: rp.Merged) -> list[str]:
    return [c["content"] for c in merged.chunks]


def test_t12_one_group_equals_concat():
    g = _g("a", 12)
    assert rp.merge_groups([g], 10, "quota") == rp.merge_groups([g], 10, "concat")
    assert len(rp.merge_groups([g], 10, "quota").chunks) == 12  # concat is uncut, as today


def test_t12_concat_is_todays_extend_and_content_dedup():
    groups = [_g("a", 3), rp.Group(chunks=[_cd("b", 0, content="a1"), _cd("b", 1)], ticker="X")]
    merged = rp.merge_groups(groups, 10, "concat")
    assert _tags(merged) == ["a0", "a1", "a2", "b1"] and merged.mode == "concat"


def test_t12_two_groups_five_and_five_group_major():
    merged = rp.merge_groups([_g("a", 8), _g("b", 8)], 10, "quota")
    assert _tags(merged) == [f"a{i}" for i in range(5)] + [f"b{i}" for i in range(5)]
    assert (merged.mode, merged.quota, merged.selected) == ("quota", [5, 5], [5, 5])


def test_t12_three_groups_four_three_three():
    merged = rp.merge_groups([_g("a", 8), _g("b", 8), _g("c", 8)], 10, "quota")
    assert merged.quota == [4, 3, 3] == merged.selected
    assert _tags(merged)[:4] == ["a0", "a1", "a2", "a3"] and _tags(merged)[4] == "b0"


def test_t12_freed_slots_go_round_robin():
    merged = rp.merge_groups([_g("a", 2), _g("b", 8), _g("c", 8)], 10, "quota")
    # quota 4/3/3; a frees 2 -> b and c one each, in group order.
    assert merged.selected == [2, 4, 4]
    assert _tags(merged) == ["a0", "a1", "b0", "b1", "b2", "b3", "c0", "c1", "c2", "c3"]


def test_t12_duplicates_skipped_and_next_chunk_fills():
    b = rp.Group(chunks=[_cd("b", 0, chunk_id="a0"), _cd("b", 1, content="a1"), _cd("b", 2), _cd("b", 3),
                         _cd("b", 4), _cd("b", 5), _cd("b", 6)], ticker="TB")
    merged = rp.merge_groups([_g("a", 5), b], 10, "quota")
    assert _tags(merged) == ["a0", "a1", "a2", "a3", "a4", "b2", "b3", "b4", "b5", "b6"]


def test_t12_cap_three_two_groups_two_plus_one():
    merged = rp.merge_groups([_g("a", 5), _g("b", 5)], 3, "quota")
    assert _tags(merged) == ["a0", "a1", "b0"] and merged.quota == [2, 1]


def test_t12_empty_groups_do_not_count():
    merged = rp.merge_groups([_g("a", 5), rp.Group(chunks=[], ticker="X"), _g("b", 5)], 4, "quota")
    assert merged.quota == [2, 2] and _tags(merged) == ["a0", "a1", "b0", "b1"]


@pytest.mark.parametrize(
    "groups",
    [
        [_g("a", 6, ticker=None), _g("b", 6, ticker=None)],  # two doc_ids groups without a ticker
        [_g("a", 6), _g("b", 6, ticker=None)],  # one ticker group, one without
    ],
)
def test_q15_quota_needs_a_ticker_on_every_group(groups):
    merged = rp.merge_groups(groups, 10, "quota")
    assert merged == rp.merge_groups(groups, 10, "concat") and len(merged.chunks) == 12


@pytest.mark.parametrize(("groups", "cap", "expected"), [(2, 10, [5, 5]), (3, 10, [4, 3, 3]), (4, 3, [1, 1, 1, 0])])
def test_quota_slots(groups, cap, expected):
    assert rp.quota_slots(groups, cap) == expected


# ── T13: targets and variants (R13, R14, R16, R23; Q15, A1, A2, A5) ───────────

from app.agent.query_understanding import Entity, Understanding  # noqa: E402

STEP = {"query": "operating income Walmart Amazon", "top_k": 5, "doc_ids": None, "ticker": None,
        "doc_type": None, "fiscal_year": None}
TWO = Understanding(keyword_queries=("operating income", "operating profit"),
                    entities=(Entity("WMT", 2025, "10-K", ("operating income wmt",)),
                              Entity("AMZN", None, None, ("operating income amzn", "income from operations"))))


def _targets(step=None, und=TWO, **flags):
    return rp.build_targets({**STEP, **(step or {})}, und, rp.Flags(**flags))


def _v(t) -> list[tuple[str, str]]:
    return [(v.kind, v.query) for v in t.variants]


@pytest.mark.parametrize("step", [{"doc_ids": ["u1"]}, {"ticker": "WMT"}])
def test_t13_targeted_step_is_never_split(step):
    (t,) = _targets(step, split=True, rewrite="keyword")
    assert (t.split, t.doc_ids, t.ticker, t.derived) == (False, step.get("doc_ids"), step.get("ticker"), ())
    assert _v(t) == [("keyword", "operating income")]


def test_t13_two_distinct_tickers_split_with_ceil_k():
    a, b = _targets(split=True, rewrite="off", cap=10)
    assert [(t.ticker, t.fiscal_year, t.doc_type, t.k, t.split) for t in (a, b)] == [
        ("WMT", 2025, "10-K", 5, True), ("AMZN", None, None, 5, True)]
    assert a.derived == ("ticker", "doc_type", "fiscal_year") and b.derived == ("ticker",)
    assert _v(a) == [("entity", "operating income wmt")]  # off with split: the entity rewrite
    (c, d, e) = _targets(und=Understanding(entities=TWO.entities + (Entity("TGT", None, None),)), split=True, cap=10)
    assert [t.k for t in (c, d, e)] == [4, 4, 4]  # ceil(10 / 3)
    assert _v(e) == [("original", STEP["query"])]


def test_t13_same_ticker_twice_does_not_split():
    und = Understanding(entities=(Entity("WMT", None, None), Entity("WMT", 2025, None)))
    (t,) = _targets(und=und, split=True)
    assert (t.split, t.ticker) == (False, None)


def test_t13_one_entity_gives_filters_only_with_split():
    und = Understanding(keyword_queries=("net sales",), entities=(Entity("WMT", 2025, "10-Q"),))
    (on,) = _targets(und=und, split=True, rewrite="keyword")
    (off,) = _targets(und=und, split=False, rewrite="keyword")
    assert on.filters() == {"ticker": "WMT", "doc_type": "10-Q", "fiscal_year": 2025} and not on.split
    assert off.filters() == {"ticker": None, "doc_type": None, "fiscal_year": None} and off.derived == ()
    assert _v(on) == _v(off) == [("keyword", "net sales")]


def test_t13_precedence_step_filters_win():
    und = Understanding(entities=(Entity("WMT", 2025, "10-Q"),))
    (t,) = _targets({"doc_type": "10-K", "fiscal_year": 2024}, und=und, split=True)
    assert t.filters() == {"ticker": "WMT", "doc_type": "10-K", "fiscal_year": 2024} and t.derived == ("ticker",)
    a, _ = _targets({"fiscal_year": 2024}, split=True)
    assert a.fiscal_year == 2024 and "fiscal_year" not in a.derived


def test_q15_no_usable_ticker_is_one_target():
    und = Understanding(keyword_queries=("net sales",), entities=(Entity(None, 2025, None), Entity(None, None, None)))
    (t,) = _targets(und=und, split=True, rewrite="multi")
    assert (t.split, t.ticker) == (False, None)
    assert _v(t) == [("original", STEP["query"]), ("keyword", "net sales")]  # variants still apply (A5)


@pytest.mark.parametrize(
    ("mode", "max_rewrites", "rewrites", "expected"),
    [
        ("keyword", 2, ("a", "b"), [("keyword", "a")]),  # A2: the first rewrite only
        ("keyword", 2, (), [("original", "Q")]),
        ("multi", 2, ("a", "b", "c"), [("original", "Q"), ("keyword", "a"), ("keyword", "b")]),  # A1
        ("multi", 3, ("a", "b", "c"), [("original", "Q"), ("keyword", "a"), ("keyword", "b"), ("keyword", "c")]),
        ("multi", 1, ("a", "b"), [("original", "Q"), ("keyword", "a")]),
        ("multi", 2, (" q ", "A"), [("original", "Q"), ("keyword", "A")]),  # de-duplicated
        ("off", 2, ("a",), [("original", "Q")]),
    ],
)
def test_t13_variants_per_mode(mode, max_rewrites, rewrites, expected):
    assert [(v.kind, v.query) for v in rp.variants(rp.Target("Q", rewrites), mode, max_rewrites)] == expected


def test_t13_split_target_multi_uses_entity_rewrites():
    _, b = _targets(split=True, rewrite="multi", max_rewrites=2)
    assert _v(b) == [("original", STEP["query"]), ("entity", "operating income amzn"),
                     ("entity", "income from operations")]


# ── T13: the call budget (R19, amended by Q5: no hyde) ───────────────────────

FOUR = Understanding(entities=tuple(Entity(t, None, None, (f"{t} a", f"{t} b")) for t in ("W", "X", "Y", "Z")))


def test_t13_budget_four_entities_three_variants_max_eight():
    targets = _targets(und=FOUR, split=True, rewrite="multi", max_rewrites=2)
    assert sum(len(t.variants) for t in targets) == 12
    budget = rp.apply_budget(targets, 8)
    assert (budget.dropped, budget.exceeded) == (4, False)
    assert [_v(t) for t in budget.targets] == [[("original", STEP["query"]), ("entity", f"{t} a")]
                                               for t in ("W", "X", "Y", "Z")]


def test_t13_budget_then_drops_originals_from_the_last_target():
    budget = rp.apply_budget(_targets(und=FOUR, split=True, rewrite="multi"), 6)
    assert [len(t.variants) for t in budget.targets] == [2, 2, 1, 1]
    assert _v(budget.targets[3]) == [("entity", "Z a")] and budget.dropped == 6


def test_t13_every_target_keeps_one_call():
    budget = rp.apply_budget(_targets(und=FOUR, split=True, rewrite="multi"), 2)
    assert [_v(t) for t in budget.targets] == [[("entity", f"{t} a")] for t in ("W", "X", "Y", "Z")]
    assert budget.exceeded and budget.dropped == 8


def test_t13_budget_within_limit_is_untouched():
    targets = _targets(rewrite="multi")
    before = [_v(t) for t in targets]
    budget = rp.apply_budget(targets, 8)
    assert [_v(t) for t in budget.targets] == before and (budget.dropped, budget.exceeded) == (0, False)


def test_t13_budget_last_resort_drops_variants_of_the_last_target():
    t = rp.Target("Q", variants=[rp.Variant("original", "Q"), rp.Variant("original", "R")])
    budget = rp.apply_budget([rp.Target("P", variants=[rp.Variant("original", "P")]), t], 2)
    assert [len(x.variants) for x in budget.targets] == [1, 1] and _v(budget.targets[1]) == [("original", "Q")]
