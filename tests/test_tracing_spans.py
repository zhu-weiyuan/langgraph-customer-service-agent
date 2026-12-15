# -*- coding: utf-8 -*-
"""agent.tracing 单测：未配置时 no-op；配置 InMemory exporter 时 span 名称/父子关系正确。"""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agent import tracing

# set_tracer_provider 每进程只能调用一次，模块级建好共享 provider/exporter。
_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))
trace.set_tracer_provider(_PROVIDER)


@pytest.fixture()
def memory_exporter(monkeypatch):
    """清空已有 span、重置 tracing 缓存，每个用例独立。"""
    _EXPORTER.clear()
    monkeypatch.setattr(tracing, "_tracer", None)
    monkeypatch.setattr(tracing, "_tried", False)
    yield _EXPORTER
    _EXPORTER.clear()
    monkeypatch.setattr(tracing, "_tracer", None)
    monkeypatch.setattr(tracing, "_tried", False)


def test_wrap_node_no_op_when_tracer_unavailable(monkeypatch):
    """tracer 为 None（未装/未配）时 wrap_node 原样返回原函数。"""
    _EXPORTER.clear()
    monkeypatch.setattr(tracing, "_tracer", None)
    monkeypatch.setattr(tracing, "_tried", True)

    def fake_node(state):
        return {"ok": True}

    wrapped = tracing.wrap_node("identify_intent", fake_node)
    assert wrapped is fake_node
    # 上下文管理器也必须安全 no-op
    with tracing.conversation_turn(session_id="x"):
        pass
    with tracing.trace_span("nested", k=1):
        pass
    # 无 exporter 记录（no-op 路径不产 span）
    assert list(_EXPORTER.get_finished_spans()) == []


def test_wrap_node_creates_child_span_under_conversation_turn(memory_exporter):
    """conversation_turn 根 span 下，节点 wrapper 产出同名 child span，属性透传。"""
    calls = []

    def fake_node(state):
        calls.append(state)
        return {"intent": "consult"}

    wrapped = tracing.wrap_node("generate_reply", fake_node)

    with tracing.conversation_turn(session_id="sess-1", user_id="u1"):
        result = wrapped({"session_id": "sess-1", "intent": "consult"})

    assert result == {"intent": "consult"}
    assert calls == [{"session_id": "sess-1", "intent": "consult"}]

    spans = memory_exporter.get_finished_spans()
    names = [s.name for s in spans]
    assert "conversation_turn" in names
    assert "generate_reply" in names

    root = next(s for s in spans if s.name == "conversation_turn")
    child = next(s for s in spans if s.name == "generate_reply")
    # 父子链接：child 的 parent span_id 等于 root 的 span_id
    assert child.parent.span_id == root.context.span_id
    # 属性透传
    assert child.attributes["session_id"] == "sess-1"
    assert root.attributes["session_id"] == "sess-1"
    assert root.attributes["user_id"] == "u1"


def test_trace_span_nesting(memory_exporter):
    """trace_span 可嵌套，内层成为外层 child。"""
    with tracing.trace_span("outer", step="a"):
        with tracing.trace_span("inner", step="b"):
            pass

    spans = memory_exporter.get_finished_spans()
    outer = next(s for s in spans if s.name == "outer")
    inner = next(s for s in spans if s.name == "inner")
    assert inner.parent.span_id == outer.context.span_id
    assert outer.attributes["step"] == "a"
    assert inner.attributes["step"] == "b"
