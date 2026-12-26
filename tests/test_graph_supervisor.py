"""Unit tests for the graph evidence sufficiency supervisor."""
from __future__ import annotations

from agent.graph_supervisor import (
    assess_graph_sufficiency,
    retrieve_supervised_graph,
    select_relevant_graph_hits,
)


def _hit(rid: str, cid: str, subj: str, obj: str, quote: str, pred: str = "has_battery", hop: int = 1):
    return {
        "id": cid, "chunk_id": cid, "title": "doc", "source": "doc",
        "text": quote, "content": quote,
        "graph_evidence": {"relation_id": rid, "subject": subj, "object": obj, "predicate": pred, "quote": quote},
    }


class FakeStore:
    """expand_step stub keyed by exact frontier tuple."""

    def __init__(self, steps):
        self.steps = steps  # list of (expected_frontier_set, hits, neighbors)
        self.calls = []

    def expand_step(self, frontier_names, *, tenant_id="default", limit=40):
        self.calls.append(list(frontier_names))
        expected, hits, neighbors = self.steps[len(self.calls) - 1]
        assert set(frontier_names) == set(expected), f"unexpected frontier {frontier_names} != {expected}"
        return list(hits), list(neighbors)


def test_sufficient_after_first_hop_stops_without_extra_hops():
    store = FakeStore([
        ({"REDMI Note 18 Pro Max", "电池"}, [
            _hit("r1", "c1", "REDMI Note 18 Pro Max", "电池", "REDMI Note 18 Pro Max 电池容量 10080mAh"),
        ], ["电池", "屏幕"]),
    ])
    hits, trace = retrieve_supervised_graph("REDMI Note 18 Pro Max 电池容量多大", store=store, limit=3)
    assert len(store.calls) == 1  # no extra hop at all
    assert trace["hops_used"] == 1 and trace["extra_hops_used"] == 0
    assert trace["stop_reason"] == "sufficient_after_hop1"
    assert trace["sufficient"] is True and len(hits) == 1


def test_insufficient_first_hop_takes_one_extra_hop_then_stops():
    # Query asks BOTH battery and warranty -> after hop1 only battery covered.
    q = "REDMI Note 18 Pro Max 的电池和保修政策怎么样"
    store = FakeStore([
        ({"REDMI Note 18 Pro Max", "电池", "保修"}, [
            _hit("r1", "c1", "REDMI Note 18 Pro Max", "电池", "REDMI Note 18 Pro Max 电池 10080mAh"),
        ], ["保修", "屏幕"]),
        # hop 2 frontier is neighbors not yet visited
        (None, [
            _hit("r2", "c2", "REDMI Note 18 Pro Max", "保修", "REDMI Note 18 Pro Max 支持全国联保保修一年", pred="related_to"),
            # Noise hit that should be filtered out of final returned evidence:
            _hit("r3", "c3", "保修", "发票", "报销发票邮寄说明", pred="related_to"),
        ], ["发票"]),
    ])
    # Patch store second expected frontier dynamically via custom function
    _orig = store.expand_step
    calls = []

    def fake_expand(frontier, *, tenant_id="default", limit=40):
        calls.append(list(frontier))
        if len(calls) == 1:
            return store.steps[0][1], store.steps[0][2]
        # second hop frontier comes from hop1 neighbors excluding already visited seeds
        return store.steps[1][1], store.steps[1][2]

    store.expand_step = fake_expand  # type: ignore[method-assign]
    hits, trace = retrieve_supervised_graph(q, store=store, limit=3, max_extra_hops=2)
    assert len(calls) == 2
    assert trace["extra_hops_used"] == 1
    assert trace["stop_reason"] == "sufficient_after_extra_hop"
    assert all("报销发票" not in h["text"] for h in hits)


def test_never_exceeds_max_extra_hops_budget():
    def make_hop(rid_prefix, hop):
        return [_hit(f"{rid_prefix}{i}", f"c{hop}-{i}", "REDMI K90", "充电", f"REDMI K90 充电相关内容 {i}", pred="charges_with")
                for i in range(4)]

    calls = []

    class AlwaysMissingStore:
        def expand_step(self, frontier, *, tenant_id="default", limit=40):
            calls.append(list(frontier))
            n = len(calls)
            # Always adds new relations but never satisfies battery aspect (only charging shown)
            return make_hop(f"r{n}-", n), [f"新实体{n}a", f"新实体{n}b"]

    hits, trace = retrieve_supervised_graph(
        "REDMI K90 电池容量与续航怎么样", store=AlwaysMissingStore(), limit=3, max_extra_hops=2
    )
    assert len(calls) == 3  # 1 initial + 2 extra hops MAX
    assert trace["hops_used"] == 3 and trace["extra_hops_used"] == 2
    assert trace["stop_reason"] == "max_extra_hops_reached"
    assert trace["sufficient"] is False


def test_low_novelty_early_stop_and_frontier_exhaustion():
    # Hop 1 insufficient; hop 2 repeats same relations (0 new relations) -> stop before hop 3.
    calls = []

    class RepeatStore:
        def expand_step(self, frontier, *, tenant_id="default", limit=40):
            calls.append(1)
            if len(calls) == 1:
                return [_hit("r1", "c1", "REDMI K90", "充电", "REDMI K90 支持 100W 快充", pred="charges_with")], ["快充"]
            return [_hit("r1", "c1", "REDMI K90", "充电", "REDMI K90 支持 100W 快充", pred="charges_with")], ["更多"]

    _, trace = retrieve_supervised_graph("REDMI K90 电池和充电规格", store=RepeatStore(), limit=3, max_extra_hops=2)
    assert trace["stop_reason"] == "low_novelty"
    assert len(calls) == 2 and trace["extra_hops_used"] == 1


def test_no_seed_entities_skips_graph_completely():
    class ShouldNotCallStore:
        def expand_step(self, *a, **k):
            raise AssertionError("expand_step must not be called without seed entities")

    hits, trace = retrieve_supervised_graph("今天天气真不错哈哈哈哈", store=ShouldNotCallStore())
    assert hits == [] and trace["hops_used"] == 0 and trace["stop_reason"] == "no_seed_entities"


def test_assess_sufficiency_multi_aspect_and_selection_diversity():
    pool = [
        _hit("r1", "c1", "REDMI Note 18 Pro Max", "电池", "电池 10080mAh"),
        _hit("r2", "c2", "REDMI Note 18 Pro Max", "电池", "电池容量典型值 10080mAh 大电池"),
        _hit("r3", "c3", "REDMI Note 18 Pro Max", "充电", "支持 120W 充电快充", pred="charges_with"),
    ]
    only_one = select_relevant_graph_hits("REDMI Note 18 Pro Max 电池和充电", pool[:2], limit=3)
    assert assess_graph_sufficiency("REDMI Note 18 Pro Max 电池和充电", only_one)["sufficient"] is False

    chosen = select_relevant_graph_hits("REDMI Note 18 Pro Max 电池和充电", pool, limit=2)
    # Greedy aspect-diverse selection picks both battery and charging instead of 2 battery rows
    texts = " ".join(h["text"] for h in chosen)
    assert "电池" in texts and ("充电" in texts or "快充" in texts)
