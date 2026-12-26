"""Independent Agent Worker consuming Redis Streams tasks.

Run one or more workers in separate processes/containers:

    python -m agent.worker

Handled job types:
* ``memory_extract`` — long-term memory extraction (was in-process thread pool)
* ``ticket_summary`` — after-conversation ticket summary (was thread pool)
* ``agent_task`` — an isolated full agent turn queued via ``POST /api/tasks``
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import Any

if sys.platform == "win32":
    # psycopg async connections require a selector loop on Windows.
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except Exception:
        pass

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

logger = logging.getLogger("agent.worker")


def _serialize_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content or "")


def _deserialize_messages(raw_messages: list[dict[str, Any]]) -> list[Any]:
    from langchain_core.messages import AIMessage, HumanMessage
    result: list[Any] = []
    for item in raw_messages or []:
        role = str(item.get("role") or "")
        content = str(item.get("content") or "")
        if role in {"human", "user"}:
            result.append(HumanMessage(content=content))
        elif role in {"ai", "assistant"}:
            result.append(AIMessage(content=content))
    return result


async def _handle_memory_extract(job: dict[str, Any]) -> dict[str, Any]:
    payload = job.get("payload") or {}
    user_id = str(payload.get("user_id") or "")
    user_message = str(payload.get("user_message") or "")
    session_id = str(payload.get("session_id") or "")
    if not (user_id and user_message and session_id):
        return {"skipped": "missing_fields"}
    from .user_memory import extract_from_message
    await asyncio.to_thread(
        extract_from_message,
        user_id=user_id, user_message=user_message, source_session=session_id,
    )
    return {"session_id": session_id, "extracted": True}


def _run_memory_consolidate(job: dict[str, Any]) -> dict[str, Any]:
    payload = job.get("payload") or {}
    user_id = str(payload.get("user_id") or "")
    session_id = str(payload.get("session_id") or "")
    raw_messages = payload.get("messages") or []
    if not (user_id and session_id and raw_messages):
        return {"skipped": "missing_fields"}
    from .user_memory import extract_memories_with_llm, get_memory_store
    result = get_memory_store().extract_and_store(
        user_id,
        raw_messages,
        source_session=session_id,
        tenant_id=str(job.get("tenant_id") or payload.get("tenant_id") or "default"),
        llm_fn=extract_memories_with_llm,
    )
    return {"session_id": session_id, **result}


async def _handle_memory_consolidate(job: dict[str, Any]) -> dict[str, Any]:
    return await asyncio.to_thread(_run_memory_consolidate, job)


def _run_ticket_summary(payload: dict[str, Any]) -> dict[str, Any]:
    from .memory import save_ticket
    from .summary import generate_summary
    messages = _deserialize_messages(payload.get("messages") or [])
    if len(messages) < 2:
        return {"skipped": "insufficient_messages"}
    satisfaction = payload.get("satisfaction")
    if satisfaction not in (True, False, None):
        satisfaction = None
    ticket = generate_summary(
        messages=messages,
        emotion=str(payload.get("emotion") or "neutral"),
        emotion_intensity=int(payload.get("emotion_intensity") or 1),
        satisfaction=satisfaction,
    )
    save_ticket(ticket)
    return {"session_id": str(payload.get("session_id") or ""), "saved": True}


async def _handle_ticket_summary(job: dict[str, Any]) -> dict[str, Any]:
    return await asyncio.to_thread(_run_ticket_summary, job.get("payload") or {})


async def _handle_agent_task(job: dict[str, Any]) -> dict[str, Any]:
    """Run a full agent turn in the dedicated worker process."""
    payload = job.get("payload") or {}
    message = str(payload.get("message") or "").strip()
    if not message:
        return {"skipped": "empty_message"}
    session_id = str(payload.get("session_id") or f"task-{job.get('job_id')}")
    from . import runner
    result = await runner.run(
        session_id, message,
        user_id=payload.get("user_id"),
        tenant_id=str(job.get("tenant_id") or payload.get("tenant_id") or "default"),
        timeout=float(payload.get("timeout") or runner.graph_timeout_seconds()),
    )
    return {
        "session_id": session_id,
        "reply": result.get("reply"),
        "intent": result.get("intent"),
        "interrupted": result.get("interrupted"),
        "retry_count": result.get("retry_count"),
    }


HANDLERS = {
    "memory_extract": _handle_memory_extract,
    "memory_consolidate": _handle_memory_consolidate,
    "ticket_summary": _handle_ticket_summary,
    "agent_task": _handle_agent_task,
}


async def handle_job(job: dict[str, Any]) -> Any:
    job_type = str(job.get("type") or "")
    handler = HANDLERS.get(job_type)
    if handler is None:
        raise ValueError(f"unknown task type: {job_type}")
    return await handler(job)


async def run_worker(*, consumer_name: str | None = None, once: bool = False,
                     block_ms: int = 5000, count: int = 4) -> int:
    """Consume tasks until SIGINT/SIGTERM. Returns number of processed entries."""
    from .task_queue import StreamTaskConsumer
    consumer = StreamTaskConsumer(consumer_name=consumer_name)
    await consumer.ensure_group()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows does not support add_signal_handler
    logger.info("agent worker started: consumer=%s stream=%s handlers=%s",
                consumer.consumer_name, consumer.stream, sorted(HANDLERS))
    total = 0
    try:
        while not stop.is_set():
            processed = await consumer.read_and_process(
                handle_job, block_ms=min(block_ms, 1000) if once else block_ms,
                count=count)
            total += processed
            if once and processed == 0:
                break
    finally:
        await consumer.close()
        logger.info("agent worker stopped: consumer=%s processed=%s",
                    consumer.consumer_name, total)
    return total


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(run_worker(once=os.getenv("WORKER_ONCE", "0") == "1"))
