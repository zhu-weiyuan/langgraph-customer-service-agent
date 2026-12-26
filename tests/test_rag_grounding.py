from unittest.mock import patch

import pytest

from agent.agentic_rag import agentic_rag
from agent.nodes import build_reply_context
from agent.prompt_registry import PromptRegistry


@pytest.fixture
def _mem_registry():
    """In-memory PromptRegistry immune to DATABASE_URL pollution."""
    return PromptRegistry(db_path=":memory:")


def test_agentic_rag_fails_closed_when_evidence_is_insufficient():
    hit = {
        "title": "智能家居套装",
        "text": "支持远程监控和定时任务，但没有空调控制说明。",
        "score": 2.0,
        "source": "product-manual",
    }
    with patch("agent.agentic_rag._rewrite_query", return_value=["空调温度控制"]), patch(
        "agent.agentic_rag.rag_retrieve", return_value=[hit]
    ), patch(
        "agent.agentic_rag._evaluate",
        return_value={"sufficient": False, "reason": "仅有相关功能", "new_queries": []},
    ):
        result = agentic_rag("可以远程把空调调到26度吗？", max_rounds=1)

    assert result["sufficient"] is False
    assert result["context"] == ""


def test_agentic_rag_rejects_related_results_without_the_requested_object():
    hit = {
        "title": "智能家居套装",
        "text": "支持远程监控、定时任务和智能插座。",
        "score": 2.0,
        "source": "product-manual",
    }
    with patch("agent.agentic_rag._rewrite_query", return_value=["空调温度控制"]), patch(
        "agent.agentic_rag.rag_retrieve", return_value=[hit]
    ):
        result = agentic_rag("可以远程把空调调到26度吗？", max_rounds=1)

    assert result["sufficient"] is False
    assert result["context"] == ""


def test_context_requires_explicit_knowledge_evidence_when_rag_is_empty(_mem_registry):
    with patch("agent.nodes.agentic_rag", return_value={
        "context": "", "rounds": 1, "queries_tried": ["空调温度控制"], "sufficient": False,
    }):
        result = build_reply_context(
            messages=[],
            intent="consult",
            user_query="可以远程把空调调到26度吗？",
            need_rag=True,
            registry=_mem_registry,
        )

    assert "知识库证据状态" in result["system_prompt"]
    assert "不得根据常识" in result["system_prompt"]

def test_context_keeps_real_partial_evidence_but_forbids_completion(_mem_registry):
    """Partial retrieval may be shown only with an explicit anti-inference guard."""
    partial_context = "### Product manual\nThe device supports remote status viewing."
    with patch("agent.nodes.agentic_rag", return_value={
        "context": partial_context,
        "hits": [{"source": "manual", "text": "The device supports remote status viewing."}],
        "rounds": 1,
        "queries_tried": ["remote status"],
        "sufficient": False,
    }):
        result = build_reply_context(
            messages=[],
            intent="consult",
            user_query="Does the device support remote status viewing and control?",
            need_rag=True,
            registry=_mem_registry,
        )

    prompt = result["system_prompt"]
    assert "<参考资料 evidence>" in prompt
    assert partial_context in prompt
    assert "检索证据不完整" in prompt
    assert "不得补全" in prompt
    assert "当前未检索到足够的知识库证据" not in prompt

