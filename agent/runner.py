"""Async execution boundary for the customer-service LangGraph runtime.

This module lazily initializes the PostgreSQL-backed graph/checkpointer, runs
synchronous graph invocations outside the asyncio event loop, and forwards true
LLM streaming deltas through an async iterator.

Synchronous graph work uses a small dedicated executor plus a bounded admission
slot. A request timeout does not pretend to kill a running graph thread: the
slot remains occupied until the underlying invocation really finishes, which
prevents timed-out work from exhausting the default asyncio executor.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

try:
    from .tracing import (
        capture_otel_context,
        conversation_turn,
    )
except Exception:  # pragma: no cover - tracing helpers are no-op on failure
    conversation_turn = None

    def capture_otel_context(*args, **kwargs):  # type: ignore
        return None

try:
    from .token_estimator import estimate_messages_tokens, estimate_tokens
except Exception:  # pragma: no cover
    def estimate_tokens(text: str) -> int:
        return max(1, len(str(text or "")) // 4)

    def estimate_messages_tokens(messages) -> int:
        return sum(estimate_tokens(m.get("content", "") if isinstance(m, dict) else getattr(m, "content", "")) for m in (messages or []))

try:
    from .metrics import record_llm_request, record_llm_tokens
except Exception:  # pragma: no cover
    def record_llm_request(*args, **kwargs):
        return None

    def record_llm_tokens(*args, **kwargs):
        return None

try:
    from .llm_gateway import reset_gateway_context, set_gateway_context
except Exception:  # pragma: no cover
    def set_gateway_context(**values):
        return None

    def reset_gateway_context(token):
        return None

logger = logging.getLogger("agent.runner")


def _llm_model_name() -> str:
    return (os.getenv("OPENAI_MODEL") or os.getenv("LLM_MODEL") or
            os.getenv("MODEL_NAME") or "openai-compatible").strip()


def _safe_trace_call(trace_session: Any, method: str, *args, **kwargs) -> None:
    if trace_session is None:
        return
    try:
        getattr(trace_session, method)(*args, **kwargs)
    except Exception:
        logger.debug("trace.%s failed", method, exc_info=True)


def _record_trace_telemetry(trace_session: Any, item: dict[str, Any]) -> None:
    """Consume internal node telemetry frames and store them in TraceSession."""
    if trace_session is None:
        return
    kind = str(item.get("telemetry") or "")
    payload = {k: v for k, v in item.items() if k != "telemetry"}
    duration_ms = float(item.get("duration_ms") or 0.0)
    _safe_trace_call(trace_session, "add_event", f"{kind}_telemetry", payload,
                     duration_ms=duration_ms)
    if kind == "retrieval":
        hits = item.get("hits") or []
        chunks = [h.get("text") or h.get("content") or h.get("title") or ""
                  for h in hits if isinstance(h, dict)]
        scores = [h.get("score") for h in hits if isinstance(h, dict)]
        sources = [h.get("source") or h.get("title") or ""
                   for h in hits if isinstance(h, dict)]
        _safe_trace_call(trace_session, "record_retrieval",
                         query=str(item.get("query") or ""),
                         chunks=chunks, scores=scores, sources=sources)
        if duration_ms:
            _safe_trace_call(trace_session, "record_latency", retrieval_ms=duration_ms)
    elif kind == "memory":
        normalized = []
        for h in (item.get("hits") or []):
            if isinstance(h, dict):
                d = dict(h)
                d.setdefault("confidence", d.get("relevance", d.get("score")))
                normalized.append(d)
        _safe_trace_call(trace_session, "record_memory", normalized)
    elif kind == "prompt":
        prompt_version = str(item.get("prompt_version") or "")
        if ":" in prompt_version:
            template_name, version = prompt_version.split(":", 1)
        else:
            template_name, version = "system", prompt_version
        _safe_trace_call(trace_session, "record_prompt",
                         template_name=template_name, version=version,
                         variables={"token_budget": item.get("token_budget"),
                                    "source_counts": item.get("source_counts")},
                         rendered_messages=[])

DEFAULT_GRAPH_TIMEOUT = 120
DEFAULT_SYNC_GRAPH_MAX_WORKERS = 8
DEFAULT_SYNC_GRAPH_QUEUE_WAIT_SECONDS = 10.0


class _AsyncStreamQueueAdapter:
    """Adapt nodes' put_nowait(dict) calls to runner's (kind, payload) queue."""

    def __init__(self, async_queue: asyncio.Queue):
        self._queue = async_queue

    def put_nowait(self, event: Any) -> None:
        self._queue.put_nowait(("item", dict(event)))


class GraphCapacityExceeded(RuntimeError):
    """The bounded synchronous graph executor could not admit a request in time."""


# Module-level graph singletons. The native async graph is preferred; the
# synchronous graph remains available as an explicit rollback path.
_graph: Any = None
_checkpointer_cm: Any = None
_async_graph: Any = None
_async_checkpointer_cm: Any = None
_async_pool: Any = None
_async_init_lock: asyncio.Lock | None = None

# The production graph currently exposes a synchronous ``invoke`` API because
# its PostgreSQL checkpointer is synchronous. Keep those potentially long-lived
# calls separate from asyncio's default executor: the default executor is also
# used by short request plumbing such as queue reads and database adapters.
_sync_graph_executor: ThreadPoolExecutor | None = None
_sync_graph_slots: threading.BoundedSemaphore | None = None
_sync_graph_executor_lock = threading.Lock()


def sync_graph_max_workers() -> int:
    """Return the bounded synchronous graph worker count (default: 8)."""
    raw = os.getenv("SYNC_GRAPH_MAX_WORKERS", str(DEFAULT_SYNC_GRAPH_MAX_WORKERS))
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        logger.warning("invalid SYNC_GRAPH_MAX_WORKERS=%r; using %s", raw,
                       DEFAULT_SYNC_GRAPH_MAX_WORKERS)
        return DEFAULT_SYNC_GRAPH_MAX_WORKERS


def sync_graph_queue_wait_seconds() -> float:
    """Return how long a request may wait for a real graph-worker slot."""
    raw = os.getenv("SYNC_GRAPH_QUEUE_WAIT_SECONDS",
                    str(DEFAULT_SYNC_GRAPH_QUEUE_WAIT_SECONDS))
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        logger.warning("invalid SYNC_GRAPH_QUEUE_WAIT_SECONDS=%r; using %s", raw,
                       DEFAULT_SYNC_GRAPH_QUEUE_WAIT_SECONDS)
        return DEFAULT_SYNC_GRAPH_QUEUE_WAIT_SECONDS


def _get_sync_graph_runtime() -> tuple[ThreadPoolExecutor, threading.BoundedSemaphore]:
    """Lazily create the dedicated executor and its matching admission slots."""
    global _sync_graph_executor, _sync_graph_slots
    with _sync_graph_executor_lock:
        if _sync_graph_executor is None or _sync_graph_slots is None:
            workers = sync_graph_max_workers()
            _sync_graph_executor = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="customer-graph")
            _sync_graph_slots = threading.BoundedSemaphore(workers)
            logger.info("sync graph executor initialized: workers=%s", workers)
        return _sync_graph_executor, _sync_graph_slots


async def _submit_sync_graph(loop: asyncio.AbstractEventLoop, work) -> asyncio.Future:
    """Submit sync graph work only after acquiring a bounded, durable slot.

    The slot is released in the worker's ``finally`` block, not when the HTTP
    request stops awaiting the future. Therefore a timed-out synchronous graph
    cannot silently free capacity while it is still using a thread/connection.
    """
    executor, slots = _get_sync_graph_runtime()
    deadline = time.monotonic() + sync_graph_queue_wait_seconds()
    while not slots.acquire(blocking=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GraphCapacityExceeded(
                "synchronous graph workers are busy; retry after current work completes")
        await asyncio.sleep(min(0.05, remaining))

    def _run_and_release():
        try:
            return work()
        finally:
            slots.release()

    try:
        return loop.run_in_executor(executor, _run_and_release)
    except BaseException:
        # ``run_in_executor`` can fail during process shutdown before the work
        # starts; compensate for the admission acquisition in that edge case.
        slots.release()
        raise


def _shutdown_sync_graph_executor() -> None:
    """Stop accepting new sync graph work without claiming to kill running work."""
    global _sync_graph_executor, _sync_graph_slots
    with _sync_graph_executor_lock:
        executor = _sync_graph_executor
        _sync_graph_executor = None
        _sync_graph_slots = None
    if executor is not None:
        try:
            executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:  # pragma: no cover - Python < 3.9 compatibility
            executor.shutdown(wait=False)
        logger.info("sync graph executor shut down (running workers may drain in background)")


def graph_timeout_seconds() -> float:
    """Request-level timeout (env GRAPH_TIMEOUT_SECONDS, default 120s)."""
    try:
        return float(os.getenv("GRAPH_TIMEOUT_SECONDS", str(DEFAULT_GRAPH_TIMEOUT)))
    except ValueError:
        return DEFAULT_GRAPH_TIMEOUT


def build_initial_state(
    session_id: str,
    user_message: str,
    prev_values: dict[str, Any] | None = None,
    trace_session: Any = None,
    idempotency_key: str | None = None,
    user_id: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Assemble langgraph initial state.

    Parameters
    ----------
    prev_values : dict or None
        Checkpoint values from the last message (not including the latest human message).

    Returns
    -------
    State dict with messages / replies / intent / emotion / ending keys.
    """
    previous = prev_values or {}
    if previous.get("messages"):
        history = list(previous["messages"])
    else:
        history = []
    try:
        retry_count = int(previous.get("retry_count", 0) or 0)
    except (TypeError, ValueError):
        retry_count = 0
    emotion = previous.get("emotion") or "neutral"
    try:
        emotion_intensity = int(previous.get("emotion_intensity", 1) or 1)
    except (TypeError, ValueError):
        emotion_intensity = 1
    state: dict[str, Any] = {
        "messages": history + [HumanMessage(content=user_message)],
        "replies": [],
        "intent": "chat",
        "intent_detail": previous.get("intent_detail") or "consult",
        "slots": dict(previous.get("slots") or {}),
        "command_plan": dict(previous.get("command_plan") or {}),
        "multi_agent_plan": dict(previous.get("multi_agent_plan") or {}),
        "graph_entities": list(previous.get("graph_entities") or []),
        "graph_hits": int(previous.get("graph_hits", 0) or 0),
        "graph_used": bool(previous.get("graph_used", False)),
        "graph_supervision": list(previous.get("graph_supervision") or []),
        "emotion": emotion,
        "emotion_intensity": emotion_intensity,
        "ending": False,
        "satisfaction": previous.get("satisfaction"),
        "retry_count": retry_count,
        "escalate": bool(previous.get("escalate", False)),
        "memory_consolidated": bool(previous.get("memory_consolidated", False)),
        "human_input": user_message,
    "session_id": session_id,
    }
    # Note: do not put trace_session into graph state
    # checkpointer serialization will fail (TraceSession not msgpack-serializable)
    if idempotency_key is not None:
        state["idempotency_key"] = idempotency_key
    if user_id:
        state["user_id"] = user_id
    if tenant_id:
        state["tenant_id"] = tenant_id
    if trace_session is not None:
        # Keep only the serializable correlation id, never the TraceSession
        # object itself.
        state["request_id"] = getattr(trace_session, "request_id", "") or ""
    return state


def chunk_text(text: str, size: int = 3) -> list:
    """Split text into fixed-length chunks (text guard for streaming fallback)."""
    if not text:
        return []
    return [text[i:i + size] for i in range(0, len(text), size)]


def coalesce_stream_tokens(token_iter, *, max_chars: int = 24,
                           max_delay_s: float = 0.12):
    """Group tiny provider deltas without waiting for completion.

    Some OpenAI-compatible backends emit one character at a time. Forwarding
    each tiny delta to Vue can cause hundreds of reactive DOM updates per
    answer. This still streams while the model is generating: a chunk is flushed
    as soon as it is large enough or has waited ~120ms.
    """
    buf = ""
    last_flush = time.monotonic()
    for token in token_iter:
        if not token:
            continue
        buf += str(token)
        now = time.monotonic()
        if len(buf) >= max_chars or (now - last_flush) >= max_delay_s:
            yield buf
            buf = ""
            last_flush = now
    if buf:
        yield buf


def classify_message(text: str) -> str:
    """Classify a user-facing message for the lightweight stream fallback."""
    text = str(text or "")
    if any(w in text for w in ("\u6ee1\u610f", "\u6eff\u610f", "satisfied", "happy with")):
        return "satisfaction"
    if any(w in text for w in ("\u518d\u89c1", "\u518d\u898b", "\u62dc\u62dc", "goodbye", "bye")):
        return "closing"
    if any(w in text for w in ("escalate", "\u8f6c\u4eba\u5de5", "\u8f49\u4eba\u5de5", "Ticket", "switch")):
        return "escalated"
    return "reply"


def _message_content(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("content") or value.get("text") or "")
    return str(getattr(value, "content", value) or "")


def _is_ai_message(value: Any) -> bool:
    if isinstance(value, AIMessage):
        return True
    if isinstance(value, dict):
        role = str(value.get("role") or value.get("type") or "").lower()
        return role in {"assistant", "ai", "reply"}
    return str(getattr(value, "type", "")).lower() in {"ai", "assistant"}


def parse_result(values: dict[str, Any], existing_count: int,
                 session_id: str,
                 interrupted: bool | None = None,
                 user_message: str = "") -> dict[str, Any]:
    """Interpret the final graph result and return the HTTP/SSE contract."""
    values = values or {}
    messages = list(values.get("messages", []) or [])
    try:
        start = max(0, int(existing_count or 0))
    except (TypeError, ValueError):
        start = 0

    new_replies = []
    for msg in messages[start:]:
        if _is_ai_message(msg):
            content = _message_content(msg)
            if content:
                new_replies.append({"type": "reply", "content": content})

    raw_replies = values.get("replies", []) or []
    if not new_replies:
        for reply in raw_replies:
            content = _message_content(reply)
            if content:
                new_replies.append({"type": "reply", "content": content})

    reply_text = new_replies[-1]["content"] if new_replies else ""
    if not reply_text:
        for msg in reversed(messages):
            if _is_ai_message(msg):
                reply_text = _message_content(msg)
                break
    if not reply_text:
        reply_text = str(values.get("bot_reply") or "")

    intent = values.get("intent") or ""
    intent_detail = values.get("intent_detail") or intent
    slots = values.get("slots") if isinstance(values.get("slots"), dict) else {}
    command_plan = (values.get("command_plan")
                    if isinstance(values.get("command_plan"), dict) else {})
    emotion = values.get("emotion") or ""
    emotion_intensity = values.get("emotion_intensity", 1) or 1
    try:
        emotion_intensity = int(emotion_intensity)
    except (TypeError, ValueError):
        emotion_intensity = 1

    has_interrupt = bool(
        interrupted
        or values.get("_interrupt_")
        or values.get("__interrupt__")
        or values.get("escalate")
    )
    return {
        "reply": reply_text,
        "replies": new_replies,
        "intent": intent,
        "intent_detail": intent_detail,
        "slots": slots,
        "command_plan": command_plan,
        "emotion": emotion,
        "emotion_intensity": emotion_intensity,
        "reply_type": "escalated" if has_interrupt else "reply",
        "interrupted": has_interrupt,
        "retry_count": int(values.get("retry_count", 0) or 0),
        "ending": bool(values.get("ending", False)),
        "escalate": bool(values.get("escalate", False)) or has_interrupt,
        "next_action": "Escalated" if has_interrupt else "Active",
        "session_id": session_id,
        # 推荐系统上下文
        "user_message": user_message,
        "assistant_reply": reply_text,
        "rag_results": values.get("rag_results"),
        "rag_round": int(values.get("rag_round", 0) or 0),
        "graph_entities": values.get("graph_entities"),
        "graph_hits": int(values.get("graph_hits", 0) or 0),
        "graph_used": bool(values.get("graph_used")),
        "graph_supervision": list(values.get("graph_supervision") or []),
        "suggestions": values.get("suggestions"),
    }


def _existing_message_count_sync(graph: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Read checkpoint state synchronously; returns {'count': int, 'values': dict}."""
    try:
        snapshot = graph.get_state(config)
    except Exception:
        return {"count": 0, "values": {}}
    values = getattr(snapshot, "values", None) or {}
    return {"count": len(values.get("messages", []) or []), "values": values}


async def _existing_message_count(graph: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Read a checkpoint from either an async or sync graph implementation."""
    aget_state = getattr(graph, "aget_state", None)
    if callable(aget_state):
        try:
            snapshot = aget_state(config)
            if inspect.isawaitable(snapshot):
                snapshot = await snapshot
            values = getattr(snapshot, "values", None) or {}
            return {"count": len(values.get("messages", []) or []),
                    "values": values}
        except Exception:
            # A test double or an older graph may expose a broken async method;
            # retain the sync fallback rather than losing conversation context.
            pass
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, _existing_message_count_sync, graph, config)


async def run(session_id: str, user_message: str, *,
              trace_session: Any = None,
              idempotency_key: str | None = None,
              timeout: float | None = None,
              graph: Any = None,
              user_id: str | None = None,
              tenant_id: str | None = None) -> dict[str, Any]:
    """Execute one round of conversation with sync and async graph support."""
    graph = graph or await _get_active_graph()
    config = {"configurable": {"thread_id": session_id}}
    snap = await _existing_message_count(graph, config)
    state = build_initial_state(session_id, user_message,
                                prev_values=snap["values"],
                                trace_session=trace_session,
                                idempotency_key=idempotency_key,
                                user_id=user_id,
                                tenant_id=tenant_id)

    t0 = time.time()
    if trace_session is not None:
        trace_session.add_event("graph_execution", {"status": "started"})

    effective_timeout = timeout if timeout is not None else graph_timeout_seconds()
    loop = asyncio.get_running_loop()
    has_sync_invoke = callable(getattr(graph, "invoke", None))
    has_async_invoke = callable(getattr(graph, "ainvoke", None))

    # 捕获请求线程的 OTel context，供工作线程恢复 trace 父子关系。
    _otel_ctx = capture_otel_context() if capture_otel_context else None
    _span_attrs = {
        "session_id": session_id,
        "user_id": user_id,
        "tenant_id": tenant_id or "default",
        "request_id": getattr(trace_session, "request_id", "") or "",
        "user_message": user_message,
    }

    async def _invoke_async() -> Any:
        token = set_gateway_context(tenant_id=tenant_id or "default", user_id=user_id,
                                    trace_id=getattr(trace_session, "request_id", "") or "",
                                    idempotency_key=idempotency_key, trace_session=trace_session,
                                    scene="chat")
        try:
            turn = conversation_turn(_otel_ctx, **_span_attrs) if conversation_turn else None
            if turn is not None:
                turn.__enter__()
            result = graph.ainvoke(state, config=config)
            return await result if inspect.isawaitable(result) else result
        finally:
            if turn is not None:
                turn.__exit__(None, None, None)
            reset_gateway_context(token)

    def _invoke_sync() -> Any:
        token = set_gateway_context(tenant_id=tenant_id or "default", user_id=user_id,
                                    trace_id=getattr(trace_session, "request_id", "") or "",
                                    idempotency_key=idempotency_key, trace_session=trace_session,
                                    scene="chat")
        try:
            turn = conversation_turn(_otel_ctx, **_span_attrs) if conversation_turn else None
            if turn is not None:
                turn.__enter__()
            return graph.invoke(state, config=config)
        finally:
            if turn is not None:
                turn.__exit__(None, None, None)
            reset_gateway_context(token)

    from .graph import is_async_graph
    prefer_async = has_async_invoke and (
        not has_sync_invoke or is_async_graph(graph)
    )
    if prefer_async:
        result_values = await asyncio.wait_for(_invoke_async(), timeout=effective_timeout)
    else:
        # Production currently uses the synchronous Postgres-backed graph. Keep
        # it off the event loop while still accepting async-only test doubles.
        result_future = await _submit_sync_graph(loop, _invoke_sync)
        result_values = await asyncio.wait_for(
            asyncio.shield(result_future), timeout=effective_timeout)

    if not isinstance(result_values, dict):
        result_values = {}

    parsed = parse_result(result_values, snap["count"], session_id, user_message=user_message)
    if trace_session is not None:
        duration = (time.time() - t0) * 1000
        trace_session.add_event("graph_execution", {
            "status": "completed",
            "interrupted": parsed["interrupted"],
            "duration_ms": round(duration, 2),
        }, duration_ms=duration)
        _safe_trace_call(trace_session, "record_result", parsed.get("reply", ""), parsed)
        model = _llm_model_name()
        in_tok = estimate_tokens(user_message or "")
        out_tok = estimate_tokens(parsed.get("reply", ""))
        _safe_trace_call(trace_session, "record_model",
                         provider=os.getenv("LLM_PROVIDER", "openai-compatible"),
                         model=model, params={"stream": False},
                         in_tok=in_tok, out_tok=out_tok, finish="stop",
                         stage="generate")
        _safe_trace_call(trace_session, "record_latency", total_ms=duration)
        with __import__('contextlib').suppress(Exception):
            record_llm_request(model, "success")
            record_llm_tokens(model, "chat", "input", in_tok)
            record_llm_tokens(model, "chat", "output", out_tok)
    return parsed


async def run_stream(session_id: str, user_message: str, *,
                     trace_session: Any = None,
                     idempotency_key: str | None = None,
                     timeout: float | None = None,
                     graph: Any = None,
                     user_id: str | None = None,
                     tenant_id: str | None = None) -> AsyncIterator[dict[str, Any]]:
    """Stream progress/tokens from sync production graphs or async graph doubles."""
    request_t0 = time.monotonic()
    current_stage = {"name": None, "at": request_t0}
    got_first_token = False
    first_token_ms: float | None = None
    streamed_any = False
    streamed_text = ""
    output_chars = 0

    def _mark_progress(stage: str) -> None:
        now = time.monotonic()
        previous = current_stage.get("name")
        previous_at = float(current_stage.get("at") or request_t0)
        if previous == stage:
            return
        if previous:
            elapsed = (now - previous_at) * 1000
            _safe_trace_call(trace_session, "add_event", "stage_timing",
                             {"stage": previous, "next_stage": stage,
                              "duration_ms": round(elapsed, 2)},
                             duration_ms=elapsed)
        _safe_trace_call(trace_session, "add_event", "stage_progress",
                         {"stage": stage,
                          "elapsed_ms": round((now - request_t0) * 1000, 2)})
        current_stage["name"] = stage
        current_stage["at"] = now

    def _first_token_if_needed() -> None:
        nonlocal got_first_token, first_token_ms
        if got_first_token:
            return
        got_first_token = True
        first_token_ms = (time.monotonic() - request_t0) * 1000
        _safe_trace_call(trace_session, "add_event", "first_token",
                         {"ttft_ms": round(first_token_ms, 2)})
        _safe_trace_call(trace_session, "record_latency",
                         model_ttft_ms=first_token_ms)

    def _emit_token(text: Any) -> dict[str, Any] | None:
        nonlocal streamed_any, streamed_text, output_chars
        text = str(text or "")
        if not text:
            return None
        _first_token_if_needed()
        streamed_any = True
        streamed_text += text
        output_chars += len(text)
        return {"token": text}

    _mark_progress("analyzing")
    yield {"progress": "analyzing"}

    graph = graph or await _get_active_graph()
    config = {"configurable": {"thread_id": session_id}}
    snap = await _existing_message_count(graph, config)
    state = build_initial_state(session_id, user_message,
                                prev_values=snap["values"],
                                trace_session=trace_session,
                                idempotency_key=idempotency_key,
                                user_id=user_id,
                                tenant_id=tenant_id)
    deadline = time.monotonic() + (timeout if timeout is not None else graph_timeout_seconds())

    if trace_session is not None:
        trace_session.add_event("graph_execution",
                                {"status": "started", "stream": True})

    # 捕获请求线程的 OTel context，供工作线程恢复 trace 父子关系。
    _otel_ctx = capture_otel_context() if capture_otel_context else None
    _span_attrs = {
        "session_id": session_id,
        "user_id": user_id,
        "tenant_id": tenant_id or "default",
        "request_id": getattr(trace_session, "request_id", "") or "",
        "user_message": user_message,
        "stream": True,
    }

    result_values: dict[str, Any] = {}
    interrupted = False
    astream = getattr(graph, "astream", None)
    from .graph import is_async_graph
    use_async_stream = callable(astream) and (
        not callable(getattr(graph, "invoke", None)) or is_async_graph(graph)
    )

    if use_async_stream:
        # Async graphs are consumed through a small queue so the request
        # timeout covers the whole stream and cancellation propagates to
        # in-flight async LLM/tool calls.
        async_queue: asyncio.Queue = asyncio.Queue()

        async def _produce(mode: Any) -> None:
            from . import nodes as _nodes
            token = set_gateway_context(tenant_id=tenant_id or "default", user_id=user_id,
                                        trace_id=getattr(trace_session, "request_id", "") or "",
                                        idempotency_key=idempotency_key, trace_session=trace_session,
                                        scene="chat")
            stream_ctx_token = _nodes._stream_queue_var.set(
                _AsyncStreamQueueAdapter(async_queue))
            turn = conversation_turn(_otel_ctx, **_span_attrs) if conversation_turn else None
            if turn is not None:
                turn.__enter__()
            try:
                stream = astream(state, config=config, stream_mode=mode)
                if inspect.isawaitable(stream):
                    stream = await stream
                async for raw in stream:
                    await async_queue.put(("item", raw))
                await async_queue.put(("done", None))
            except BaseException as exc:
                await async_queue.put(("error", exc))
            finally:
                _nodes._stream_queue_var.reset(stream_ctx_token)
                if turn is not None:
                    turn.__exit__(None, None, None)
                reset_gateway_context(token)

        stream_task: asyncio.Task | None = None
        try:
            try:
                # Prefer token/message deltas plus state updates.
                stream_task = asyncio.create_task(_produce(["messages", "updates"]))
                kind, payload = await asyncio.wait_for(async_queue.get(),
                                                        timeout=max(0.01, deadline - time.monotonic()))
                if kind == "error" and isinstance(payload, TypeError):
                    stream_task.cancel()
                    with __import__('contextlib').suppress(asyncio.CancelledError):
                        await stream_task
                    async_queue = asyncio.Queue()
                    stream_task = asyncio.create_task(_produce("updates"))
                    kind, payload = await asyncio.wait_for(async_queue.get(),
                                                            timeout=max(0.01, deadline - time.monotonic()))
                # Process the first item below, then continue normally.
                pending = (kind, payload)
            except TimeoutError:
                raise

            while True:
                kind, raw = pending
                if kind == "error":
                    raise raw
                if kind == "done":
                    break
                if isinstance(raw, tuple) and len(raw) == 2 and raw[0] in {"messages", "updates"}:
                    mode, payload = raw
                    if mode == "messages":
                        # Nodes publish true provider deltas through the stream
                        # queue adapter.  LangGraph's "messages" mode also emits
                        # the completed AIMessage at node end; skip only that
                        # duplicate, while preserving distinct message chunks
                        # from graphs that rely on messages-mode streaming.
                        chunk = payload[0] if isinstance(payload, tuple) and payload else payload
                        message_text = str(_message_content(chunk) or "")
                        is_duplicate_final = bool(
                            message_text and streamed_text
                            and message_text.strip() == streamed_text.strip()
                        )
                        if message_text and not is_duplicate_final:
                            was_first = not got_first_token
                            token_frame = _emit_token(message_text)
                            if was_first and token_frame:
                                yield {"progress": "first_token",
                                       "ttft_ms": round(first_token_ms or 0, 2)}
                            if token_frame:
                                yield token_frame
                    else:
                        update = payload if isinstance(payload, dict) else {}
                        for node, delta in update.items():
                            node_name = str(node)
                            if node_name in {"__interrupt__", "_interrupt_"}:
                                interrupted = True
                                continue
                            if isinstance(delta, dict):
                                _mark_progress(node_name)
                                yield {"progress": node_name}
                                result_values.update(delta)
                            else:
                                result_values[node_name] = delta
                                _mark_progress(node_name)
                                yield {"progress": node_name}
                elif isinstance(raw, dict):
                    if raw.get("telemetry"):
                        _record_trace_telemetry(trace_session, raw)
                    elif raw.get("progress"):
                        _mark_progress(str(raw["progress"]))
                        yield raw
                    elif raw.get("token"):
                        was_first = not got_first_token
                        token_frame = _emit_token(raw["token"])
                        if was_first:
                            yield {"progress": "first_token",
                                   "ttft_ms": round(first_token_ms or 0, 2)}
                        if token_frame:
                            yield token_frame
                    else:
                        for node, delta in raw.items():
                            if str(node) in {"__interrupt__", "_interrupt_"}:
                                interrupted = True
                                continue
                            if isinstance(delta, dict):
                                _mark_progress(str(node))
                                yield {"progress": str(node)}
                                result_values.update(delta)
                            else:
                                result_values[str(node)] = delta
                                _mark_progress(str(node))
                                yield {"progress": str(node)}
                else:
                    was_first = not got_first_token
                    token_frame = _emit_token(raw)
                    if was_first:
                        yield {"progress": "first_token",
                               "ttft_ms": round(first_token_ms or 0, 2)}
                    if token_frame:
                        yield token_frame

                if kind == "done":
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                pending = await asyncio.wait_for(async_queue.get(), timeout=remaining)

            # Older update-only graphs expose only the completed node output.
            # Keep the HTTP contract streaming-shaped while making the fallback
            # visible to the client instead of waiting silently.
            if not streamed_any and result_values.get("bot_reply"):
                for part in chunk_text(str(result_values["bot_reply"])):
                    was_first = not got_first_token
                    token_frame = _emit_token(part)
                    if was_first:
                        yield {"progress": "first_token",
                               "ttft_ms": round(first_token_ms or 0, 2)}
                    if token_frame:
                        yield token_frame
                    await asyncio.sleep(0)
        finally:
            if stream_task is not None and not stream_task.done():
                stream_task.cancel()
                with __import__('contextlib').suppress(asyncio.CancelledError):
                    await stream_task
    else:
        # Production path: synchronous Postgres-backed graph.invoke() runs in a
        # worker thread, while nodes publish true provider deltas to this queue.
        import queue as queue_mod

        from . import nodes as _nodes
        sync_q: queue_mod.Queue = queue_mod.Queue()
        sentinel = object()
        exc_info: list = []

        def _run_in_thread() -> dict[str, Any]:
            _nodes._stream_queue_local.queue = sync_q
            token = set_gateway_context(tenant_id=tenant_id or "default", user_id=user_id,
                                        trace_id=getattr(trace_session, "request_id", "") or "",
                                        idempotency_key=idempotency_key, trace_session=trace_session,
                                        scene="chat")
            turn = conversation_turn(_otel_ctx, **_span_attrs) if conversation_turn else None
            if turn is not None:
                turn.__enter__()
            try:
                return graph.invoke(state, config=config)
            except BaseException as exc:
                exc_info.append(exc)
                raise
            finally:
                if turn is not None:
                    turn.__exit__(None, None, None)
                reset_gateway_context(token)
                with __import__('contextlib').suppress(AttributeError):
                    del _nodes._stream_queue_local.queue
                sync_q.put(sentinel)

        loop = asyncio.get_running_loop()
        result_future = await _submit_sync_graph(loop, _run_in_thread)
        background_result_reported = False

        def _report_background_result(completed: asyncio.Future) -> None:
            try:
                completed.result()
            except asyncio.CancelledError:
                logger.warning("graph worker was cancelled after stream timeout: session=%s", session_id)
            except Exception:
                logger.warning(
                    "graph worker finished after stream timeout with an error: session=%s",
                    session_id, exc_info=True,
                )
            else:
                logger.warning(
                    "graph worker finished after stream timeout; its late result was not sent: session=%s",
                    session_id,
                )

        def _observe_background_worker() -> None:
            nonlocal background_result_reported
            if not background_result_reported:
                background_result_reported = True
                result_future.add_done_callback(_report_background_result)

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # Cancelling the asyncio Future cannot stop an already-running
                    # synchronous graph.invoke() thread. Keep observing it instead
                    # of claiming cancellation succeeded, and return the timeout to
                    # the caller while concurrency/rate limits protect the service.
                    _observe_background_worker()
                    logger.warning(
                        "graph stream timed out; synchronous worker may continue in background: session=%s",
                        session_id,
                    )
                    raise TimeoutError()
                try:
                    item = await asyncio.wait_for(
                        loop.run_in_executor(None, sync_q.get, True, min(0.05, remaining)),
                        timeout=min(0.1, remaining))
                except (TimeoutError, queue_mod.Empty):
                    if result_future.done():
                        break
                    continue
                if item is sentinel:
                    break
                if isinstance(item, dict):
                    if item.get("telemetry"):
                        _record_trace_telemetry(trace_session, item)
                        continue
                    if item.get("progress"):
                        _mark_progress(str(item["progress"]))
                    if item.get("token"):
                        was_first = not got_first_token
                        token_frame = _emit_token(item["token"])
                        if was_first:
                            yield {"progress": "first_token",
                                   "ttft_ms": round(first_token_ms or 0, 2)}
                        if token_frame:
                            yield token_frame
                    elif item.get("progress"):
                        yield item
                    else:
                        yield item
                else:
                    was_first = not got_first_token
                    token_frame = _emit_token(item)
                    if was_first:
                        yield {"progress": "first_token",
                               "ttft_ms": round(first_token_ms or 0, 2)}
                    if token_frame:
                        yield token_frame
            if exc_info:
                raise exc_info[0]
            remaining = deadline - time.monotonic()
            result_values = await asyncio.wait_for(
                asyncio.shield(result_future), timeout=max(0.01, remaining))
        finally:
            if not result_future.done():
                _observe_background_worker()

    if not isinstance(result_values, dict):
        result_values = {}
    if interrupted:
        result_values["__interrupt__"] = True

    parsed = parse_result(result_values, snap["count"], session_id,
                          interrupted=interrupted, user_message=user_message)
    total_ms = (time.monotonic() - request_t0) * 1000
    if trace_session is not None:
        _mark_progress("done")
        _safe_trace_call(trace_session, "add_event", "stream_summary",
                         {"streamed_any": streamed_any,
                          "first_token_ms": (None if first_token_ms is None else round(first_token_ms, 2)),
                          "output_chars": output_chars,
                          "duration_ms": round(total_ms, 2)},
                         duration_ms=total_ms)
        _safe_trace_call(trace_session, "record_result", parsed.get("reply", ""), parsed)
        model = _llm_model_name()
        in_tok = estimate_tokens(user_message or "")
        out_tok = estimate_tokens(parsed.get("reply", ""))
        _safe_trace_call(trace_session, "record_model",
                         provider=os.getenv("LLM_PROVIDER", "openai-compatible"),
                         model=model, params={"stream": True},
                         in_tok=in_tok, out_tok=out_tok, finish="stop",
                         ttft_ms=first_token_ms, stage="generate")
        _safe_trace_call(trace_session, "record_latency", total_ms=total_ms)
        with __import__('contextlib').suppress(Exception):
            record_llm_request(model, "success")
            record_llm_tokens(model, "chat", "input", in_tok)
            record_llm_tokens(model, "chat", "output", out_tok)
    yield {
        "done": True,
        "session_id": session_id,
        "reply": parsed.get("reply", ""),
        "intent": parsed["intent"],
        "intent_detail": parsed.get("intent_detail", parsed["intent"]),
        "slots": parsed.get("slots", {}),
        "command_plan": parsed.get("command_plan", {}),
        "emotion": parsed["emotion"],
        "emotion_intensity": parsed["emotion_intensity"],
        "reply_type": "escalated" if interrupted else parsed["reply_type"],
        "interrupted": bool(interrupted or parsed["interrupted"]),
        "ending": parsed["ending"],
        "escalate": parsed.get("escalate", False) or interrupted,
        # 推荐系统上下文
        "user_message": parsed.get("user_message", ""),
        "assistant_reply": parsed.get("assistant_reply", ""),
        "rag_results": parsed.get("rag_results"),
        "rag_round": parsed.get("rag_round", 0),
        "graph_entities": parsed.get("graph_entities"),
        "graph_hits": parsed.get("graph_hits", 0),
        "graph_used": parsed.get("graph_used", False),
        "graph_supervision": parsed.get("graph_supervision") or [],
    }


# Module-level helpers (stubs for get_graph / prewarm / shutdown)
def _get_graph_sync() -> Any:
    """Get or create the sync graph singleton."""
    global _graph
    if _graph is not None:
        return _graph
    from agent.graph import build_graph
    _graph = build_graph(use_postgres=True)
    return _graph


def graph_async_enabled() -> bool:
    return os.getenv("GRAPH_ASYNC_ENABLED", "1").strip().lower() not in {
        "0", "false", "no", "off"}


async def _get_graph_async() -> Any:
    """Get or create the native-async graph + pooled AsyncPostgresSaver."""
    global _async_graph, _async_checkpointer_cm, _async_pool, _async_init_lock
    if _async_graph is not None:
        return _async_graph
    if _async_init_lock is None:
        _async_init_lock = asyncio.Lock()
    async with _async_init_lock:
        if _async_graph is not None:
            return _async_graph
        from agent.graph import build_graph, make_async_postgres_checkpointer
        cm = make_async_postgres_checkpointer()
        pool, saver = await cm.__aenter__()
        try:
            graph = build_graph(checkpointer=saver, async_mode=True)
        except Exception:
            await cm.__aexit__(*__import__("sys").exc_info())
            raise
        _async_pool = pool
        _async_checkpointer_cm = cm
        _async_graph = graph
        logger.info("graph initialized: native async graph + AsyncPostgresSaver pool")
        return graph


async def _get_active_graph() -> Any:
    """Return the async graph when enabled, falling back to sync on failure."""
    if graph_async_enabled():
        try:
            return await _get_graph_async()
        except Exception as exc:
            logger.warning("async graph unavailable (%s); falling back to sync graph", exc)
    return _get_graph_sync()


async def prewarm() -> bool:
    """Lifespan startup: ensure graph is compiled and checkpointer ready."""
    try:
        if graph_async_enabled():
            await _get_graph_async()
            logger.info("graph prewarm: ok (native async graph + AsyncPostgresSaver)")
            return True
        _get_graph_sync()
        logger.info("graph prewarm: ok (sync graph, PostgreSQL checkpointer)")
        return True
    except Exception as exc:
        logger.warning("graph prewarm: unavailable (%s)", exc)
        return False


async def shutdown() -> None:
    """Close checkpointers/pools and clear graph singletons."""
    global _graph, _checkpointer_cm, _async_graph, _async_checkpointer_cm
    global _async_pool, _async_init_lock
    async_cm = _async_checkpointer_cm
    _async_graph = None
    _async_checkpointer_cm = None
    _async_pool = None
    _async_init_lock = None
    if async_cm is not None:
        try:
            await async_cm.__aexit__(None, None, None)
            logger.info("async PostgreSQL checkpointer pool closed")
        except Exception:
            logger.warning("closing async checkpointer failed", exc_info=True)

    graph = _graph
    _graph = None
    _checkpointer_cm = None
    _shutdown_sync_graph_executor()
    checkpointer = getattr(graph, "checkpointer", None) if graph is not None else None
    conn = getattr(checkpointer, "conn", None)
    if conn is not None and not getattr(conn, "closed", False):
        await asyncio.to_thread(conn.close)
        logger.info("PostgreSQL checkpointer connection closed")


__all__ = [
    "build_initial_state", "parse_result", "chunk_text", "classify_message",
    "prewarm", "shutdown",
    "run", "run_stream",
    "graph_timeout_seconds", "sync_graph_max_workers",
    "sync_graph_queue_wait_seconds", "GraphCapacityExceeded",
]

