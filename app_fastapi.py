"""FastAPI production entrypoint for the customer-service agent.

This module owns HTTP routing, authentication, health/readiness checks, metrics,
streaming responses, feedback, sessions, memory, and administrative endpoints.
The business graph lives in agent/runner.py; persistence uses PostgreSQL.

Run locally with:
    python app_fastapi.py
    uvicorn app_fastapi:app --port 7860
"""
from __future__ import annotations

# Load .env before importing agent modules.
# python-dotenv is optional; without it, environment loading is skipped.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import asyncio
import sys

if sys.platform == "win32":
    # psycopg v3 async pools (LangGraph checkpointer/store) cannot run on Windows ProactorEventLoop.
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except Exception:
        pass
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from pydantic import BaseModel, Field

# Agent-layer imports.
from agent import refresh_tokens, runner
from agent.auth import AuthMiddleware
from agent.background_queue import BoundedAsyncJobQueue
from agent.http_helpers import (
    FEEDBACK_DDL,
    FEEDBACK_INSERT,
    RATINGS_DDL,
    RATINGS_INSERT,
    REACTIONS_DDL,
    REACTIONS_INSERT,
    admin_auth_status,
    admin_prompt_action,
    idempotency_key_from_headers,
    query_analytics,
    query_session_detail,
    sse_format,
)
from agent.llm_gateway import BudgetExceededError, ContextOverflowError
from agent.logging_setup import (
    bind_request_context,
    clear_request_context,
    setup_logging,
)
from agent.metrics import (
    metrics,
    record_background_drop,
    record_http_request,
    record_rate_limit_event,
)
from agent.observability import (
    TraceSession,
    alert_service,
    get_trace_writer,
    shutdown_trace_writer,
)
from agent.otel_setup import setup_otel
from agent.rate_limiter import RateLimitExceeded, get_rate_limiter
from agent.runtime_db import close_pools, init_runtime_schema, pool_stats
from agent.runtime_db import connect as pg_connect
from agent.voice import handle_voice_websocket

# Optional dependencies are guarded below.
try:
    from agent.security.prompt_guard import scan_input as _prompt_scan
except Exception:  # pragma: no cover
    _prompt_scan = None

try:
    from agent.security.pii_redactor import scan_and_log as _pii_scan
except Exception:  # pragma: no cover
    _pii_scan = None

try:
    from agent.feedback_store import FeedbackStore
    feedback_store: Any | None = FeedbackStore()
except Exception:  # pragma: no cover
    feedback_store = None

try:
    from agent.prompt_registry import PromptRegistry, seed_default_prompts
    prompt_registry: Any | None = PromptRegistry()
except Exception:  # pragma: no cover
    prompt_registry = None

    def seed_default_prompts(_reg: Any) -> dict[str, int]:  # type: ignore
        return {}

logger = logging.getLogger("app_fastapi")

APP_STARTED_AT = time.monotonic()
ROOT = Path(__file__).resolve().parent
PORT = int(os.getenv("PORT", "7860"))
TRACE_DB = "postgresql"
SHUTDOWN_DRAIN_SECONDS = float(os.getenv("SHUTDOWN_TIMEOUT_SECONDS", "30"))
CONCURRENCY_WAIT_SECONDS = float(os.getenv("CONCURRENCY_WAIT_SECONDS", "10"))

# Request lifecycle bookkeeping.
_inflight = 0
_redis_available = False
_alert_task: asyncio.Task | None = None
_memory_backfill_task: asyncio.Task | None = None
_implicit_signal_queue: BoundedAsyncJobQueue | None = None
_readiness_cache: tuple[float, int, dict[str, Any]] | None = None
_readiness_lock: asyncio.Lock | None = None
_readiness_lock_loop: asyncio.AbstractEventLoop | None = None
_health_cache: tuple[float, dict[str, Any]] | None = None
_health_lock: asyncio.Lock | None = None
_health_lock_loop: asyncio.AbstractEventLoop | None = None
_metrics_cache: tuple[float, str, str] | None = None
_metrics_lock: asyncio.Lock | None = None
_metrics_lock_loop: asyncio.AbstractEventLoop | None = None

# These endpoints are intentionally cheap, public probes.  They still pass
# through the HTTP metrics collector so the observability panel remains
# complete, but they do not need request-context allocation or alert-window
# samples on every probe.  In practice load balancers can call readiness
# hundreds of times per second, and mixing those probes into business-error
# alerts makes both the event loop and the alerts noisier than necessary.
_LIGHTWEIGHT_PROBE_PATHS = frozenset({
    "/api/ready",
    "/readyz",
    "/api/metrics",
    "/healthz",
})


def _is_lightweight_probe(path: str) -> bool:
    return path in _LIGHTWEIGHT_PROBE_PATHS


# ── Auth endpoint rate limiter (per-IP sliding window) ────────────────
# Prevents brute-force password attacks and mass account enumeration on
# /api/auth/login and /api/auth/register.  Uses a simple in-memory
# sliding-window counter — no Redis dependency, thread-safe via Lock.

class _AuthRateLimiter:
    """Per-IP sliding-window rate limiter for auth endpoints.

    Tracks failed login + registration attempts per IP address.
    When the count exceeds ``max_attempts`` within ``window_seconds``
    seconds, subsequent requests are rejected with 429.

    Successful logins do NOT count toward the limit (only failures).
    This prevents legitimate users from being locked out by brute-force
    attempts against other accounts from the same IP.
    """

    def __init__(self, max_attempts: int = 10, window_seconds: float = 60.0):
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._attempts: dict[str, list[float]] = {}  # ip -> [timestamps]
        self._lock = threading.Lock()

    def _clean(self, ip: str, now: float) -> None:
        """Remove expired entries for *ip*."""
        cutoff = now - self._window_seconds
        timestamps = self._attempts.get(ip, [])
        # Prune from the front (timestamps are inserted in order)
        self._attempts[ip] = [t for t in timestamps if t > cutoff]
        if not self._attempts[ip]:
            del self._attempts[ip]

    def record_failure(self, ip: str) -> None:
        """Record a failed auth attempt from *ip*."""
        now = time.monotonic()
        with self._lock:
            self._clean(ip, now)
            self._attempts.setdefault(ip, []).append(now)

    def is_blocked(self, ip: str) -> float | None:
        """Return ``retry_after`` seconds if *ip* is blocked, else ``None``."""
        now = time.monotonic()
        with self._lock:
            self._clean(ip, now)
            timestamps = self._attempts.get(ip, [])
            if len(timestamps) >= self._max_attempts:
                oldest = timestamps[0]
                retry_after = self._window_seconds - (now - oldest)
                if retry_after > 0:
                    return retry_after
        return None

    def clear(self, ip: str) -> None:
        """Clear failure history for *ip* (e.g. after a successful login)."""
        with self._lock:
            self._attempts.pop(ip, None)


_AUTH_RATE_LIMIT_MAX = int(os.getenv("AUTH_RATE_LIMIT_MAX", "10"))
_AUTH_RATE_LIMIT_WINDOW = float(os.getenv("AUTH_RATE_LIMIT_WINDOW", "60"))
_auth_limiter = _AuthRateLimiter(
    max_attempts=_AUTH_RATE_LIMIT_MAX,
    window_seconds=_AUTH_RATE_LIMIT_WINDOW,
)

try:
    READINESS_CACHE_SECONDS = max(
        0.0, float(os.getenv("READINESS_CACHE_SECONDS", "3")))
except (TypeError, ValueError):
    READINESS_CACHE_SECONDS = 3.0
try:
    READINESS_PROBE_TIMEOUT_SECONDS = max(
        0.1, float(os.getenv("READINESS_PROBE_TIMEOUT_SECONDS", "3")))
except (TypeError, ValueError):
    READINESS_PROBE_TIMEOUT_SECONDS = 3.0
try:
    HEALTH_CACHE_SECONDS = max(
        0.0, float(os.getenv("HEALTH_CACHE_SECONDS", "5")))
except (TypeError, ValueError):
    HEALTH_CACHE_SECONDS = 5.0
try:
    METRICS_CACHE_SECONDS = max(
        0.0, float(os.getenv("METRICS_CACHE_SECONDS", "1")))
except (TypeError, ValueError):
    METRICS_CACHE_SECONDS = 1.0

try:
    IMPLICIT_SIGNAL_QUEUE_SIZE = max(
        1, int(os.getenv("IMPLICIT_SIGNAL_QUEUE_SIZE", "1024")))
except (TypeError, ValueError):
    IMPLICIT_SIGNAL_QUEUE_SIZE = 1024
try:
    BACKGROUND_DRAIN_SECONDS = max(
        0.0, float(os.getenv("BACKGROUND_DRAIN_SECONDS", "5")))
except (TypeError, ValueError):
    BACKGROUND_DRAIN_SECONDS = 5.0
try:
    IMPLICIT_SIGNAL_WORKERS = max(
        1, int(os.getenv("IMPLICIT_SIGNAL_WORKERS", "4")))
except (TypeError, ValueError):
    IMPLICIT_SIGNAL_WORKERS = 4


# Database helpers.
# PostgreSQL short-transaction helpers (live requests never write SQLite)
# Database helpers.

def _sync_db(fn: Callable[[Any], Any]) -> Any:
    """Run a short PostgreSQL transaction outside the event loop."""
    conn = pg_connect()
    try:
        result = fn(conn)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def db_read(fn: Callable[[Any], Any]) -> Any:
    return await asyncio.to_thread(_sync_db, fn)


async def db_write(ddl: str, dml: str, params: tuple) -> None:
    def _write(conn) -> None:
        if ddl.strip():
            conn.execute(ddl)
        conn.execute(dml, params)
    await asyncio.to_thread(_sync_db, _write)


# lifespan
# Background alert loop.

async def _alert_loop() -> None:
    """Run the AlertService sliding-window checks every 30 seconds."""
    while True:
        await asyncio.sleep(30)
        try:
            for fired in alert_service.check_and_alert():
                logger.warning("ALERT fired: %s", fired)
        except Exception:
            logger.error("alert loop iteration failed", exc_info=True)


async def _implicit_signal_job(item: tuple[str, str]) -> None:
    session_id, message = item
    await asyncio.to_thread(_record_implicit_signals, session_id, message)


def _implicit_signal_stats() -> dict:
    if _implicit_signal_queue is None:
        return {"running": False, "queue_size": 0,
                "queue_capacity": IMPLICIT_SIGNAL_QUEUE_SIZE,
                "enqueued_total": 0, "processed_total": 0,
                "dropped_total": 0, "failed_total": 0}
    return _implicit_signal_queue.stats()


def _enqueue_implicit_signal(session_id: str, message: str) -> None:
    """Schedule repeat-question detection without blocking the chat path."""
    if _implicit_signal_queue is None or not _implicit_signal_queue.try_submit(
            (session_id, message)):
        record_background_drop("implicit_signal")


def _register_alert_rules() -> None:
    alert_service.add_rule("high_http_error_rate", "http_error", threshold=10,
                           agg="count", window_seconds=300)
    alert_service.add_rule("high_latency_p_avg_ms", "http_latency_ms",
                           threshold=5000, agg="avg", window_seconds=300,
                           min_samples=5)
    alert_service.add_rule("rate_limit_burst", "rate_limited", threshold=30,
                           agg="count", window_seconds=300)
    alert_service.add_rule("limiter_degraded", "limiter_degraded", threshold=0,
                           agg="count", window_seconds=300, cooldown_seconds=300)
    alert_service.add_rule("chat_errors", "chat_error", threshold=5,
                           agg="count", window_seconds=300)


async def _check_redis() -> bool:
    """Check Redis availability without making readiness fail closed."""
    try:
        import redis.asyncio as aioredis  # type: ignore
    except Exception:
        logger.warning("redis package not installed - rate limiting will run "
                       "fail-closed on the local conservative limiter")
        return False
    try:
        client = aioredis.from_url(
            os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
            socket_connect_timeout=2)
        try:
            await asyncio.wait_for(client.ping(), timeout=2)
            return True
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()
    except Exception as exc:
        logger.warning("redis unreachable (%s) - rate limiting degrades "
                       "fail-closed to local 50%% limits", exc)
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _redis_available, _alert_task, _memory_backfill_task
    global _implicit_signal_queue
    import os
    import time  # must come first to avoid UnboundLocalError

    # 1. logging (OTel provider/instrumentation are attached at module load above)
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))

    # The graph uses sync PostgreSQL/RAG helpers through asyncio.to_thread().
    # The stdlib default executor (cpu_count+4) becomes the throughput ceiling
    # when those calls wait on I/O; size it explicitly for I/O-heavy workers.
    try:
        from concurrent.futures import ThreadPoolExecutor
        configured = int(os.getenv("ASYNCIO_THREAD_WORKERS", "0") or 0)
        workers = configured if configured > 0 else max(
            32, min(64, (os.cpu_count() or 2) * 4))
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=workers,
                               thread_name_prefix="cs-worker"))
        logger.info("asyncio default executor workers=%s", workers)
    except Exception:
        logger.warning("failed to configure asyncio thread executor", exc_info=True)

    # 2. Check Redis before choosing the cross-worker schema-init lock.
    # Docker deployments override REDIS_URL to the Redis service hostname.
    _redis_available = await _check_redis()

    # 3. PostgreSQL + pgvector schema (distributed lock to avoid concurrent DDL deadlocks)
    if _redis_available:
        import redis.asyncio as aioredis
        _redis_client = aioredis.from_url(os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"))
        lock = _redis_client.lock("schema_init_lock", timeout=30)
        got_lock = await lock.acquire(blocking=True, blocking_timeout=60)
        if got_lock:
            try:
                await asyncio.to_thread(init_runtime_schema)
            finally:
                await lock.release()
        await _redis_client.aclose()
    else:
        # No Redis: use a simple file-based lock that works on Windows too
        lock_path = os.path.join(os.environ.get("TEMP", "/tmp"), "langgraph_schema_init.lock")
        got_lock = False
        _LOCK_STALE_SECONDS = 120  # break locks older than this (crashed worker)
        for _ in range(600):  # wait up to 60s
            try:
                # O_CREAT|O_EXCL is atomic on Windows too
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                got_lock = True
                break
            except FileExistsError:
                # Stale-lock detection: if the lock file is older than
                # _LOCK_STALE_SECONDS, a previous worker likely crashed.
                # Break the lock to avoid blocking startup for 60s.
                try:
                    lock_age = time.time() - os.path.getmtime(lock_path)
                    if lock_age > _LOCK_STALE_SECONDS:
                        logger.warning(
                            "Breaking stale schema-init lock (age=%.0fs > %ds)",
                            lock_age, _LOCK_STALE_SECONDS)
                        os.unlink(lock_path)
                        continue
                except OSError:
                    pass
                await asyncio.sleep(0.1)
        if got_lock:
            try:
                await asyncio.to_thread(init_runtime_schema)
            finally:
                try:
                    os.unlink(lock_path)
                except Exception:
                    pass
        # else: another worker initialized, skip

    # Restore shared observability counters after the schema exists. This is
    # deliberately best-effort and never blocks chat startup on metrics.
    await asyncio.to_thread(metrics.load_persistent_rag_metrics)

    # Best-effort implicit feedback is deliberately decoupled from the chat
    # request.  The queue is bounded so a burst cannot consume an unbounded
    # amount of memory, and a full queue never makes the user-facing request
    # fail or wait.  Explicit feedback and conversation writes remain on their
    # reliable synchronous paths.
    _implicit_signal_queue = BoundedAsyncJobQueue(
        _implicit_signal_job,
        maxsize=IMPLICIT_SIGNAL_QUEUE_SIZE,
        name="implicit-signal",
        workers=IMPLICIT_SIGNAL_WORKERS,
    )
    await _implicit_signal_queue.start()

# Startup readiness.
    graph_ok = await runner.prewarm()
    logger.info("graph prewarm: %s", "ok" if graph_ok else "unavailable")

    # 鍚戦噺绱㈠紩鍚姩棰勫缓(鍚庡彴,涓嶉樆濉炲惎鍔?:閬垮厤棣栦釜鐢ㄦ埛璇锋眰鎵挎媴鍏ㄩ噺
# Background indexing task.
    _index_task = None
    if os.getenv("RAG_BACKEND", "").strip().lower() != "pgvector":
        async def _prebuild_vector_index():
            try:
                from agent import vector_rag
                await asyncio.to_thread(vector_rag.build_index)
                logger.info("vector index prebuild: ok")
            except Exception as exc:  # 棰勫缓澶辫触涓嶅奖鍝嶆湇鍔?鎳掑姞杞藉厹搴?
                logger.warning("vector index prebuild failed: %s", exc)
        _index_task = asyncio.create_task(_prebuild_vector_index())

# Observability setup.
    # Redis availability was checked before schema initialization.

# Observability setup: traces are enqueued and written asynchronously to a
# non-business sink (Redis Stream / separate trace PG / JSONL), never inline.
    get_trace_writer()
    if prompt_registry is not None:
        try:
            seeded = seed_default_prompts(prompt_registry)
            if seeded:
                logger.info("prompt registry seeded: %s", seeded)
        except Exception:
            logger.warning("prompt registry seed failed", exc_info=True)

    # 6. Memory embedding backfill (background, non-blocking)
    _backfill_limit = int(os.getenv("MEMORY_EMBED_BACKFILL_LIMIT", "200") or "0")
    if _backfill_limit > 0:
        async def _backfill_memory_embeddings():
            try:
                from agent.user_memory import get_memory_store
                res = await asyncio.to_thread(
                    get_memory_store().backfill_missing_embeddings,
                    None, "default", _backfill_limit)
                logger.info("memory embedding backfill: %s", res)
            except Exception as exc:
                logger.warning("memory embedding backfill failed: %s", exc)
        _memory_backfill_task = asyncio.create_task(_backfill_memory_embeddings())

    # 7. Alert rules + background loop
    _register_alert_rules()
    _alert_task = asyncio.create_task(_alert_loop())

    # Pre-warm MacBERT intent model in background thread so first user message
    # does not pay ~7s cold model load inside identify_intent.
    async def _warmup_intent_model():
        try:
            from agent.intent_classifier import classify_intent_macbert
            res = await asyncio.to_thread(classify_intent_macbert, "手机保修多久")
            logger.info("intent MacBERT pre-warmed: %s", res)
        except Exception as exc:
            logger.warning("intent MacBERT pre-warm failed (will lazy-load on demand): %s",
                           exc, exc_info=True)
    asyncio.create_task(_warmup_intent_model())

    logger.info("app started (port=%s, redis=%s, graph=%s, database=postgresql)",
                PORT, _redis_available, graph_ok)
    try:
        yield
    finally:
# Shutdown background tasks.
        if _alert_task is not None:
            _alert_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _alert_task
        if _memory_backfill_task is not None:
            _memory_backfill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _memory_backfill_task
        if _implicit_signal_queue is not None:
            drained = await _implicit_signal_queue.stop(
                timeout=BACKGROUND_DRAIN_SECONDS)
            if not drained:
                logger.warning("implicit signal queue drain timed out")
            _implicit_signal_queue = None
        deadline = time.monotonic() + SHUTDOWN_DRAIN_SECONDS
        while _inflight > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        if _inflight > 0:
            logger.warning("shutdown drain timeout with %d in-flight requests",
                           _inflight)
        with contextlib.suppress(Exception):
            await shutdown_trace_writer()
        await runner.shutdown()
        # Release the gateway's synchronous bridge loop / owned httpx pool too.
        # Import lazily so FastAPI startup remains independent of gateway setup.
        with contextlib.suppress(Exception):
            from agent.llm_gateway import shutdown_llm_gateway
            await shutdown_llm_gateway()
        await asyncio.to_thread(close_pools)
        logger.info("app shutdown complete")


app = FastAPI(title="LangGraph Customer Service Agent",
              version="3.0.0", lifespan=lifespan)

# CORS configuration.
_cors_origins = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "").split(",")
                 if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins or ["*"],
    allow_credentials=bool(_cors_origins),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Attach OTel FastAPI instrumentation at module load (before the first request),
# so the server span becomes the parent of the manual ``conversation_turn`` span
# and the whole chat lives in one trace. No-op when OTEL endpoint is unset.
setup_otel(app)


# Authentication refresh cookie.
# Authentication refresh cookie.
# Authentication refresh cookie.


# Browser authentication uses a short-lived access JWT plus a rotating opaque
# refresh token.  The raw refresh token is written only to this HttpOnly cookie;
# PostgreSQL receives a keyed hash, never the raw credential.
AUTH_REFRESH_COOKIE = "aster_refresh_token"
AUTH_REFRESH_COOKIE_PATH = "/api/auth"
# Deprecated pre-refresh cookie names are cleared on the next successful auth
# response so they cannot remain an implicit production identity source.
AUTH_USER_COOKIE = "aster_user_id"
AUTH_NAME_COOKIE = "aster_username"


def _auth_env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_production() -> bool:
    return os.getenv("APP_ENV", "").strip().lower() in {"prod", "production"}


def _allow_header_identity_fallback() -> bool:
    # A browser-controlled header is never an identity credential in
    # production, even if an unsafe environment override is present.
    if _is_production():
        return False
    return _auth_env_bool("AUTH_ALLOW_HEADER_FALLBACK", True)


def _password_required() -> bool:
    """Require password credentials for every production browser account.

    Development keeps the one-click demo login by default.  Production is
    fail-safe: an accidental ``AUTH_REQUIRE_PASSWORD=0`` cannot re-enable
    passwordless registration or login.
    """
    return _is_production() or _auth_env_bool("AUTH_REQUIRE_PASSWORD", False)


# Browser-generated anonymous client IDs are identifiers, not credentials.  The
# strict format prevents oversized or malformed header values from becoming
# database keys, logs, or rate-limit labels.
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def _anonymous_user_id(request: Request) -> str:
    """Return a stable per-browser anonymous ID without trusting IP as identity.

    Older clients that do not send ``X-Client-Id`` retain the legacy IP-derived
    fallback.  New clients send a random browser-local ID, which prevents users
    behind the same NAT/proxy from sharing sessions or long-term memory.
    """
    client_id = (request.headers.get("X-Client-Id") or "").strip()
    if _CLIENT_ID_RE.fullmatch(client_id):
        digest = hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:24]
        return f"anon-{digest}"
    ip = _client_ip(request)
    return f"anon-ip-{hashlib.sha1(ip.encode('utf-8')).hexdigest()[:16]}"


def _auth_cookie_secure() -> bool:
    # Production refresh sessions always require HTTPS. Local http://localhost
    # can explicitly use an insecure cookie for development only.
    if _is_production():
        return True
    return _auth_env_bool("AUTH_COOKIE_SECURE", False)


def _is_production_public_endpoint(path: str) -> bool:
    """Return whether a path may be accessed without a browser access JWT."""
    public_paths = {
        "/", "/index.html", "/health", "/healthz", "/readyz",
        "/api/health", "/api/ready", "/api/metrics",
        "/api/auth/login", "/api/auth/register", "/api/auth/token",
        "/api/auth/refresh", "/api/auth/logout", "/api/auth/me",
        "/api/catalog/models", "/api/catalog/meta",
    }
    return (path in public_paths or path.startswith("/static/")
            or path.startswith("/assets/") or path.startswith("/api/catalog/"))


def _refresh_cookie_samesite() -> str:
    value = os.getenv("AUTH_COOKIE_SAMESITE", "lax").strip().lower()
    return value if value in {"lax", "strict", "none"} else "lax"


def _set_auth_cookies(response: Response, refresh_token: str) -> None:
    if not refresh_token:
        return
    response.set_cookie(
        AUTH_REFRESH_COOKIE,
        refresh_token,
        max_age=refresh_tokens.refresh_token_ttl_seconds(),
        path=AUTH_REFRESH_COOKIE_PATH,
        samesite=_refresh_cookie_samesite(),
        secure=_auth_cookie_secure(),
        httponly=True,
    )
    # Remove legacy browser-readable identity cookies after a successful login.
    response.delete_cookie(AUTH_USER_COOKIE, path="/", samesite="lax")
    response.delete_cookie(AUTH_NAME_COOKIE, path="/", samesite="lax")


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(
        AUTH_REFRESH_COOKIE,
        path=AUTH_REFRESH_COOKIE_PATH,
        samesite=_refresh_cookie_samesite(),
        secure=_auth_cookie_secure(),
        httponly=True,
    )
    response.delete_cookie(AUTH_USER_COOKIE, path="/", samesite="lax")
    response.delete_cookie(AUTH_NAME_COOKIE, path="/", samesite="lax")


def _refresh_origin_is_allowed(request: Request) -> bool:
    """Reject cross-site browser refreshes when an Origin header is supplied."""
    if not _is_production():
        return True
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        # Non-browser same-origin requests often omit Origin. SameSite cookies
        # still protect normal browser cross-site POSTs.
        return True
    configured = {
        item.strip().rstrip("/")
        for item in os.getenv("AUTH_TRUSTED_ORIGINS", "").split(",")
        if item.strip()
    }
    if not configured:
        host = (request.headers.get("host") or "").strip()
        configured = {f"https://{host}"} if host else set()
    return origin in configured


@app.middleware("http")
async def observe_request(request: Request, call_next):
    """璁?http 鎸囨爣 + 缁戝畾 request_id 鏃ュ織涓婁笅鏂?+ 鍠?alert 婊戝姩绐楀彛 + 鍦ㄩ€旇鏁般€?"""
    global _inflight
    path = request.url.path
    is_probe = _is_lightweight_probe(path)
    # Probe requests are not traced individually unless the caller supplied
    # an id.  Chat, feedback, admin, and all other business requests retain
    # the existing request-id behavior.
    request_id = request.headers.get("X-Request-ID") or ("" if is_probe else uuid4().hex)
    request.state.request_id = request_id
    tokens = bind_request_context(request_id=request_id) if request_id else None
    start = time.perf_counter()
    _inflight += 1
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        if request_id:
            response.headers["X-Request-ID"] = request_id
        return response
    finally:
        _inflight -= 1
        duration = time.perf_counter() - start
        try:
            # Keep every request in Prometheus.  AlertService is deliberately
            # reserved for business traffic so health-check storms cannot
            # trigger false high-error/high-latency alerts or contend on its
            # sliding-window lock on every probe.
            record_http_request(request.method, path, status, duration)
            if not is_probe:
                alert_service.record("http_request", 1)
                alert_service.record("http_latency_ms", duration * 1000)
                if status >= 500:
                    alert_service.record("http_error", 1)
        except Exception:
            logger.debug("metrics recording failed", exc_info=True)
        if tokens:
            clear_request_context(tokens)


@app.middleware("http")
async def authenticate_request(request: Request, call_next):
    """Resolve the request identity from AuthMiddleware, JWT, API key, or query data.

The resolved value is placed on request.state.user_id and is independent of the
session_id used for conversation ownership.  JWT identity is preferred, followed
by an explicit client identity and finally a stable anonymous fallback.
"""
    request.state.auth_scheme = ""
    request.state.auth_subject = ""
    request.state.auth_tenant_id = "default"
    request.state.user_id = ""

    # Readiness/metrics/liveness are public by contract.  Avoid JWT parsing,
    # cookie lookup, and anonymous-IP hashing for the high-frequency probe
    # path.  Business endpoints continue through the full auth resolution
    # below, and a caller-provided identity on a probe remains harmless.
    if _is_lightweight_probe(request.url.path):
        return await call_next(request)

# Resolve request identity.
    auth_header = request.headers.get("Authorization", "") or ""
    jwt_claims = None
    if auth_header.startswith("Bearer "):
        jwt_claims = AuthMiddleware._decode_jwt(auth_header[7:].strip())

    # Browser/API business routes are JWT-protected in production regardless
    # of whether the legacy API_KEYS switch is configured. This prevents a
    # missing API_KEYS value from silently exposing user-scoped PostgreSQL data.
    if _is_production() and not _is_production_public_endpoint(request.url.path):
        if not (jwt_claims and jwt_claims.get("sub")):
            return JSONResponse(status_code=401, content={
                "error": "Unauthorized: Bearer access token is required"})

    if not AuthMiddleware.is_public_endpoint(request.url.path):
        ctx = type("AuthContext", (), {
            "headers": request.headers, "path": str(request.url)})()
        if not AuthMiddleware.check_api_key(ctx):
            return JSONResponse(status_code=401, content={
                "error": "Unauthorized: Invalid or missing API key"})
        request.state.auth_subject = ctx.auth_subject
        request.state.auth_tenant_id = ctx.auth_tenant_id
        request.state.auth_scheme = ctx.auth_scheme

    # Resolve the stable owner key used by PostgreSQL/pgvector.  JWT is the
    # only production browser identity; API keys use an opaque per-key digest;
    # X-User-Id remains an explicit development-only compatibility switch.
    if jwt_claims and jwt_claims.get("sub"):
        request.state.user_id = str(jwt_claims["sub"])[:128]
        request.state.auth_tenant_id = str(
            jwt_claims.get("tenant_id", request.state.auth_tenant_id) or "default")
        if not request.state.auth_scheme:
            request.state.auth_scheme = "jwt"
            request.state.auth_subject = request.state.user_id
    elif (getattr(request.state, "auth_scheme", "") == "api_key"
          and getattr(request.state, "auth_subject", "")):
        # AuthMiddleware exposes only a one-way key fingerprint here.  Do not
        # use a shared literal such as "api-key", which would merge tenants.
        request.state.user_id = str(request.state.auth_subject)[:128]
    elif _allow_header_identity_fallback():
        header_uid = (request.headers.get("X-User-Id", "") or "").strip()
        if header_uid:
            request.state.user_id = header_uid[:128]
            request.state.auth_scheme = request.state.auth_scheme or "header-fallback"
            request.state.auth_subject = request.state.auth_subject or request.state.user_id
        else:
            request.state.user_id = _anonymous_user_id(request)
            request.state.auth_scheme = "anonymous"
            request.state.auth_subject = request.state.user_id
    else:
        request.state.user_id = _anonymous_user_id(request)
        request.state.auth_scheme = "anonymous"
        request.state.auth_subject = request.state.user_id
    return await call_next(request)


def _user_id_for_request(request: Request) -> str:
    """Return the authenticated or anonymous identity used for long-term memory."""
    return getattr(request.state, "user_id", "") or "anon-unknown"


def _rate_limit_identity(request: Request, session_id: str) -> tuple:
    """Return limiter identities without making anonymous traffic a user bucket.

    Anonymous users already share the IP bucket.  Adding the same IP-derived
    anonymous ID to user and session buckets would impose two extra limits on
    every user behind that address, especially problematic for NAT gateways.
    """
    resolved_user_id = _user_id_for_request(request)
    if resolved_user_id.startswith("anon-"):
        return None, None
    return resolved_user_id, session_id


def _tenant_for_request(request: Request) -> str:
    return getattr(request.state, "auth_tenant_id", "default") or "default"


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    record_rate_limit_event(exc.layer)
    alert_service.record("rate_limited", 1)
    return JSONResponse(
        status_code=429,
        content={"error": "请求过于频繁，请稍后再试", "layer": exc.layer,
                 "retry_after": round(exc.retry_after, 1)},
        headers={"Retry-After": str(max(1, int(exc.retry_after + 0.999)))})


# Request models.
# 璇锋眰妯″瀷
# Request models.

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str | None = None
    stream: bool = False


class RatingRequest(BaseModel):
    session_id: str = ""
    message_index: int = 0
    stars: int = Field(default=0, ge=0, le=5)


class ReactionRequest(BaseModel):
    session_id: str = ""
    message_id: str = ""
    emoji: str = "👍"
    active: bool = True


class FeedbackRequest(BaseModel):
    session_id: str = ""
    query: str = ""
    answer: str = ""
    rating: int = Field(default=0, ge=0, le=5)
    comment: str = ""


class ApproveRequest(BaseModel):
    version: int
    percent: int = 10
    name: str = "system_prompt"


class PromptActionRequest(BaseModel):
    name: str = "system_prompt"


class TokenRequest(BaseModel):
    api_key: str = Field(min_length=1)
    subject: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(default="default", min_length=1, max_length=128)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str | None = Field(default=None, max_length=256)
    tenant_id: str = Field(default="default", min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str | None = Field(default=None, max_length=256)
    display_name: str | None = Field(default=None, max_length=128)
    tenant_id: str = Field(default="default", min_length=1, max_length=128)




@app.get("/api/recommendations")
async def recommendations(
    request: Request,
    intent: str = "",
    intent_detail: str = "",
    emotion: str = "",
    emotion_intensity: int = 1,
    rag_results: str = "",  # JSON-encoded list of RAG results
    user_message: str = "",  # 用户当前问题
    assistant_reply: str = "",  # 助手回答
    limit: int = 4,
) -> dict[str, Any]:
    from agent.recommendations import recommended_questions
    from agent.recommendations_llm import recommend_questions_intelligent

    # 解析 RAG 结果
    parsed_rag = None
    if rag_results.strip():
        try:
            parsed_rag = json.loads(rag_results)
        except json.JSONDecodeError:
            parsed_rag = None

    # 优先尝试 LLM 推荐（异步），失败回退到 3 层融合规则推荐
    try:
        items = await recommend_questions_intelligent(
            user_message=user_message,
            assistant_reply=assistant_reply,
            rag_results=parsed_rag,
            intent=intent,
            intent_detail=intent_detail,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            use_llm=True,
            limit=limit,
        )
        source = "llm_multi_agent"
    except Exception as e:
        logger.warning(f"LLM 推荐失败，回退 3 层融合规则推荐: {e}")
        items = recommended_questions(
            intent=intent,
            last_intent=intent,
            intent_detail=intent_detail,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            rag_results=parsed_rag,
            user_history=None,
            limit=limit,
        )
        source = "rule_3layer_fusion"

    return {"items": items, "source": source, "user_id": _user_id_for_request(request)}


# Client IP helpers.
# 浼氳瘽褰掑睘
# Client IP helpers.

def _client_ip(request: Request) -> str:
    """Return a rate-limit/audit IP without trusting client-spoofed headers.

    ``X-Forwarded-For`` is used only behind a deliberately configured trusted
    reverse proxy.  The proxy must strip any incoming XFF header before adding
    the client chain; otherwise leave ``TRUST_PROXY`` disabled.
    """
    if _auth_env_bool("TRUST_PROXY", False):
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            candidate = fwd.split(",")[0].strip()
            if candidate:
                return candidate
    return request.client.host if request.client else "unknown"


def _session_id_for_request(request: Request) -> str:
    scheme = getattr(request.state, "auth_scheme", "")
    subject = str(getattr(request.state, "auth_subject", "") or "")
    if scheme in {"jwt", "header-fallback"} and subject:
        return f"user-{hashlib.sha256(subject.encode('utf-8')).hexdigest()[:24]}"
    if scheme == "api_key" and subject:
        return f"api-{hashlib.sha256(subject.encode('utf-8')).hexdigest()[:24]}"
    identity = _user_id_for_request(request)
    return f"anon-session-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]}"


def _owns_session(request: Request, session_id: str, *,
                  allow_unregistered: bool = False) -> bool:
    """Check session ownership for every authentication mode.

    Only ``/api/chat`` may attach an unregistered client-generated session ID;
    after the first successful turn its owner is persisted.  All read, export,
    feedback, rating, and reaction paths fail closed on an unavailable owner
    lookup and never treat anonymous/API-key traffic as globally trusted.
    """
    try:
        from agent import memory
        owner = memory.get_session_owner(session_id)
    except Exception:
        logger.warning("session ownership lookup failed", exc_info=True)
        return False
    if owner is None:
        return allow_unregistered
    return hmac.compare_digest(str(owner), _user_id_for_request(request))


@app.websocket("/api/voice/ws/{session_id}")
async def voice_websocket(websocket: WebSocket, session_id: str):
    """Authenticated voice session: JWT only, with persisted session ownership."""
    auth_header = websocket.headers.get("authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    token = token or str(websocket.query_params.get("access_token") or "").strip()
    claims = AuthMiddleware._decode_jwt(token) if token else None
    if not claims or not claims.get("sub"):
        await websocket.close(code=1008)
        return
    user_id = str(claims["sub"])
    tenant_id = str(claims.get("tenant_id") or "default")
    try:
        from agent import memory
        owner = await asyncio.to_thread(memory.get_session_owner, session_id)
    except Exception:
        logger.warning("voice session owner lookup failed: session=%s", session_id, exc_info=True)
        await websocket.close(code=1008)
        return
    if owner is None or not hmac.compare_digest(str(owner), user_id):
        await websocket.close(code=1008)
        return

    async def _voice_graph_runner(voice_session_id: str, transcript: str, *, user_id: str, tenant_id: str):
        return await runner.run(voice_session_id, transcript, user_id=user_id, tenant_id=tenant_id)

    await handle_voice_websocket(websocket, session_id, user_id, tenant_id, _voice_graph_runner)


# Root page: serve the rebuilt Vue workspace from FastAPI when built, with legacy fallback.

def _index_response() -> HTMLResponse:
    built = ROOT / "frontend" / "dist" / "index.html"
    if built.is_file():
        return HTMLResponse(built.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})
    notice = ROOT / "archive" / "legacy-frontend-7860.html"
    return HTMLResponse(notice.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
@app.get("/index.html", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    """Serve the rebuilt frontend/dist shell (falls back to archive notice)."""
    return _index_response()


@app.get("/api/catalog/models")
async def catalog_models(
    q: str = "", brand: str = "all", series: str = "all", network: str = "all",
    catalog_kind: str = "all", channel_type: str = "all",
    min_price: int | None = None, max_price: int | None = None,
    min_battery: int | None = None, wireless_only: bool = False,
    sort: str = "newest", limit: int = 60, prefer_db: bool = True,
):
    from agent.phone_catalog import query_catalog
    payload = await asyncio.to_thread(
        query_catalog, q=q, brand=brand, series=series, network=network,
        catalog_kind=catalog_kind, channel_type=channel_type, min_price=min_price,
        max_price=max_price, min_battery=min_battery, wireless_only=wireless_only,
        sort=sort, limit=limit, prefer_db=prefer_db,
    )
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/catalog/meta")
async def catalog_meta_endpoint():
    from agent.phone_catalog import catalog_meta
    payload = await asyncio.to_thread(catalog_meta)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/analytics", response_class=HTMLResponse)
async def analytics_page() -> HTMLResponse:
    path = ROOT / "templates" / "analytics.html"
    if path.is_file():
        return HTMLResponse(path.read_text(encoding="utf-8"))
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/assets/{file_path:path}")
async def vue_assets(file_path: str):
    """Serve Vue frontend built assets (*.js, *.css)."""
    target = (ROOT / "frontend" / "dist" / "assets" / file_path).resolve()
    assets_root = (ROOT / "frontend" / "dist" / "assets").resolve()
    if not str(target).startswith(str(assets_root)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/static/{file_path:path}")
async def static_file(file_path: str):
    target = (ROOT / "static" / file_path).resolve()
    static_root = (ROOT / "static").resolve()
    if not str(target).startswith(str(static_root)) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(target)


# Health and readiness endpoints.
# 鍋ュ悍 / 灏辩华 / 鎸囨爣
# Health and readiness endpoints.

@app.get("/healthz")
async def healthz() -> dict:
    """Lightweight liveness probe for Docker healthcheck and Kubernetes."""
    return {"status": "ok", "version": app.version,
            "uptime_seconds": int(time.monotonic() - APP_STARTED_AT)}


def _readiness_lock_for_current_loop() -> asyncio.Lock:
    """Return a lock bound to the current event loop."""
    global _readiness_lock, _readiness_lock_loop
    loop = asyncio.get_running_loop()
    if _readiness_lock is None or _readiness_lock_loop is not loop:
        _readiness_lock = asyncio.Lock()
        _readiness_lock_loop = loop
    return _readiness_lock


def _health_lock_for_current_loop() -> asyncio.Lock:
    """Return the health cache lock bound to the current event loop."""
    global _health_lock, _health_lock_loop
    loop = asyncio.get_running_loop()
    if _health_lock is None or _health_lock_loop is not loop:
        _health_lock = asyncio.Lock()
        _health_lock_loop = loop
    return _health_lock


def _metrics_lock_for_current_loop() -> asyncio.Lock:
    """Return the metrics cache lock bound to the current event loop."""
    global _metrics_lock, _metrics_lock_loop
    loop = asyncio.get_running_loop()
    if _metrics_lock is None or _metrics_lock_loop is not loop:
        _metrics_lock = asyncio.Lock()
        _metrics_lock_loop = loop
    return _metrics_lock


def _readiness_response(status_code: int, body: dict[str, Any], *,
                        cache_state: str, age: float = 0.0) -> JSONResponse:
    content = dict(body)
    content["cache"] = {
        "state": cache_state,
        "ttl_seconds": READINESS_CACHE_SECONDS,
        "age_seconds": round(max(0.0, age), 3),
    }
    return JSONResponse(
        status_code=status_code,
        content=content,
        headers={"Cache-Control": "no-store",
                 "X-Readiness-Cache": cache_state},
    )


async def _probe_readiness() -> tuple[int, dict[str, Any]]:
    checks: dict[str, Any] = {}
    ok = True

    def _probe(conn) -> bool:
        row = conn.execute(
            "SELECT current_database() AS db, EXISTS(SELECT 1 FROM pg_extension WHERE extname='vector') AS vector"
        ).fetchone()
        if not row or not row["vector"]:
            raise RuntimeError("pgvector extension is not available")
        return True

    try:
        await asyncio.wait_for(db_read(_probe),
                               timeout=READINESS_PROBE_TIMEOUT_SECONDS)
        checks["postgresql"] = {"ok": True, "pgvector": True}
    except Exception as exc:
        ok = False
        checks["postgresql"] = {"ok": False, "error": str(exc)}

    checks["redis"] = {"ok": _redis_available,
                       "degraded_mode": not _redis_available}
    graph_ready = runner._graph is not None or runner._async_graph is not None
    checks["graph"] = {"ok": graph_ready}
    if not graph_ready:
        ok = False
    checks["config"] = {
        "ok": bool(os.getenv("OPENAI_BASE_URL") or os.getenv("OPENAI_API_KEY")),
        "openai_base_url": bool(os.getenv("OPENAI_BASE_URL")),
        "jwt_configured": bool(os.getenv("JWT_SECRET", "").strip()),
        "api_keys_configured": bool(os.getenv("API_KEYS", "").strip()),
    }
    return (200 if ok else 503), {"ready": ok, "checks": checks}


@app.get("/readyz")
@app.get("/api/ready")
async def ready() -> JSONResponse:
    """PostgreSQL + pgvector + graph probe with a short single-flight cache."""
    global _readiness_cache
    now = time.monotonic()
    if _readiness_cache is not None:
        cached_at, status_code, body = _readiness_cache
        age = now - cached_at
        if age < READINESS_CACHE_SECONDS:
            return _readiness_response(status_code, body, cache_state="hit",
                                        age=age)

    lock = _readiness_lock_for_current_loop()
    async with lock:
        now = time.monotonic()
        if _readiness_cache is not None:
            cached_at, status_code, body = _readiness_cache
            age = now - cached_at
            if age < READINESS_CACHE_SECONDS:
                return _readiness_response(status_code, body, cache_state="hit",
                                            age=age)
        status_code, body = await _probe_readiness()
        _readiness_cache = (time.monotonic(), status_code, body)
        return _readiness_response(status_code, body, cache_state="refresh")


async def _llm_reachable(timeout: float = 3.0) -> bool:
    """Check LLM connectivity with a bounded httpx request."""
    try:
        import httpx  # type: ignore
    except Exception:
        return False
    base = os.getenv("OPENAI_BASE_URL", "http://localhost:8080").rstrip("/")
    if base.endswith("/v1"):
        models_url = base + "/models"
    else:
        models_url = base + "/v1/models"
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(models_url, headers={
                "Authorization": f"Bearer {os.getenv('OPENAI_API_KEY', 'sk-local')}"})
            return resp.status_code < 500
    except Exception:
        return False


@app.get("/api/health")
async def health() -> JSONResponse:
    """Return detailed health data with a short single-flight cache.

    This endpoint intentionally performs the relatively expensive LLM and
    analytics checks, so it must not be used as a per-request load-balancer
    probe.  The cache prevents a burst of health checks from creating one LLM
    request and one database query per caller.
    """
    global _health_cache
    now = time.monotonic()
    if _health_cache is not None:
        cached_at, body = _health_cache
        age = now - cached_at
        if age < HEALTH_CACHE_SECONDS:
            content = dict(body)
            content["cache"] = {
                "state": "hit",
                "ttl_seconds": HEALTH_CACHE_SECONDS,
                "age_seconds": round(max(0.0, age), 3),
            }
            return JSONResponse(content=content,
                                headers={"Cache-Control": "no-store",
                                         "X-Health-Cache": "hit"})

    lock = _health_lock_for_current_loop()
    async with lock:
        now = time.monotonic()
        if _health_cache is not None:
            cached_at, body = _health_cache
            age = now - cached_at
            if age < HEALTH_CACHE_SECONDS:
                content = dict(body)
                content["cache"] = {
                    "state": "hit",
                    "ttl_seconds": HEALTH_CACHE_SECONDS,
                    "age_seconds": round(max(0.0, age), 3),
                }
                return JSONResponse(content=content,
                                    headers={"Cache-Control": "no-store",
                                             "X-Health-Cache": "hit"})

        llm_ok = await _llm_reachable()
        db: dict[str, Any]
        try:
            stats = await db_read(query_analytics)
            db = {"conversations": stats["total_conversations"],
                  "total_ratings": stats["ratings"]["total"],
                  "avg_rating": stats["ratings"]["average"]}
        except Exception as exc:
            db = {"error": str(exc)}
        limiter_stats: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            limiter_stats = get_rate_limiter().get_stats()
        body = {"ok": True, "service": "LangGraph Customer Service Agent",
                "version": app.version, "port": PORT,
                "llm": {"reachable": llm_ok},
                "redis": {"available": _redis_available},
                "rate_limiter": limiter_stats,
                "background_queues": {
                    "implicit_signal": _implicit_signal_stats(),
                },
                "database_pool": pool_stats(),
                "database": db}
        _health_cache = (time.monotonic(), body)
        content = dict(body)
        content["cache"] = {
            "state": "refresh",
            "ttl_seconds": HEALTH_CACHE_SECONDS,
            "age_seconds": 0.0,
        }
        return JSONResponse(content=content,
                            headers={"Cache-Control": "no-store",
                                     "X-Health-Cache": "refresh"})


_METRICS_DASHBOARD_HTML = '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>LangGraph | Observability Dashboard</title>\n<style>\n:root{color-scheme:dark;--bg:#0b1220;--panel:#121c2e;--line:#263752;--text:#e8eef8;--muted:#91a4be;--cyan:#67e8f9;--green:#34d399;--red:#fb7185}*{box-sizing:border-box}body{margin:0;min-height:100vh;color:var(--text);font-family:Inter,system-ui,"Microsoft YaHei",sans-serif;background:radial-gradient(circle at 8% 0%,#1b4268 0,transparent 35%),linear-gradient(135deg,#0b1220,#101a30)}main{max-width:1180px;margin:auto;padding:34px 22px 48px}header{display:flex;justify-content:space-between;gap:20px;align-items:flex-start;margin-bottom:26px}h1{margin:0 0 8px;font-size:clamp(27px,4vw,42px);letter-spacing:-.04em}.subtitle,.muted,.hint{color:var(--muted)}.subtitle{margin:0;font-size:14px}.right{display:flex;gap:9px;flex-wrap:wrap;justify-content:flex-end}.badge{display:inline-block;border:1px solid #38bdf866;border-radius:999px;padding:6px 11px;font-size:12px;font-weight:700;color:#bae6fd;background:#0c4a6e99}.badge.ok{color:#a7f3d0;border-color:#10b98166;background:#064e3b99}.badge.bad{color:#fecdd3;border-color:#fb718566;background:#88133799}.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:18px}.card,.panel{background:linear-gradient(145deg,#17263eee,#101a2bee);border:1px solid var(--line);border-radius:18px;box-shadow:0 18px 55px #02061755}.card{padding:18px;min-height:124px}.title{color:#b8c6da;font-size:13px}.value{margin:12px 0 5px;font-size:30px;font-weight:800}.cyan .value{color:var(--cyan)}.green .value{color:var(--green)}.columns{display:grid;grid-template-columns:1.1fr .9fr;gap:18px;margin-bottom:18px}.panel{padding:20px}.panel h2{margin:0 0 15px;font-size:17px}.services{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}.service{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:13px;background:#0b1424aa;border:1px solid #22334f;border-radius:12px;font-size:13px}table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:11px 8px;border-bottom:1px solid #22334f}th{color:#9fb0c8;font-size:12px}code,pre{font-family:Consolas,"SFMono-Regular",monospace}code{color:#a5f3fc}details{border-top:1px solid var(--line);padding-top:14px;margin-top:17px}summary{cursor:pointer;color:#bde9f3;font-size:13px}pre{white-space:pre-wrap;word-break:break-word;max-height:430px;overflow:auto;color:#aabbd3;font-size:11px;line-height:1.55;background:#08111f;border-radius:12px;padding:14px}.footer{display:flex;justify-content:space-between;gap:12px;margin-top:17px;color:var(--muted);font-size:12px}a{color:var(--cyan);text-decoration:none}@media(max-width:820px){.grid{grid-template-columns:repeat(2,1fr)}.columns{grid-template-columns:1fr}header{flex-direction:column}.right{justify-content:flex-start}}@media(max-width:520px){main{padding:24px 14px 36px}.grid,.services{grid-template-columns:1fr}.value{font-size:27px}}\n</style></head><body><main>\n<header><div><h1>LangGraph | Observability Dashboard</h1><p class="subtitle">&#35266;&#27979;&#38754;&#26495; | PostgreSQL / pgvector | Redis | Local LLM</p></div><div class="right"><span id="status" class="badge">Loading</span><span class="badge">Auto refresh 15s</span></div></header>\n<section class="grid"><article class="card cyan"><div class="title">HTTP Requests</div><div id="requests" class="value">-</div><div id="errors" class="hint">Loading</div></article><article class="card green"><div class="title">Average Latency</div><div id="latency" class="value">-</div><div id="latencyHint" class="hint">Loading</div></article><article class="card cyan"><div class="title">LLM Calls</div><div id="llm" class="value">-</div><div id="llmHint" class="hint">Loading</div></article><article class="card green"><div class="title">Tokens / Cost</div><div id="tokens" class="value">-</div><div id="cost" class="hint">Loading</div></article></section>\n<div class="columns"><section class="panel"><h2>&#26381;&#21153;&#29366;&#24577; | Service Status</h2><div id="services" class="services"><div class="muted">Loading service status...</div></div><div class="footer"><span id="uptime">Uptime -</span><span id="families">Metric families -</span></div></section><section class="panel"><h2>&#25968;&#25454;&#19982;&#36136;&#37327; | Data Quality</h2><div class="services"><div class="service"><span>&#23545;&#35805;&#25968; | Conversations</span><strong id="conversations">-</strong></div><div class="service"><span>&#35780;&#20998;&#25968; | Ratings</span><strong id="ratings">-</strong></div><div class="service"><span>&#24179;&#22343;&#35780;&#20998; | Avg rating</span><strong id="avgRating">-</strong></div><div class="service"><span>RAG &#21629;&#20013;&#29575; | Hit ratio</span><strong id="rag">-</strong></div><div class="service"><span>&#38480;&#27969;&#20107;&#20214; | Rate limits</span><strong id="limits">-</strong></div><div class="service"><span>&#21453;&#39304;&#20107;&#20214; | Feedback</span><strong id="feedback">-</strong></div></div></section></div>\n<section class="panel"><h2>LLM Gateway | Routing / Reliability / Cache</h2><div class="services"><div class="service"><span>Fallbacks</span><strong id="fallbacks">-</strong></div><div class="service"><span>Routes</span><strong id="routes">-</strong></div><div class="service"><span>Average TTFT</span><strong id="ttft">-</strong></div><div class="service"><span>Cache hit rate</span><strong id="cache">-</strong></div><div class="service"><span>Circuit breaker open</span><strong id="breaker">-</strong></div><div class="service"><span>Attributed cost</span><strong id="attribution">-</strong></div></div></section>\n<section class="panel"><h2>&#25509;&#21475;&#35831;&#27714;&#25490;&#34892; | Top Endpoints</h2><table><thead><tr><th>Endpoint</th><th>Requests</th></tr></thead><tbody id="endpoints"><tr><td colspan="2" class="muted">Loading...</td></tr></tbody></table><details><summary>&#26597;&#30475;&#21407;&#22987; Prometheus &#25351;&#26631; | Raw metrics</summary><pre id="raw">Loading...</pre></details></section>\n<div class="footer"><span id="updated">-</span><span><a href="/api/metrics?format=prometheus">Prometheus text</a> | <a href="/api/health">Health</a> | <a href="/api/ready">Readiness</a></span></div>\n</main><script>\nconst $=id=>document.getElementById(id),fmt=n=>Number(n||0).toLocaleString("zh-CN",{maximumFractionDigits:2});\nfunction parse(t){const a=[];for(const line of t.split(/\\r?\\n/)){if(!line||line[0]==="#")continue;const m=line.match(/^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\\{([^}]*)\\})?\\s+([-+]?\\d+(?:\\.\\d+)?(?:[eE][-+]?\\d+)?|NaN|[+-]?Inf)/);if(!m)continue;const l={};for(const x of (m[2]||"").matchAll(/([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\\\.|[^"])*)"/g))l[x[1]]=x[2];const v=Number(m[3]);if(Number.isFinite(v))a.push({name:m[1],labels:l,value:v})}return a}\nconst sum=(a,n,p=()=>true)=>a.filter(x=>x.name===n&&p(x.labels)).reduce((v,x)=>v+x.value,0),badge=ok=>`<span class="badge ${ok?"ok":"bad"}">${ok?"\\u6b63\\u5e38":"\\u5f02\\u5e38"}</span>`;\nasync function refresh(){try{const [m,h,r]=await Promise.all([fetch("/api/metrics?format=prometheus"),fetch("/api/health"),fetch("/api/ready")]);const text=await m.text(),health=await h.json(),ready=await r.json(),a=parse(text);const req=sum(a,"http_requests_total"),err=sum(a,"http_requests_total",l=>Number(l.status)>=500),count=sum(a,"http_request_duration_seconds_count"),duration=sum(a,"http_request_duration_seconds_sum"),llm=sum(a,"llm_requests_total"),llmErr=sum(a,"llm_requests_total",l=>l.outcome!=="success"),input=sum(a,"llm_tokens_total",l=>l.direction==="input"),output=sum(a,"llm_tokens_total",l=>l.direction==="output"),cost=sum(a,"llm_cost_yuan_total"),attribution=sum(a,"llm_cost_attribution_yuan_total"),fallbacks=sum(a,"llm_fallback_total"),routes=sum(a,"llm_route_total"),ttftCount=sum(a,"llm_ttft_seconds_count"),ttftSum=sum(a,"llm_ttft_seconds_sum"),cacheHits=sum(a,"cache_events_total",l=>l.result==="hit"),cacheMisses=sum(a,"cache_events_total",l=>l.result==="miss"),breakerOpen=sum(a,"circuit_breaker_state",l=>true),ragQueries=sum(a,"rag_queries_total"),ragHits=sum(a,"rag_hits_total"),ragSample=a.find(x=>x.name==="rag_hit_ratio"),rag=ragSample?.value||0,limits=sum(a,"rate_limit_events_total"),feedback=sum(a,"feedback_events_total"),eps={};a.filter(x=>x.name==="http_requests_total").forEach(x=>eps[x.labels.endpoint||"unknown"]=(eps[x.labels.endpoint||"unknown"]||0)+x.value);const db=health.database||{},llmOk=!!health.llm?.reachable,dbOk=!db.error,redisOk=!!health.redis?.available,graphOk=!!ready.checks?.graph?.ok,all=llmOk&&dbOk&&redisOk&&graphOk;\n$("status").className="badge "+(all?"ok":"bad");$("status").textContent=all?"\\u7cfb\\u7edf\\u6b63\\u5e38":"\\u90e8\\u5206\\u5f02\\u5e38";$("requests").textContent=fmt(req);$("errors").textContent=`\\u9519\\u8bef ${fmt(err)} | \\u9519\\u8bef\\u7387 ${req?(err/req*100).toFixed(2):"0.00"}%`;$("latency").textContent=`${fmt(count?duration/count*1000:0)} ms`;$("latencyHint").textContent=`${fmt(count)} requests`;$("llm").textContent=fmt(llm);$("llmHint").textContent=`\\u5931\\u8d25 ${fmt(llmErr)} calls`;$("tokens").textContent=fmt(input+output);$("cost").textContent=`in ${fmt(input)} | out ${fmt(output)} | CNY ${Number(cost||0).toFixed(4)}`;$("fallbacks").textContent=fmt(fallbacks);$("routes").textContent=fmt(routes);$("ttft").textContent=ttftCount?`${fmt(ttftSum/ttftCount*1000)} ms`:"-";const cacheTotal=cacheHits+cacheMisses;$("cache").textContent=cacheTotal?`${(cacheHits/cacheTotal*100).toFixed(1)}% (${fmt(cacheHits)}/${fmt(cacheTotal)})`:"-";$("breaker").textContent=breakerOpen?"OPEN":"CLOSED";$("attribution").textContent=`CNY ${Number(attribution||0).toFixed(4)}`;$("services").innerHTML=`<div class="service"><span>FastAPI / Graph</span>${badge(graphOk)}</div><div class="service"><span>Local LLM</span>${badge(llmOk)}</div><div class="service"><span>PostgreSQL + pgvector</span>${badge(dbOk)}</div><div class="service"><span>Redis</span>${badge(redisOk)}</div>`;$("uptime").textContent=`Uptime ${fmt(health.uptime_seconds)}s`;$("families").textContent=`Metric families ${new Set(a.map(x=>x.name)).size}`;$("conversations").textContent=fmt(db.conversations);$("ratings").textContent=fmt(db.total_ratings);$("avgRating").textContent=String(db.avg_rating??"-");$("rag").textContent=ragQueries?`${(rag*100).toFixed(1)}% (${fmt(ragHits)}/${fmt(ragQueries)})`:"No data";$("limits").textContent=fmt(limits);$("feedback").textContent=fmt(feedback);$("endpoints").innerHTML=Object.entries(eps).sort((x,y)=>y[1]-x[1]).slice(0,12).map(([e,v])=>`<tr><td><code>${e.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]))}</code></td><td>${fmt(v)}</td></tr>`).join("")||\'<tr><td colspan="2" class="muted">No request data</td></tr>\';$("raw").textContent=text;$("updated").textContent=`Updated ${new Date().toLocaleString("zh-CN")} | Aggregates only; no messages or secrets`;\n}catch(e){$("status").className="badge bad";$("status").textContent="Read failed";$("updated").textContent="Metrics read failed: "+e.message}}\nrefresh();setInterval(refresh,15000);\n</script></body></html>'

_METRICS_DASHBOARD_HTML = _METRICS_DASHBOARD_HTML.replace(
    'ragQueries=sum(a,"rag_queries_total"),ragHits=sum(a,"rag_hits_total"),'
    'ragSample=a.find(x=>x.name==="rag_hit_ratio"),rag=ragSample?.value||0',
    'hasAuthoritativeQueries=a.some(x=>x.name==="rag_authoritative_queries"),'
    'hasAuthoritativeHits=a.some(x=>x.name==="rag_authoritative_hits"),'
    'ragQueries=hasAuthoritativeQueries?sum(a,"rag_authoritative_queries"):sum(a,"rag_queries_total"),'
    'ragHits=hasAuthoritativeHits?sum(a,"rag_authoritative_hits"):sum(a,"rag_hits_total"),'
    'ragSample=a.find(x=>x.name==="rag_hit_ratio"),'
    'rag=ragQueries>0?ragHits/ragQueries:(ragSample?.value||0)')


@app.get("/api/metrics")
async def metrics_endpoint(request: Request) -> Response:
    global _metrics_cache
    requested_format = request.query_params.get("format", "").lower()
    accept = request.headers.get("accept", "").lower()
    accepts_html = "text/html" in accept
    if requested_format in {"prometheus", "text", "plain"}:
        now = time.monotonic()
        if _metrics_cache is not None:
            cached_at, cached_text, cached_content_type = _metrics_cache
            age = now - cached_at
            if age < METRICS_CACHE_SECONDS:
                return PlainTextResponse(
                    cached_text, media_type=cached_content_type,
                    headers={"Cache-Control": "no-store",
                             "X-Metrics-Cache": "hit"})
        lock = _metrics_lock_for_current_loop()
        async with lock:
            now = time.monotonic()
            if _metrics_cache is not None:
                cached_at, cached_text, cached_content_type = _metrics_cache
                age = now - cached_at
                if age < METRICS_CACHE_SECONDS:
                    return PlainTextResponse(
                        cached_text, media_type=cached_content_type,
                        headers={"Cache-Control": "no-store",
                                 "X-Metrics-Cache": "hit"})
            text, content_type = metrics.render()
            _metrics_cache = (time.monotonic(), text, content_type)
            return PlainTextResponse(
                text, media_type=content_type,
                headers={"Cache-Control": "no-store",
                         "X-Metrics-Cache": "refresh"})
    if requested_format in {"html", "dashboard"} or accepts_html:
        return HTMLResponse(_METRICS_DASHBOARD_HTML)
    text, content_type = metrics.render()
    return PlainTextResponse(
        text, media_type=content_type,
        headers={"Cache-Control": "no-store"})


# Chat request guards.
# /api/chat
# Chat request guards.

def _guard_chat(message: str) -> JSONResponse | None:
    if not message:
        return JSONResponse(status_code=400,
                            content={"error": "Message cannot be empty"})
    if len(message) > 4000:
        return JSONResponse(status_code=400,
                            content={"error": "Message too long (max 4000 chars)"})
    if _prompt_scan is not None:
        result = _prompt_scan(message)
        if not result.is_safe:
            return JSONResponse(status_code=400, content={
                "error": "杈撳叆鍖呭惈涓嶅畨鍏ㄥ唴瀹癸紝宸茶鎷︽埅",
                "blocked_threats": result.threats})
    return None


def _record_implicit_signals(session_id: str, message: str) -> None:
    """Periodically inspect implicit user signals in the background."""
    if feedback_store is not None:
        with contextlib.suppress(Exception):
            feedback_store.record_repeat_question(session_id, message)


async def _record_escalation(session_id: str, message: str,
                             result: dict[str, Any]) -> None:
    if feedback_store is None:
        return
    last_reply = ""
    for r in result.get("replies", []):
        last_reply = r.get("content", last_reply)
    with contextlib.suppress(Exception):
        await asyncio.to_thread(
            feedback_store.record_escalation, session_id,
            query=message, answer=last_reply,
            reason=f"retries={result.get('retry_count', 0)}")


async def _run_with_overflow_retry(session_id: str, message: str,
                                   trace: TraceSession,
                                   idem_key: str | None,
                                   user_id: str = "",
                                    tenant_id: str = "default") -> dict[str, Any]:
    """Map a context overflow to one compression retry, then return HTTP 413."""
    try:
        return await runner.run(session_id, message, trace_session=trace,
                                idempotency_key=idem_key, user_id=user_id, tenant_id=tenant_id)
    except ContextOverflowError:
        trace.add_event("context_overflow", {"action": "compact_and_retry"})
        with contextlib.suppress(Exception):
            from agent.context_compaction import get_compactor
            get_compactor()  # 棰勭儹鍘嬬缉鍣紱graph 鑺傜偣鍦ㄩ噸璇曟椂鎵ц瀹為檯鍘嬬缉
        return await runner.run(session_id, message, trace_session=trace,
                                idempotency_key=idem_key, user_id=user_id,
                                tenant_id=tenant_id)


@app.post("/api/chat")
async def chat(request: Request, payload: ChatRequest):
    message = payload.message.strip()
    rejected = _guard_chat(message)
    if rejected is not None:
        return rejected

    session_id = _session_id_for_request(request)
    memory_user_id = _user_id_for_request(request)  # 长期记忆所属用户
    tenant_id = _tenant_for_request(request)
    metrics.record_tenant_chat(tenant_id, "request")
    if payload.session_id:
        # This is a synchronous psycopg query; never block the asyncio event
        # loop with it while other requests are streaming or waiting on timers.
        owns_requested_session = await asyncio.to_thread(
            _owns_session, request, payload.session_id,
            allow_unregistered=True)
        if not owns_requested_session:
            raise HTTPException(status_code=403,
                                detail="Session does not belong to authenticated user")
        session_id = payload.session_id

    if _pii_scan is not None:  # 启用 PII 扫描审计。
        with contextlib.suppress(Exception):
            _pii_scan(message)

# Apply layered rate limits.
    limiter = get_rate_limiter()
    user_id = getattr(request.state, "auth_subject", "") or session_id
    limiter_user_id, limiter_session_id = _rate_limit_identity(request, session_id)
    await limiter.acquire(user_id=limiter_user_id, ip=_client_ip(request),
                          session_id=limiter_session_id, tenant_id=tenant_id)

    # ── 前置 Token 日额度预检（不预占、只检查）──────────────────────────
    # 修前：预算只在最后 LLM 生成时才 reserve，超额的请求先白跑 5~7s 意图/RAG，
    # 最后收到英文 error 帧且没有 done 帧，并且全员共用一个 default 桶。
    # 现在：按用户隔离 Redis 账本 + 检索前预检，超额立刻返回中文提示和 done 帧。
    try:
        from agent.llm_gateway import get_llm_gateway
        budget_chk = await get_llm_gateway().check_daily_budget(tenant_id, user_id=memory_user_id)
    except Exception as exc:
        logger.warning("pre-flight budget check failed, allowing request with warning: %s",
                       exc, exc_info=True)
        budget_chk = {"allowed": True, "used": -1, "limit": -1, "retry_after": 0}

    if not budget_chk.get("allowed", True):
        retry_after = int(budget_chk.get("retry_after") or 3600)
        logger.warning(
            "chat quota exceeded (pre-flight): user=%s tenant=%s used=%s limit=%s",
            memory_user_id, tenant_id, budget_chk.get("used"), budget_chk.get("limit"),
        )
        metrics.record_tenant_chat(tenant_id, "quota_exceeded")
        quota_msg = "今日对话额度已用完，请明天再试，或联系客服管理员调整额度。"
        if not payload.stream:
            return JSONResponse(
                status_code=429,
                content={
                    "error": quota_msg,
                    "reason": "budget_exceeded",
                    "used": budget_chk.get("used"),
                    "limit": budget_chk.get("limit"),
                    "retry_after": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )

        async def _quota_sse():
            yield sse_format({"token": quota_msg})
            yield sse_format({
                "done": True,
                "reply_type": "quota_exceeded",
                "reason": "budget_exceeded",
                "used": budget_chk.get("used"),
                "limit": budget_chk.get("limit"),
            })
            try:
                await get_trace_writer().submit(trace)
            except Exception as exc:
                logger.warning("failed to submit quota trace: %s", exc, exc_info=True)

        return StreamingResponse(
            _quota_sse(),
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"},
        )

    idem_key = idempotency_key_from_headers(request.headers)
    trace = TraceSession(request_id=getattr(request.state, "request_id", "")
                         or uuid4().hex,
                         user_id=user_id, session_id=session_id,
                         input_text=message)
    trace.add_event("request_start", {"session_id": session_id,
                                      "stream": payload.stream,
                                      "idempotency_key": bool(idem_key)})
    _enqueue_implicit_signal(session_id, message)

    if payload.stream:
        return StreamingResponse(
            _chat_sse(request, session_id, message, trace, idem_key,
                      memory_user_id, tenant_id),
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                     "X-Accel-Buffering": "no"})

    started = time.perf_counter()
    try:
        async with limiter.concurrency(timeout=CONCURRENCY_WAIT_SECONDS):
            result = await _run_with_overflow_retry(session_id, message,
                                                    trace, idem_key,
                                                    memory_user_id, tenant_id)
        if result.get("interrupted"):
            result["reply_type"] = "escalated"
            await _record_escalation(session_id, message, result)
        metrics.record_tenant_chat(tenant_id, "success")
        return JSONResponse(result, headers={
            "X-Response-Time": f"{(time.perf_counter() - started) * 1000:.1f}ms"})
    except BudgetExceededError as exc:
        metrics.record_tenant_chat(tenant_id, "quota_exceeded")
        retry_after = max(1, int(getattr(exc, "retry_after", 60) or 60))
        return JSONResponse(status_code=429,
                            content={"error": "今日对话额度已用完，请明天再试，或联系客服管理员调整额度。",
                                     "reason": "budget_exceeded"},
                            headers={"Retry-After": str(retry_after)})
    except ContextOverflowError:
        return JSONResponse(status_code=413,
                            content={"error": "对话上下文过长，请开启新会话后再试。", "reason": "context_overflow"})
    except runner.GraphCapacityExceeded:
        metrics.record_tenant_chat(tenant_id, "busy")
        alert_service.record("chat_error", 1)
        return JSONResponse(
            status_code=503,
            content={"error": "service busy; please retry shortly"},
            headers={"Retry-After": "1"},
        )
    except TimeoutError:
        alert_service.record("chat_error", 1)
        return JSONResponse(status_code=504,
                            content={"error": "请求处理超时，请稍后再试"})
    except RateLimitExceeded:
        raise
    except Exception as exc:
        alert_service.record("chat_error", 1)
        logger.error("chat failed: %s", exc, exc_info=True)
        return JSONResponse(status_code=500,
                            content={"error": "service temporarily unavailable; please retry later"})
    finally:
        await get_trace_writer().submit(trace)


async def _chat_sse(request: Request, session_id: str, message: str,
                    trace: TraceSession,
                    idem_key: str | None,
                    user_id: str = "",
                     tenant_id: str = "default") -> AsyncIterator[str]:
    """Stream SSE events such as progress, token, done, and error.

Check request.is_disconnected() before each frame and always close the
underlying async stream in finally.
"""
    limiter = get_rate_limiter()
    gen = None
    token_emitted = False
    try:
        async with limiter.concurrency(timeout=CONCURRENCY_WAIT_SECONDS):
            gen = runner.run_stream(session_id, message, trace_session=trace,
                                    idempotency_key=idem_key, user_id=user_id,
                                    tenant_id=tenant_id)
            async for frame in gen:
                if await request.is_disconnected():
                    logger.info("SSE client disconnected; cancelling run "
                                "(session=%s)", session_id)
                    break
                if frame.get("token"):
                    token_emitted = True
                if frame.get("done") and frame.get("interrupted"):
                    frame["reply_type"] = "escalated"
                    await _record_escalation(session_id, message,
                                             {"replies": [],
                                              "retry_count": 0})
                yield sse_format(frame)
    except RateLimitExceeded as exc:
        record_rate_limit_event(exc.layer)
        yield sse_format({"error": "request rate limited; please retry later",
                          "retry_after": round(exc.retry_after, 1)})
    except BudgetExceededError:
        logger.warning("BudgetExceededError surfaced inside SSE run (post pre-flight race)")
        metrics.record_tenant_chat(tenant_id, "quota_exceeded")
        # Always terminate with a standard done frame and clear Chinese guidance.
        if not token_emitted:
            yield sse_format({"token": "今日对话额度已用完，请明天再试，或联系客服管理员调整额度。"})
        else:
            yield sse_format({"token": "\n\n（今日对话额度已用完，本次回复已停止。请明天再试。）"})
        yield sse_format({
            "done": True,
            "reply_type": "quota_exceeded",
            "reason": "budget_exceeded",
        })
    except ContextOverflowError:
        yield sse_format({"error": "对话上下文过长，请开启新会话后再试。", "reason": "context_overflow"})
    except runner.GraphCapacityExceeded:
        metrics.record_tenant_chat(tenant_id, "busy")
        alert_service.record("chat_error", 1)
        yield sse_format({
            "error": "service busy; please retry shortly",
            "retry_after": 1,
        })
    except TimeoutError:
        alert_service.record("chat_error", 1)
        yield sse_format({"error": "request timed out; please retry later"})
    except Exception as exc:
        alert_service.record("chat_error", 1)
        logger.error("SSE chat failed: %s", exc, exc_info=True)
        yield sse_format({"error": "service temporarily unavailable; please retry later"})
    finally:
        if gen is not None:
            with contextlib.suppress(Exception):
                await gen.aclose()
        await get_trace_writer().submit(trace)


# ── Async task API (Redis Streams + independent Agent Worker) ─────────
class TaskRequest(BaseModel):
    task_type: str = Field(default="agent_task", pattern="^(agent_task|ticket_summary|memory_extract)$")
    session_id: str = Field(default="", max_length=128)
    message: str = Field(default="", max_length=8000)
    user_id: str = Field(default="", max_length=128)
    timeout: float = Field(default=120.0, ge=1.0, le=300.0)
    payload: dict[str, Any] = Field(default_factory=dict)


@app.post("/api/tasks")
async def create_task(request: Request, data: TaskRequest) -> dict:
    """Enqueue a slow/complex task for an independent Agent Worker."""
    from agent.task_queue import enqueue_task, task_queue_enabled
    if not task_queue_enabled():
        raise HTTPException(status_code=503, detail="Task queue is disabled")
    tenant_id = _tenant_for_request(request)
    session_id = data.session_id or _session_id_for_request(request) or f"task-{uuid4().hex[:12]}"
    payload: dict[str, Any] = dict(data.payload or {})
    if data.task_type == "agent_task":
        if not data.message.strip():
            raise HTTPException(status_code=422, detail="message is required for agent_task")
        payload.update({
            "message": data.message.strip(),
            "session_id": session_id,
            "user_id": data.user_id or getattr(request.state, "auth_user_id", None) or "",
            "timeout": data.timeout,
            "tenant_id": tenant_id,
        })
    elif data.task_type == "memory_extract":
        payload.setdefault("session_id", session_id)
        payload.setdefault("user_id", data.user_id or getattr(request.state, "auth_user_id", None) or "")
        payload.setdefault("user_message", data.message)
    elif data.task_type == "ticket_summary":
        payload.setdefault("session_id", session_id)
    task_id = await enqueue_task(data.task_type, payload, tenant_id=tenant_id)
    if not task_id:
        raise HTTPException(status_code=503, detail="Task queue unavailable")
    metrics.record_task_queue_event("enqueued", data.task_type)
    return {"task_id": task_id, "status": "queued", "task_type": data.task_type,
            "session_id": session_id, "tenant_id": tenant_id}


@app.get("/api/tasks/{task_id}")
async def read_task(task_id: str, request: Request) -> dict:
    from agent.task_queue import get_task_status
    doc = await get_task_status(task_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Task not found")
    if str(doc.get("tenant_id") or "default") != _tenant_for_request(request):
        raise HTTPException(status_code=404, detail="Task not found")
    result_value = doc.get("result")
    try:
        parsed_result = json.loads(result_value) if result_value else None
    except Exception:
        parsed_result = result_value
    return {
        "task_id": doc.get("task_id", task_id),
        "type": doc.get("type"),
        "status": doc.get("status"),
        "result": parsed_result,
        "error": doc.get("error"),
        "worker": doc.get("worker"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


# Ratings and feedback endpoints.
# Feedback endpoints (PostgreSQL + feedback_store)
# Ratings and feedback endpoints.

@app.post("/api/rating")
async def rating(request: Request, data: RatingRequest) -> dict:
    session_id = data.session_id or _session_id_for_request(request)
    if not _owns_session(request, session_id):
        raise HTTPException(status_code=403,
                            detail="Session does not belong to authenticated user")
    await db_write(RATINGS_DDL, RATINGS_INSERT,
                   (session_id, data.message_index, data.stars,
                    datetime.now().isoformat()))
    if feedback_store is not None:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(feedback_store.record_rating, session_id,
                                    data.stars,
                                    request_id=f"msg-{data.message_index}")
    metrics.record_feedback("rating")
    return {"ok": True}


@app.post("/api/reaction")
async def reaction(request: Request, data: ReactionRequest) -> dict:
    session_id = data.session_id or _session_id_for_request(request)
    if not _owns_session(request, session_id):
        raise HTTPException(status_code=403,
                            detail="Session does not belong to authenticated user")
    await db_write(REACTIONS_DDL, REACTIONS_INSERT,
                   (session_id, data.message_id, data.emoji, int(data.active),
                    datetime.now().isoformat()))
    if feedback_store is not None:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(feedback_store.record_reaction, session_id,
                                    data.emoji, data.active,
                                    request_id=data.message_id)
    metrics.record_feedback("reaction")
    return {"ok": True}


@app.post("/api/feedback")
async def feedback(request: Request, data: FeedbackRequest) -> dict:
    session_id = data.session_id or _session_id_for_request(request)
    if not _owns_session(request, session_id):
        raise HTTPException(status_code=403,
                            detail="Session does not belong to authenticated user")
    await db_write(FEEDBACK_DDL, FEEDBACK_INSERT,
                   (session_id, data.query, data.answer, data.rating,
                    data.comment, datetime.now().isoformat()))
    if feedback_store is not None:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(feedback_store.record_feedback, session_id,
                                    data.query, data.answer, data.rating,
                                    data.comment)
    metrics.record_feedback("feedback_form")
    return {"ok": True}


# Session endpoints.
# Sessions / analytics (PostgreSQL)
# Session endpoints.

@app.get("/api/sessions")
async def sessions(request: Request, search: str = "") -> dict:
    """Return conversation sessions owned by the current user.

The response contains user_id and session summaries.  An empty search lists all
sessions visible to that identity.
"""
    from agent import memory
    user_id = _user_id_for_request(request)
    try:
        rows = await asyncio.to_thread(memory.list_user_sessions, user_id, 100)
        if search:
            s = search.strip()
            rows = [r for r in rows if s in (r.get("title") or "")]
        return {"user_id": user_id, "sessions": rows}
    except Exception as exc:
        logger.error("sessions query failed: %s", exc)
        return {"user_id": user_id, "sessions": [], "error": str(exc)}


def _session_owner(session_id: str) -> str | None:
    from agent import memory
    return memory.get_session_owner(session_id)


@app.get("/api/session/{session_id}")
async def session_detail(request: Request, session_id: str) -> dict:
# Enforce session ownership.
    owner = await asyncio.to_thread(_session_owner, session_id)
    if owner is not None and owner != _user_id_for_request(request):
        raise HTTPException(status_code=403,
                            detail="Session does not belong to authenticated user")
    if owner is None and not _owns_session(request, session_id):
        raise HTTPException(status_code=403,
                            detail="Session does not belong to authenticated user")
    try:
        return await db_read(lambda conn: query_session_detail(conn, session_id))
    except Exception as exc:
        return {"session_id": session_id, "messages": [], "error": str(exc)}


@app.get("/api/analytics")
async def analytics() -> dict:
    try:
        return await db_read(query_analytics)
    except Exception as exc:
        logger.error("analytics query failed: %s", exc)
        return {"total_conversations": 0, "avg_reply_length": 0,
                "ratings": {"total": 0, "average": 0},
                "tickets": {"total": 0, "by_priority": {}},
                "intents": {}, "emotions": {}, "error": str(exc)}

# Long-term memory endpoints.

@app.get("/api/memory")
async def memory_list(request: Request) -> dict:
    """List long-term memories for the current user.

Storage enforces user_id and tenant boundaries at the SQL layer.
"""
    user_id = _user_id_for_request(request)
    tenant = _tenant_for_request(request)
    try:
        from agent.user_memory import get_memory_store
    except Exception:
        # A dependency failure must not look like a legitimate empty memory
        # list. Keep the response shape stable while returning a 503 so the
        # client can preserve the last known-good memories and show an error.
        logger.exception("memory store unavailable")
        return JSONResponse(
            status_code=503,
            content={
                "user_id": user_id,
                "memories": [],
                "error": "\u957f\u671f\u8bb0\u5fc6\u670d\u52a1\u6682\u65f6\u4e0d\u53ef\u7528\uff0c\u8bf7\u7a0d\u540e\u91cd\u8bd5",
                "code": "memory_store_unavailable",
            },
        )
    try:
        items = await asyncio.to_thread(
            get_memory_store().list_memories, user_id, tenant)
        return {"user_id": user_id, "memories": items}
    except Exception:
        # Never convert a database/schema outage into []: that would make the
        # UI claim that the user has no memories and can hide a real failure.
        logger.exception("memory list failed")
        return JSONResponse(
            status_code=503,
            content={
                "user_id": user_id,
                "memories": [],
                "error": "\u957f\u671f\u8bb0\u5fc6\u6682\u65f6\u65e0\u6cd5\u52a0\u8f7d\uff0c\u8bf7\u7a0d\u540e\u91cd\u8bd5",
                "code": "memory_query_failed",
            },
        )


@app.post("/api/memory/backfill")
async def memory_backfill(request: Request, limit: int = 100) -> dict:
    """Fill missing pgvector embeddings for the current user's memories."""
    try:
        from agent.user_memory import get_memory_store
    except Exception:
        raise HTTPException(status_code=503, detail="memory store unavailable") from None
    user_id = _user_id_for_request(request)
    tenant = _tenant_for_request(request)
    res = await asyncio.to_thread(
        get_memory_store().backfill_missing_embeddings,
        user_id, tenant, limit)
    return {"ok": True, "user_id": user_id, **res}


@app.delete("/api/memory/{memory_id}")
async def memory_delete(request: Request, memory_id: str) -> dict:
    """Delete one long-term memory belonging to the current user."""
    try:
        from agent.user_memory import get_memory_store
    except Exception:
        raise HTTPException(status_code=503, detail="memory store unavailable") from None
    user_id = _user_id_for_request(request)
    tenant = _tenant_for_request(request)
    ok = await asyncio.to_thread(
        get_memory_store().delete_memory, user_id, memory_id, tenant)
    if not ok:
        raise HTTPException(status_code=404,
                            detail="memory not found or not owned by user")
    return {"ok": True, "deleted": memory_id}


@app.get("/api/export/{session_id}")
async def export_session(request: Request, session_id: str) -> dict:
    if not _owns_session(request, session_id):
        raise HTTPException(status_code=403,
                            detail="Session does not belong to authenticated user")
    data = await db_read(lambda conn: query_session_detail(conn, session_id))
    data["exported_at"] = datetime.now().isoformat()
    return data

# Authentication session endpoint.
# Authentication token endpoint.

@app.get("/api/auth/session")
async def auth_session(request: Request):
    if getattr(request.state, "auth_scheme", "") != "jwt":
        return JSONResponse(status_code=400,
                            content={"error": "JWT authentication is required"})
    return {"session_id": _session_id_for_request(request)}


@app.post("/api/auth/token")
async def token_exchange(data: TokenRequest):
    if not AuthMiddleware._validate_key(data.api_key):
        raise HTTPException(status_code=401, detail="Invalid bootstrap API key")
    try:
        token = AuthMiddleware.create_access_token(
            data.subject.strip(), data.tenant_id.strip() or "default")
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    sid = f"user-{hashlib.sha256(data.subject.strip().encode('utf-8')).hexdigest()[:24]}"
    return {"access_token": token, "token_type": "bearer", "session_id": sid}


# Lightweight user login, registration, and identity endpoints.

def _issue_user_token(user_id: str, tenant_id: str) -> str | None:
    """Issue a JWT when JWT_SECRET is configured; otherwise return no token."""
    try:
        from agent.auth import create_access_token
        return create_access_token(user_id, tenant=tenant_id)
    except ValueError:
        return None


@app.post("/api/auth/register")
async def auth_register(data: RegisterRequest, request: Request):
    """Create user; if username/user_id already exists, return created=False."""
    from agent import memory
    user_id = data.username.strip()
    tenant_id = data.tenant_id.strip() or "default"
    if _password_required() and not (data.password or "").strip():
        raise HTTPException(status_code=422,
                            detail="Password is required by this deployment")
    client_ip = _client_ip(request)

    # Per-IP auth rate limit (prevent mass account creation)
    retry_after = _auth_limiter.is_blocked(client_ip)
    if retry_after is not None:
        logger.warning("auth_register rate-limited for ip=%s retry_after=%.1f",
                       client_ip, retry_after)
        raise HTTPException(
            status_code=429,
            detail="Too many registration attempts. Please try again later.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    res = await asyncio.to_thread(
        memory.create_user, user_id, data.password,
        data.display_name, tenant_id)
    if not res["created"]:
        # Registration must never issue a credential for an existing account.
        # Clients should authenticate through /api/auth/login instead.
        raise HTTPException(status_code=409, detail="Username is already registered")
    # New account created -- clear any failure history for this IP
    # (successful creation means the IP is not an attacker).
    _auth_limiter.clear(client_ip)
    token = _issue_user_token(user_id, tenant_id)
    payload = {"ok": True, "user_id": user_id, "created": res["created"],
               "access_token": token, "token_type": "bearer"}
    response = JSONResponse(payload)
    if token:
        grant = await asyncio.to_thread(
            refresh_tokens.issue_refresh_token,
            user_id,
            tenant_id,
            user_agent=request.headers.get("user-agent", ""),
            client_ip=client_ip,
        )
        _set_auth_cookies(response, grant.token)
    else:
        _clear_auth_cookies(response)
    return response

@app.post("/api/auth/login")
async def auth_login(data: LoginRequest, request: Request):
    """Authenticate a user by username and password.

A successful response contains user_id and, when configured, an access JWT.
"""
    from agent import memory
    user_id = data.username.strip()
    tenant_id = data.tenant_id.strip() or "default"
    require_password = _password_required()
    if require_password and not (data.password or "").strip():
        raise HTTPException(status_code=422,
                            detail="Password is required by this deployment")
    client_ip = _client_ip(request)

    # Per-IP auth rate limit (brute-force defence)
    retry_after = _auth_limiter.is_blocked(client_ip)
    if retry_after is not None:
        logger.warning("auth_login rate-limited for ip=%s retry_after=%.1f",
                       client_ip, retry_after)
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please try again later.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    try:
        res = await asyncio.to_thread(
            memory.authenticate_user, user_id, data.password,
            allow_register=not require_password,
            require_password=require_password)
        if not res["ok"]:
            _auth_limiter.record_failure(client_ip)
            raise HTTPException(status_code=401, detail=res["reason"])
        # Successful login -- clear any failure history for this IP.
        _auth_limiter.clear(client_ip)
        token = _issue_user_token(user_id, tenant_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("auth_login failed for %s", user_id)
        raise HTTPException(status_code=500,
                            detail=f"login failed: {type(exc).__name__}: {exc}") from exc
    payload = {"ok": True, "user_id": user_id, "registered": res["registered"],
               "access_token": token, "token_type": "bearer",
               "session_id": f"user-{hashlib.sha256(user_id.encode()).hexdigest()[:24]}"}
    response = JSONResponse(payload)
    if token:
        grant = await asyncio.to_thread(
            refresh_tokens.issue_refresh_token,
            user_id,
            tenant_id,
            user_agent=request.headers.get("user-agent", ""),
            client_ip=_client_ip(request),
        )
        _set_auth_cookies(response, grant.token)
    else:
        _clear_auth_cookies(response)
    return response


@app.post("/api/auth/refresh")
async def auth_refresh(request: Request):
    if not _refresh_origin_is_allowed(request):
        raise HTTPException(status_code=403, detail="Untrusted refresh origin")
    raw_token = request.cookies.get(AUTH_REFRESH_COOKIE, "")
    if not raw_token:
        raise HTTPException(status_code=401, detail="Refresh session is missing or expired")
    try:
        grant = await asyncio.to_thread(
            refresh_tokens.rotate_refresh_token,
            raw_token,
            user_agent=request.headers.get("user-agent", ""),
            client_ip=_client_ip(request),
        )
    except ValueError as exc:
        # JWT_SECRET/pepper configuration errors are server problems, not login
        # failures. Do not rotate further credentials in this state.
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if grant is None:
        # Do not send a deletion cookie here. A second browser tab can be
        # finishing a valid rotation while this request presents the previous
        # one; deleting the cookie in that stale response would log out the
        # still-valid tab. The client will replace the cookie on the next login.
        return JSONResponse(
            status_code=401,
            content={"error": "Refresh session is missing, expired, or revoked"},
        )
    token = _issue_user_token(grant.user_id, grant.tenant_id)
    if not token:
        await asyncio.to_thread(refresh_tokens.revoke_refresh_token, grant.token)
        raise HTTPException(status_code=503, detail="Access-token signing is unavailable")
    response = JSONResponse({
        "ok": True,
        "user_id": grant.user_id,
        "tenant_id": grant.tenant_id,
        "access_token": token,
        "token_type": "bearer",
    })
    _set_auth_cookies(response, grant.token)
    return response


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    raw_token = request.cookies.get(AUTH_REFRESH_COOKIE, "")
    if raw_token:
        try:
            await asyncio.to_thread(refresh_tokens.revoke_refresh_token, raw_token)
        except Exception:
            # Logout must still clear the browser credential if PostgreSQL is
            # temporarily unavailable; the token remains short-lived server-side.
            logger.warning("refresh-token revoke failed during logout", exc_info=True)
    response = JSONResponse({"ok": True})
    _clear_auth_cookies(response)
    return response

@app.get("/api/auth/me")
async def auth_me(request: Request):
    """Return the identity associated with the current request."""
    user_id = _user_id_for_request(request)
    return {"user_id": user_id,
            "tenant_id": _tenant_for_request(request),
            "auth_scheme": getattr(request.state, "auth_scheme", "") or "anonymous",
            "authenticated": getattr(request.state, "auth_scheme", "") == "jwt"}


# Admin prompt registry guard.
# Admin prompt registry guard.
# Admin prompt registry guard.

def _admin_gate(request: Request) -> None:
    jwt_configured = bool(os.getenv("JWT_SECRET", "").strip())
    claims = None
    auth_header = request.headers.get("Authorization", "") or ""
    if auth_header.startswith("Bearer "):
        claims = AuthMiddleware._decode_jwt(auth_header[7:].strip())
    allowed, status, reason = admin_auth_status(jwt_configured, claims)
    if not allowed:
        raise HTTPException(status_code=status, detail=reason)
    if prompt_registry is None:
        raise HTTPException(status_code=503,
                            detail="prompt registry unavailable")


@app.get("/api/admin/prompts")
async def admin_prompts_list(request: Request, name: str = "system_prompt"):
    _admin_gate(request)
    status, body = await asyncio.to_thread(
        admin_prompt_action, prompt_registry, "list", {"name": name})
    return JSONResponse(status_code=status, content=body)


@app.post("/api/admin/prompts/approve")
async def admin_prompts_approve(request: Request, data: ApproveRequest):
    _admin_gate(request)
    status, body = await asyncio.to_thread(
        admin_prompt_action, prompt_registry, "approve",
        {"version": data.version, "percent": data.percent, "name": data.name})
    return JSONResponse(status_code=status, content=body)


@app.post("/api/admin/prompts/promote")
async def admin_prompts_promote(request: Request, data: PromptActionRequest):
    _admin_gate(request)
    status, body = await asyncio.to_thread(
        admin_prompt_action, prompt_registry, "promote", {"name": data.name})
    return JSONResponse(status_code=status, content=body)


@app.post("/api/admin/prompts/rollback")
async def admin_prompts_rollback(request: Request, data: PromptActionRequest):
    _admin_gate(request)
    status, body = await asyncio.to_thread(
        admin_prompt_action, prompt_registry, "rollback", {"name": data.name})
    return JSONResponse(status_code=status, content=body)

# Local development entrypoint.

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app_fastapi:app", host="0.0.0.0", port=PORT,
                workers=int(os.getenv("WORKERS", "1")),
                log_level=os.getenv("LOG_LEVEL", "info").lower())

