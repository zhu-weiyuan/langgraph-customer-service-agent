"""Regression tests for _augment_with_graph scope & compound-aspect gap fill."""
from __future__ import annotations

import agent.agentic_rag as ar
import agent.graph_supervisor as gs


def test_augment_with_graph_real_path_records_trace(monkeypatch):
    monkeypatch.setenv("GRAPH_RAG_ENABLED", "1")
    monkeypatch.setenv("GRAPH_SUPERVISOR_ENABLED", "1")
    """Guards against _os NameError / silent swallow inside _augment_with_graph."""
    fake_hit = {
        "id": "c-graph-1", "title": "doc", "source": "doc", "text": "电池容量 10080mAh",
        "graph_evidence": {"relation_id": "r1"},
    }
    fake_trace = {"hops_used": 1, "extra_hops_used": 0, "stop_reason": "sufficient_after_hop1"}

    def fake_sup(query, *, tenant_id="default", limit=3, max_extra_hops=2):
        assert tenant_id == "default"
        return [fake_hit], dict(fake_trace)

    monkeypatch.setattr(gs, "retrieve_supervised_graph", fake_sup)
    result = {"graph_entities": [], "graph_hits": 0, "graph_used": False, "graph_supervision": []}
    merged = ar._augment_with_graph("REDMI Note 18 Pro Max 电池容量", [], result, tenant_id="default")

    assert result["graph_hits"] >= 1
    assert result["graph_used"] is True
    assert result["graph_supervision"] and result["graph_supervision"][0]["stop_reason"] == "sufficient_after_hop1"
    assert len(merged) >= 1


def test_compound_query_gap_fill_recovers_grounding(monkeypatch):
    monkeypatch.setenv("AGENTIC_RAG_MODE", "fast")
    monkeypatch.setattr(ar, "_lowconf_rewrite_enabled", lambda: False)
    monkeypatch.setattr(ar, "_augment_with_graph", lambda q, base, result, *, tenant_id: base)

    def fake_backend(query, top_k=6, emotion="neutral", emotion_intensity=1):
        if "联保" in query:
            return [{"title": "售后服务政策", "text": "小米红米手机整机支持一年全国联保，享受三包保修服务。", "source": "warranty-service", "score": 1.0}]
        # Main compound query returns target model battery chunk + sibling model card (no 保修)
        return [
            {"title": "Note 18 Pro Max", "text": "REDMI Note 18 Pro Max 电池容量：典型值 10080mAh", "source": "xiaomi-redmi-models-last-year", "score": 1.2},
            {"title": "相邻型号", "text": "REDMI Note 18 Pro 定位中端体验", "source": "phone_models", "score": 1.1},
        ]

    monkeypatch.setattr(ar, "_backend_retrieve", fake_backend)
    r = ar.agentic_rag("红米Note 18 Pro Max的电池容量和保修政策怎么样？", tenant_id="default")
    assert r["sufficient"] is True
    assert "10080mAh" in r["context"] and "联保" in r["context"]


def test_single_object_unsupported_still_fails_closed(monkeypatch):
    """Non-compound unsupported object queries must still keep context == ''."""
    monkeypatch.setenv("AGENTIC_RAG_MODE", "fast")
    monkeypatch.setattr(ar, "_lowconf_rewrite_enabled", lambda: False)
    monkeypatch.setattr(ar, "_augment_with_graph", lambda q, base, result, *, tenant_id: base)
    monkeypatch.setattr(ar, "_backend_retrieve", lambda q, top_k=6, emotion="neutral", emotion_intensity=1: [
        {"title": "智能家居套装", "text": "支持远程监控、定时任务和智能插座。", "source": "manual", "score": 2.0}
    ])
    r = ar.agentic_rag("可以远程把空调调到26度吗？", tenant_id="default")
    assert r["sufficient"] is False and r["context"] == ""
