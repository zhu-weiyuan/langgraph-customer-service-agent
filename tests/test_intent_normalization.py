"""CS-03 收尾：intent 枚举白名单的节点层校验与入库防御归一化。

覆盖：
1. LLM 回显非法中文 intent（如占位符 "类型"）时，identify_intent 节点输出归一为 consult；
2. memory.normalize_intent 纯函数对非法/空/None 值回退 consult；
3. memory.save_conversation 入库前对非法 intent 做防御归一化，不依赖节点自觉。
"""
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.messages import HumanMessage

from agent import memory
from agent.nodes import _identify_intent_inner


@pytest.fixture(autouse=True)
def _force_llm_intent_backend(monkeypatch):
    """These tests mock _call_llm_json to test LLM intent normalization; isolate from local .env MacBERT."""
    monkeypatch.setenv("INTENT_CLASSIFIER_BACKEND", "llm")

def _state(text: str) -> dict:
    return {
        "messages": [HumanMessage(content=text)],
        "session_id": "intent-norm-session",
        "user_id": "tester",
    }


def test_node_llm_echoes_placeholder_intent_normalizes_to_consult():
    """LLM 原样回显 prompt 占位符 '类型'，节点白名单应归一为 consult。"""
    with mock.patch(
        "agent.nodes._call_llm_json",
        return_value={"intent": "类型", "ending": False},
    ), mock.patch(
        "agent.nodes.sentiment_analyze",
        return_value={"emotion": "neutral", "intensity": 1},
    ):
        result = _identify_intent_inner(_state("你好"))
    assert result["intent"] == "consult"
    assert result["ending"] is False


def test_node_valid_intent_passes_through():
    with mock.patch(
        "agent.nodes._call_llm_json",
        return_value={"intent": "complaint", "ending": False},
    ), mock.patch(
        "agent.nodes.sentiment_analyze",
        return_value={"emotion": "negative", "intensity": 2},
    ):
        result = _identify_intent_inner(_state("手机充不进电，要退货"))
    assert result["intent"] == "complaint"


def test_business_rule_guards_against_llm_chat_misclassification():
    """短口语业务请求（如“你给我推荐啊。”）不能被 LLM 误判为闲聊而跳过 RAG。"""
    with mock.patch(
        "agent.nodes._call_llm_json",
        return_value={"intent": "chat", "ending": False},
    ), mock.patch(
        "agent.nodes.sentiment_analyze",
        return_value={"emotion": "neutral", "intensity": 1},
    ):
        result = _identify_intent_inner(_state("你给我推荐啊。"))
    assert result["intent"] == "consult"
    assert result["intent_detail"] == "product_recommend"
    assert result["ending"] is False


def test_normalize_intent_pure_function():
    assert memory.normalize_intent("类型") == "consult"
    assert memory.normalize_intent("") == "consult"
    assert memory.normalize_intent(None) == "consult"
    assert memory.normalize_intent("产品咨询") == "consult"
    for valid in ("consult", "complaint", "chat", "ending"):
        assert memory.normalize_intent(valid) == valid


class _FakeCursor:
    """记录 execute 调用参数的假连接，仅用于捕获 INSERT 绑定参数。"""

    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        return self

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _FakeConn:
    def __init__(self):
        self.cursor = _FakeCursor()

    def __enter__(self):
        return self.cursor

    def __exit__(self, *exc):
        return False


def test_save_conversation_normalizes_invalid_intent_before_insert():
    """save_conversation 直接收到非法 intent 时，INSERT 绑定值应为 consult。"""
    fake = _FakeConn()
    with mock.patch.object(memory, "get_connection", return_value=fake):
        # _update_product_interests 在 suppress 内，内部连库失败被吞掉
        with mock.patch.object(memory, "_update_product_interests", lambda *a, **kw: None):
            memory.save_conversation(
                "defense-session", "用户消息", "回复", intent="类型"
            )
    # 第一条 INSERT 是 conversation_history，参数第 5 位（index 4）为 intent
    history_insert = fake.cursor.calls[0]
    assert "conversation_history" in history_insert[0]
    assert history_insert[1][4] == "consult"
