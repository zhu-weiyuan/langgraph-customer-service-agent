# -*- coding: utf-8 -*-
"""轻量、守卫式的 OpenTelemetry 辅助层。

设计原则：
- opentelemetry 未安装、未配置 endpoint 时全部 no-op，绝不影响启动与现有测试；
- 只提供两类原语：根 span ``conversation_turn``（一轮对话）与图节点 child span 包装；
- 请求线程里捕获的 OTel context 会传入工作线程，保证与 FastAPI 自动埋点同一条 trace。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger("agent.tracing")

_tracer: Any = None
_tried = False


def _get_tracer() -> Any:
    global _tracer, _tried
    if _tried:
        return _tracer
    _tried = True
    try:
        from opentelemetry import trace  # type: ignore

        _tracer = trace.get_tracer("agent")
    except Exception:
        logger.debug("opentelemetry unavailable; tracing disabled", exc_info=True)
        _tracer = None
    return _tracer


def get_tracer() -> Any:
    return _get_tracer()


def capture_otel_context() -> Any:
    """在当前（请求）线程捕获 OTel context，供工作线程恢复父子关系。"""
    try:
        from opentelemetry import context as otel_context  # type: ignore

        return otel_context.get_current()
    except Exception:
        return None


@contextlib.contextmanager
def conversation_turn(parent_context: Any = None, **attrs: Any) -> Iterator[None]:
    """一轮对话的根 span（conversation_turn）。

    parent_context: 请求线程捕获的 OTel context；传入后本 span 成为 FastAPI
    服务 span 的 child，保持同一条 trace。为 None 时使用当前线程 context。
    """
    tracer = _get_tracer()
    if tracer is None:
        yield
        return
    try:
        from opentelemetry import context as otel_context  # type: ignore

        ctx = parent_context if parent_context is not None else otel_context.get_current()
        with tracer.start_as_current_span("conversation_turn", context=ctx) as span:
            for k, v in attrs.items():
                if v is not None:
                    span.set_attribute(k, v)
            yield
    except Exception:
        logger.debug("conversation_turn span skipped", exc_info=True)
        yield


@contextlib.contextmanager
def trace_span(name: str, **attrs: Any) -> Iterator[None]:
    """通用子 span 上下文管理器；otel 不可用时 no-op。"""
    tracer = _get_tracer()
    if tracer is None:
        yield
        return
    try:
        with tracer.start_as_current_span(name) as span:
            for k, v in attrs.items():
                if v is not None:
                    span.set_attribute(k, v)
            yield
    except Exception:
        logger.debug("span %s skipped", name, exc_info=True)
        yield


# 节点级可安全放到 span 属性上的状态字段。
_NODE_ATTRS = ("session_id", "intent", "user_id", "tenant_id", "retry_count")


def wrap_node(name: str, func: Callable[..., Any]) -> Callable[..., Any]:
    """把图节点函数包成一个 child span，span 名即节点名。

    otel 不可用时原样返回原函数（完全 no-op）。
    """
    tracer = _get_tracer()
    if tracer is None:
        return func

    import inspect as _inspect

    def _set_attrs(span: Any, state: Any) -> None:
        if isinstance(state, dict):
            for key in _NODE_ATTRS:
                value = state.get(key)
                if value is not None:
                    span.set_attribute(key, value)

    if _inspect.iscoroutinefunction(func):
        async def _awrapped(state: Any) -> Any:
            with tracer.start_as_current_span(name) as span:
                _set_attrs(span, state)
                span.set_attribute("node.async", True)
                return await func(state)
        return _awrapped

    def _wrapped(state: Any) -> Any:
        with tracer.start_as_current_span(name) as span:
            if isinstance(state, dict):
                for key in _NODE_ATTRS:
                    value = state.get(key)
                    if value is not None:
                        span.set_attribute(key, value)
            return func(state)

    return _wrapped


__all__ = [
    "conversation_turn",
    "trace_span",
    "wrap_node",
    "capture_otel_context",
    "get_tracer",
]
