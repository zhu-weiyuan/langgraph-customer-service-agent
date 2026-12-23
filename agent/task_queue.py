"""Redis Streams task queue for slow/derived agent work.

Slow work (long-term memory extraction, ticket summaries, full agent tasks)
is enqueued here and processed by a separate ``python -m agent.worker``
process. When Redis is unavailable or the queue is disabled, callers fall
back to their existing in-process best-effort path.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger("agent.task_queue")

DEFAULT_STREAM = "cs:tasks:stream"
DEFAULT_DEAD_STREAM = "cs:tasks:dead"
DEFAULT_GROUP = "agent-workers"
STATUS_PREFIX = "cs:task:status:"
STATUS_TTL_SECONDS = 24 * 3600
STREAM_MAXLEN = 20000

_sync_client: Any = None


def task_queue_enabled() -> bool:
    """Explicit rollout switch: enable via TASK_QUEUE_ENABLED=1.

    Disabled by default so unit tests and single-process dev runs keep the
    legacy in-process fallback unless the queue has been provisioned.
    """
    return os.getenv("TASK_QUEUE_ENABLED", "0").strip().lower() in {
        "1", "true", "yes", "on"}


def redis_url() -> str:
    return (os.getenv("TASK_QUEUE_REDIS_URL")
            or os.getenv("REDIS_URL")
            or "redis://127.0.0.1:6379/0")


def stream_name() -> str:
    return os.getenv("TASK_QUEUE_STREAM", DEFAULT_STREAM)


def dead_stream_name() -> str:
    return os.getenv("TASK_QUEUE_DEAD_STREAM", DEFAULT_DEAD_STREAM)


def group_name() -> str:
    return os.getenv("TASK_QUEUE_GROUP", DEFAULT_GROUP)


def _status_key(task_id: str) -> str:
    return f"{STATUS_PREFIX}{task_id}"


def _get_sync_client():
    global _sync_client
    if _sync_client is None:
        import redis
        _sync_client = redis.Redis.from_url(
            redis_url(), decode_responses=True,
            socket_connect_timeout=1.0, socket_timeout=2.0)
    return _sync_client


def enqueue_task_sync(task_type: str, payload: Dict[str, Any], *,
                      tenant_id: str = "default",
                      task_id: Optional[str] = None,
                      max_retries: int = 3) -> Optional[str]:
    """Enqueue a job using a synchronous Redis client. Returns task_id or None."""
    if not task_queue_enabled():
        return None
    job_id = task_id or uuid.uuid4().hex
    now = time.time()
    try:
        client = _get_sync_client()
        pipe = client.pipeline(transaction=True)
        pipe.hset(_status_key(job_id), mapping={
            "task_id": job_id,
            "type": task_type,
            "tenant_id": tenant_id or "default",
            "status": "queued",
            "created_at": str(now),
            "updated_at": str(now),
        })
        pipe.expire(_status_key(job_id), STATUS_TTL_SECONDS)
        pipe.xadd(stream_name(), {
            "job_id": job_id,
            "type": task_type,
            "tenant_id": tenant_id or "default",
            "payload": json.dumps(payload or {}, ensure_ascii=False),
            "attempts": "0",
            "max_retries": str(max(0, int(max_retries))),
            "created_at": str(now),
        }, maxlen=STREAM_MAXLEN, approximate=True)
        pipe.execute()
        return job_id
    except Exception as exc:
        logger.warning("task queue enqueue failed (type=%s): %s", task_type, exc)
        return None


async def enqueue_task(task_type: str, payload: Dict[str, Any], *,
                       tenant_id: str = "default",
                       task_id: Optional[str] = None,
                       max_retries: int = 3) -> Optional[str]:
    """Async enqueue used by FastAPI endpoints."""
    if not task_queue_enabled():
        return None
    job_id = task_id or uuid.uuid4().hex
    now = time.time()
    try:
        import redis.asyncio as aioredis
        client = aioredis.from_url(redis_url(), decode_responses=True,
                                   socket_connect_timeout=1.0, socket_timeout=2.0)
        try:
            pipe = client.pipeline(transaction=True)
            pipe.hset(_status_key(job_id), mapping={
                "task_id": job_id,
                "type": task_type,
                "tenant_id": tenant_id or "default",
                "status": "queued",
                "created_at": str(now),
                "updated_at": str(now),
            })
            pipe.expire(_status_key(job_id), STATUS_TTL_SECONDS)
            pipe.xadd(stream_name(), {
                "job_id": job_id,
                "type": task_type,
                "tenant_id": tenant_id or "default",
                "payload": json.dumps(payload or {}, ensure_ascii=False),
                "attempts": "0",
                "max_retries": str(max(0, int(max_retries))),
                "created_at": str(now),
            }, maxlen=STREAM_MAXLEN, approximate=True)
            await pipe.execute()
            return job_id
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning("async task queue enqueue failed (type=%s): %s", task_type, exc)
        return None


def get_task_status_sync(task_id: str) -> Optional[Dict[str, Any]]:
    try:
        data = _get_sync_client().hgetall(_status_key(task_id))
        return data or None
    except Exception as exc:
        logger.warning("task status read failed (%s): %s", task_id, exc)
        return None


async def get_task_status(task_id: str) -> Optional[Dict[str, Any]]:
    try:
        import redis.asyncio as aioredis
        client = aioredis.from_url(redis_url(), decode_responses=True,
                                   socket_connect_timeout=1.0, socket_timeout=2.0)
        try:
            data = await client.hgetall(_status_key(task_id))
            return data or None
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning("async task status read failed (%s): %s", task_id, exc)
        return None


async def set_task_status(task_id: str, status: str, *,
                          result: Any = None, error: Optional[str] = None,
                          worker: Optional[str] = None) -> None:
    try:
        import redis.asyncio as aioredis
        client = aioredis.from_url(redis_url(), decode_responses=True,
                                   socket_connect_timeout=1.0, socket_timeout=2.0)
        try:
            mapping: Dict[str, Any] = {
                "status": status,
                "updated_at": str(time.time()),
            }
            if worker:
                mapping["worker"] = worker
            if result is not None:
                serialized = json.dumps(result, ensure_ascii=False, default=str)
                mapping["result"] = serialized[:4000]
            if error is not None:
                mapping["error"] = str(error)[:1000]
            await client.hset(_status_key(task_id), mapping=mapping)
            await client.expire(_status_key(task_id), STATUS_TTL_SECONDS)
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning("task status update failed (%s): %s", task_id, exc)


class StreamTaskConsumer:
    """Consumer-group reader with retry and dead-letter handling."""

    def __init__(self, consumer_name: Optional[str] = None,
                 stream: Optional[str] = None,
                 group: Optional[str] = None,
                 dead_stream: Optional[str] = None):
        self.consumer_name = consumer_name or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.stream = stream or stream_name()
        self.group = group or group_name()
        self.dead_stream = dead_stream or dead_stream_name()
        self._client: Any = None

    async def _get_client(self):
        if self._client is None:
            import redis.asyncio as aioredis
            self._client = aioredis.from_url(
                redis_url(), decode_responses=True,
                socket_connect_timeout=2.0, socket_timeout=10.0)
        return self._client

    async def ensure_group(self) -> None:
        client = await self._get_client()
        try:
            await client.xgroup_create(self.stream, self.group,
                                       id="0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            finally:
                self._client = None

    @staticmethod
    def _record_metric(event: str, task_type: str) -> None:
        try:
            from .metrics import metrics
            metrics.record_task_queue_event(event, task_type or "unknown")
        except Exception:
            pass

    async def process_entry(self, entry_id: str, fields: Dict[str, Any],
                            handler: Callable[[Dict[str, Any]], Awaitable[Any]]) -> str:
        """Handle one stream entry. Returns succeeded/retried/dead/failed."""
        client = await self._get_client()
        job_id = str(fields.get("job_id") or "")
        job_type = str(fields.get("type") or "")
        attempts = int(fields.get("attempts") or 0)
        max_retries = int(fields.get("max_retries") or 3)
        try:
            payload = json.loads(fields.get("payload") or "{}")
        except Exception:
            payload = {}
        job = {
            "job_id": job_id,
            "type": job_type,
            "tenant_id": str(fields.get("tenant_id") or "default"),
            "payload": payload,
            "attempts": attempts,
            "max_retries": max_retries,
        }
        await set_task_status(job_id, "running", worker=self.consumer_name)
        t0 = time.monotonic()
        try:
            result = await handler(job)
            elapsed = round((time.monotonic() - t0) * 1000, 2)
            await set_task_status(job_id, "succeeded",
                                  result={"value": result, "elapsed_ms": elapsed},
                                  worker=self.consumer_name)
            await client.xack(self.stream, self.group, entry_id)
            logger.info("task succeeded: id=%s type=%s worker=%s elapsed_ms=%s",
                        job_id, job_type, self.consumer_name, elapsed)
            self._record_metric("succeeded", job_type)
            return "succeeded"
        except Exception as exc:
            elapsed = round((time.monotonic() - t0) * 1000, 2)
            next_attempt = attempts + 1
            if next_attempt <= max_retries:
                retry_fields = dict(fields)
                retry_fields["attempts"] = str(next_attempt)
                await client.xadd(self.stream, retry_fields,
                                  maxlen=STREAM_MAXLEN, approximate=True)
                await set_task_status(
                    job_id, "retrying",
                    error=f"attempt {next_attempt} failed: {exc}",
                    worker=self.consumer_name)
                await client.xack(self.stream, self.group, entry_id)
                logger.warning("task failed; requeued: id=%s type=%s attempt=%s/%s error=%s",
                               job_id, job_type, next_attempt, max_retries, exc)
                self._record_metric("retried", job_type)
                return "retried"
            dead_fields = dict(fields)
            dead_fields["attempts"] = str(next_attempt)
            dead_fields["error"] = str(exc)[:500]
            await client.xadd(self.dead_stream, dead_fields,
                              maxlen=STREAM_MAXLEN, approximate=True)
            await set_task_status(job_id, "failed",
                                  error=f"dead-lettered after {next_attempt} attempts: {exc}",
                                  worker=self.consumer_name)
            await client.xack(self.stream, self.group, entry_id)
            logger.error("task dead-lettered: id=%s type=%s attempts=%s elapsed_ms=%s error=%s",
                         job_id, job_type, next_attempt, elapsed, exc, exc_info=True)
            self._record_metric("dead", job_type)
            return "dead"

    async def read_and_process(self, handler: Callable[[Dict[str, Any]], Awaitable[Any]],
                               *, block_ms: int = 5000, count: int = 4) -> int:
        """Read up to ``count`` entries and process them. Returns entries read."""
        client = await self._get_client()
        try:
            rows = await client.xreadgroup(
                self.group, self.consumer_name,
                {self.stream: ">"}, count=count, block=block_ms)
        except Exception as exc:
            logger.warning("task queue read failed: %s", exc)
            return 0
        processed = 0
        for _stream, entries in rows or []:
            for entry_id, fields in entries:
                try:
                    await self.process_entry(entry_id, fields, handler)
                except Exception:
                    logger.error("unexpected task processing error", exc_info=True)
                processed += 1
        return processed