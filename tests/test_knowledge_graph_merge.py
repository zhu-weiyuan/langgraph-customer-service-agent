from __future__ import annotations

from agent.knowledge_graph import merge_evidence


def test_merge_evidence_keeps_direct_hits_before_graph_supplements():
    base = [
        {"id": "b1", "title": "direct-1", "rerank_score": 0.02},
        {"id": "b2", "title": "direct-2", "rerank_score": 0.01},
    ]
    graph = [
        {"id": "g1", "title": "graph-1", "score": 0.35, "graph_evidence": {"relation_id": "r1"}},
    ]
    merged = merge_evidence(base, graph, limit=5)
    assert [hit["id"] for hit in merged] == ["b1", "b2", "g1"]
    assert merged[2]["graph_supplement"] is True
    assert merged[0]["rerank_score"] == 0.02


def test_merge_evidence_deduplicates_graph_chunk_and_attaches_provenance():
    base = [{"id": "c1", "title": "direct", "rerank_score": 0.8}]
    graph = [{
        "id": "c1", "title": "graph", "score": 0.35,
        "graph_evidence": {"relation_id": "r1"},
    }, {
        "id": "c2", "title": "graph-only", "score": 0.35,
        "graph_evidence": {"relation_id": "r2"},
    }]
    merged = merge_evidence(base, graph, limit=5)
    assert [hit["id"] for hit in merged] == ["c1", "c2"]
    assert merged[0]["rerank_score"] == 0.8
    assert merged[0]["graph_evidence"] == {"relation_id": "r1"}
    assert merged[1]["graph_supplement"] is True


def test_merge_evidence_truncates_only_after_direct_hits():
    base = [{"id": f"b{i}", "rerank_score": 1.0 - i * 0.1} for i in range(5)]
    graph = [{"id": "g1", "score": 0.35}, {"id": "g2", "score": 0.35}]
    merged = merge_evidence(base, graph, limit=5)
    assert [hit["id"] for hit in merged] == ["b0", "b1", "b2", "b3", "b4"]
