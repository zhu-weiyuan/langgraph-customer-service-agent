# Production hardening notes

## Scope

This note records the production safeguards around the FastAPI → runner →
LangGraph → LLM/RAG path. It distinguishes verified fixes from audit claims
that were rechecked and found to be already handled in the current code.

## Verified safeguards

| Area | Current behaviour | Primary implementation |
|---|---|---|
| Tenant isolation for Graph RAG | Graph seed and recursive traversal are restricted to the current tenant plus `public`; database errors return no graph evidence. | `agent/knowledge_graph.py` |
| Partial RAG evidence | Evidence is passed to the prompt only when both a non-empty context and hits exist. It is explicitly labeled partial, lower priority, and the model is forbidden from completing or extrapolating it. Empty/unsupported retrieval stays fail-closed. | `agent/nodes.py`, `agent/context_assembler.py` |
| Sync PostgreSQL graph execution | Synchronous `graph.invoke()` uses a dedicated bounded executor rather than asyncio’s shared default executor. A slot remains occupied until the worker truly finishes, even after an HTTP timeout. | `agent/runner.py` |
| Busy response | If all real sync-graph slots are busy beyond the short queue window, JSON and SSE chat paths return a retryable busy response rather than building an unbounded queue. | `app_fastapi.py` |
| LLM resilience | The gateway uses a persistent background loop, shared token estimation, retry-aware streaming, circuit breaking, budgeting, and trace/metrics hooks. | `agent/llm_gateway.py`, `agent/llm_client.py` |
| Session safety | JWT/refresh-token flow, authenticated session ownership checks, and PostgreSQL session persistence are part of the main API path. | `app_fastapi.py`, `agent/refresh_tokens.py`, `agent/memory.py` |

## Configuration

| Variable | Default | Meaning |
|---|---:|---|
| `SYNC_GRAPH_MAX_WORKERS` | `8` | Per-process maximum for synchronous PostgreSQL graph workers. |
| `SYNC_GRAPH_QUEUE_WAIT_SECONDS` | `10` | Maximum time a request waits for a true graph-worker slot; exhaustion produces HTTP 503 / SSE busy. |
| `GRAPH_TIMEOUT_SECONDS` | `120` | Request-level graph wait timeout. It does **not** safely kill a Python thread already running synchronous work. |

Set `SYNC_GRAPH_MAX_WORKERS` no higher than the usable PostgreSQL/checkpointer
connection budget for one application process. With multiple Uvicorn workers,
the total possible synchronous graph workers is:

```text
WORKERS × SYNC_GRAPH_MAX_WORKERS
```

## Explicit operational limits

1. Python cannot safely terminate a stuck synchronous thread. The bounded executor
   prevents a timeout from falsely releasing that capacity, but upstream calls must
   still have reasonable connect/read timeouts.
2. Executor capacity is per process. Scale workers only together with PostgreSQL,
   Redis, LLM gateway, and connection-pool capacity.
3. Graph RAG is isolated and traceable, but any relevance/quality improvement must
   be demonstrated by the A/B evaluation set rather than assumed.
4. A reverse proxy timeout should exceed `GRAPH_TIMEOUT_SECONDS` by a margin, and
   readiness/metrics endpoints should be monitored alongside PostgreSQL and Redis.

## Regression coverage

- `tests/test_knowledge_graph_tenant_isolation.py`
- `tests/test_rag_grounding.py`
- `tests/test_runner_sync_graph_pool.py`
- `tests/test_audit_regressions.py`

