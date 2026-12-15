from __future__ import annotations

import json

import pytest

import agent.agentic_rag as agentic_rag


@pytest.fixture(autouse=True)
def _clear_entity_rules_cache():
    """Keep per-test temporary configuration from leaking into later tests."""
    agentic_rag._load_entity_grounding_rules.cache_clear()
    yield
    agentic_rag._load_entity_grounding_rules.cache_clear()


def _hit(text: str) -> dict:
    return {"title": "产品知识", "text": text, "score": 1.0, "source": "test"}


def test_entity_grounding_rules_can_add_a_product_without_python_change(tmp_path, monkeypatch):
    rules_path = tmp_path / "rag_entity_rules.json"
    rules_path.write_text(json.dumps({
        "schema_version": 1,
        "negative_phrases": ["暂不支持"],
        "entities": [{
            "id": "barcode_scanner",
            "query_aliases": ["扫描枪", "扫码枪"],
            "evidence_aliases": ["扫描枪", "扫码枪", "条码枪"],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(agentic_rag, "_ENTITY_RULES_PATH", rules_path)

    assert agentic_rag._has_requested_entity_evidence(
        "扫码枪如何连接无线网络？", [_hit("条码枪支持连接企业无线网络。")]
    ) is True


def test_entity_grounding_rejects_local_negative_evidence_from_config(tmp_path, monkeypatch):
    rules_path = tmp_path / "rag_entity_rules.json"
    rules_path.write_text(json.dumps({
        "schema_version": 1,
        "negative_phrases": ["暂不支持"],
        "entities": [{
            "id": "barcode_scanner",
            "query_aliases": ["扫描枪"],
            "evidence_aliases": ["扫描枪", "扫码枪"],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(agentic_rag, "_ENTITY_RULES_PATH", rules_path)

    assert agentic_rag._has_requested_entity_evidence(
        "扫描枪能连接吗？", [_hit("当前版本暂不支持扫描枪连接。")]
    ) is False


def test_bad_entity_rule_file_falls_back_to_tested_defaults(tmp_path, monkeypatch):
    rules_path = tmp_path / "rag_entity_rules.json"
    rules_path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(agentic_rag, "_ENTITY_RULES_PATH", rules_path)

    assert agentic_rag._has_requested_entity_evidence(
        "空调能远程控制吗？", [_hit("空调支持远程温度控制。")]
    ) is True
