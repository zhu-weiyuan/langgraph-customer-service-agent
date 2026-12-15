from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "eval" / "intent_emotion_rag_ab.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("intent_emotion_rag_ab", MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _case(**overrides):
    base = {
        "id": "case-1", "query": "Redmi K80 Pro 的处理器是什么？",
        "golden_context_ids": ["product-info"], "rag_policy": "retrieve",
        "expected_intent": "consult", "expected_emotion": "neutral",
    }
    base.update(overrides)
    return base


def test_ab_keeps_baseline_raw_and_records_enhanced_rewrite():
    module = _load_module()
    case = _case(
        query="它还是连不上怎么办？",
        conversation=[{"role": "user", "content": "我的 Redmi K80 Pro 连不上 WiFi。"}],
        golden_context_ids=["troubleshooting"],
    )

    def retrieve(query, _k):
        return [{"id": "troubleshooting::1", "source": "troubleshooting.md", "title": "WiFi", "content": query}]

    report = module.run_ab([case], retriever=retrieve)
    detail = report["details"][0]
    assert detail["baseline"]["retrieval_query"] == "它还是连不上怎么办？"
    assert "Redmi K80 Pro" in detail["enhanced"]["retrieval_query"]
    assert detail["baseline"]["llm_calls"] == 0
    assert detail["enhanced"]["generation_invocations"] == 1


def test_ab_reject_route_is_visible_and_llm_not_called_offline():
    module = _load_module()
    case = _case(
        query="帮我预测明天股票涨跌", rag_policy="reject", should_refuse=True,
        expected_intent="consult", expected_emotion="neutral",
    )
    report = module.run_ab([case], retriever=lambda _query, _k: [])
    enhanced = report["details"][0]["enhanced"]
    assert enhanced["route"] == "reject"
    assert enhanced["refused"] is True
    assert report["enhanced"]["refusal_accuracy"] == 1.0
    assert report["baseline"]["llm_calls"] == 0


def test_dataset_purpose_distinguishes_v1_v2_and_balanced():
    module = _load_module()
    assert "66 条" in module.dataset_purpose(Path("golden_set_generalization_v1.jsonl"))
    assert "145 条" in module.dataset_purpose(Path("golden_set_generalization_v2.jsonl"))
    assert "86 条" in module.dataset_purpose(Path("golden_set_generalization_balanced_v1.jsonl"))


def test_with_llm_records_one_call_per_arm():
    module = _load_module()
    calls = []

    def fake_llm(query, hits, reject, skipped):
        calls.append((query, bool(hits), reject, skipped))
        return "依据知识库回答。"

    report = module.run_ab([_case()], retriever=lambda _query, _k: [], with_llm=True, llm_generator=fake_llm)
    assert len(calls) == 2
    assert report["baseline"]["llm_calls"] == 1
    assert report["enhanced"]["llm_calls"] == 1
