from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "eval" / "run_graph_rag_ab_eval.py"


def _load():
    spec = importlib.util.spec_from_file_location("graph_rag_ab", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_graph_ab_reports_real_increment_and_traceability():
    module = _load()
    cases = [{"id": "q1", "query": "空调支持什么", "golden_context_ids": ["manual"]}]
    def plain(_query, _k):
        return [{"id": "plain", "source": "faq", "text": "无关"}]
    def graph(_query, _k):
        return [{
        "id": "graph", "source": "manual", "text": "空调支持远程控制",
        "graph_evidence": {"relation_id": "rel-1"},
    }]
    report = module.run_ab(cases, retrieve=plain, graph_expand=graph, k=3)
    assert report["plain"]["hit_rate_at_3"] == 0.0
    assert report["graph"]["hit_rate_at_3"] == 1.0
    assert report["graph_added_chunks"] == 1
    assert report["graph_citation_traceability"] == 1.0


def test_graph_ab_deduplicates_existing_evidence_chunk():
    module = _load()
    cases = [{"id": "q1", "query": "空调", "golden_context_ids": ["manual"]}]
    hit = {"id": "c1", "source": "manual", "text": "空调说明"}
    report = module.run_ab(
        cases,
        retrieve=lambda _query, _k: [hit],
        graph_expand=lambda _query, _k: [{**hit, "graph_evidence": {"relation_id": "rel-1"}}],
        k=3,
    )
    assert report["graph_added_chunks"] == 0
    assert report["graph"]["recall_at_3"] == 1.0
