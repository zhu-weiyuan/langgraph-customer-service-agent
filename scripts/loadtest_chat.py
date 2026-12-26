from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from collections import Counter
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:7861"
OUT = Path("eval/reports/loadtest_mock_local_20261223.json")

def pct(values, p):
    if not values:
        return None
    vals = sorted(values)
    rank = (len(vals) - 1) * p
    lo, hi = math.floor(rank), math.ceil(rank)
    if lo == hi:
        return round(vals[lo], 2)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (rank - lo), 2)

RUN_ID = str(int(time.time()))

async def one_chat(client, vu, seq, stream=False, session_id=None):
    payload = {
        "message": f"你好，我想咨询空调不制冷的问题，压测请求 {vu}-{seq}",
        "session_id": session_id or f"loadtest-{RUN_ID}-{vu}-{seq}",
        "stream": stream,
    }
    headers = {"X-User-Id": f"loadtest-{RUN_ID}-user-{vu}"}
    started = time.perf_counter()
    status = None
    error = None
    done = False
    try:
        if not stream:
            r = await client.post(BASE + "/api/chat", json=payload, headers=headers)
            status = r.status_code
            if status != 200:
                error = r.text[:180]
            else:
                done = True
        else:
            async with client.stream("POST", BASE + "/api/chat", json=payload, headers=headers) as r:
                status = r.status_code
                if status != 200:
                    error = (await r.aread()).decode("utf-8", "replace")[:180]
                else:
                    async for line in r.aiter_lines():
                        if line.startswith("data:"):
                            try:
                                obj = json.loads(line[5:].strip())
                                if obj.get("done"):
                                    done = True
                            except Exception:
                                pass
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:180]
    elapsed_ms = (time.perf_counter() - started) * 1000
    return {"status": status, "elapsed_ms": elapsed_ms, "error": error, "done": done}

async def run_level(concurrency, duration, stream=False):
    limits = httpx.Limits(max_connections=max(200, concurrency * 2), max_keepalive_connections=max(100, concurrency))
    timeout = httpx.Timeout(60.0, connect=5.0)
    results = []
    async with httpx.AsyncClient(limits=limits, timeout=timeout, trust_env=False) as client:
        start = time.perf_counter()
        deadline = start + duration
        async def worker(vu):
            seq = 0
            # One stable session per virtual user: matches multi-turn production
            # traffic and avoids measuring session-creation overhead on every call.
            session_id = f"loadtest-{RUN_ID}-{'sse' if stream else 'json'}-c{concurrency}-vu{vu}"
            while time.perf_counter() < deadline:
                res = await one_chat(client, vu, seq, stream=stream, session_id=session_id)
                results.append(res)
                seq += 1
        await asyncio.gather(*[worker(v) for v in range(concurrency)])
        wall = time.perf_counter() - start
    elapsed = [r["elapsed_ms"] for r in results]
    success = sum(1 for r in results if r["status"] == 200 and (not stream or r["done"]))
    statuses = Counter("transport_error" if r["status"] is None else str(r["status"]) for r in results)
    errors = [r["error"] for r in results if r["error"]]
    summary = {
        "concurrency": concurrency,
        "stream": stream,
        "duration_seconds": duration,
        "completed": len(results),
        "success": success,
        "success_rate": round(success / len(results), 4) if results else 0,
        "qps": round(success / wall, 2) if wall > 0 else 0,
        "observed_rps_all": round(len(results) / wall, 2) if wall > 0 else 0,
        "wall_seconds": round(wall, 2),
        "statuses": dict(statuses),
        "latency_ms": {
            "avg": round(statistics.fmean(elapsed), 2) if elapsed else None,
            "p50": pct(elapsed, 0.50),
            "p95": pct(elapsed, 0.95),
            "p99": pct(elapsed, 0.99),
            "max": round(max(elapsed), 2) if elapsed else None,
        },
        "sample_errors": errors[:5],
    }
    return summary

async def main():
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "base_url": BASE,
        "server": "1 uvicorn process, native async graph, mock LLM delay=500ms, mock embedding, pgvector + rule rerank, Redis limiter/cache/trace, MAX_CONCURRENT_REQUESTS=64",
        "rate_limits": "relaxed for capacity test; production config is global 500rps / tenant 50rps / user 2rps / session 1rps",
        "levels": [],
    }
    # Single global warmup (imports, DB pool, prompt registry, JIT).
    async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
        warm = await one_chat(client, 999, 0, stream=False,
                              session_id=f"loadtest-{RUN_ID}-warmup")
        report["warmup"] = {"status": warm["status"], "elapsed_ms": round(warm["elapsed_ms"], 2),
                            "error": warm["error"]}
        print(f"warmup status={warm['status']} elapsed={warm['elapsed_ms']:.0f}ms", flush=True)
    for c in [1, 4, 8, 16, 32, 64]:
        s = await run_level(c, 15, stream=False)
        report["levels"].append(s)
        print(f"JSON c={c:>2} qps={s['qps']:>6} ok={s['success_rate']:.3f} p95={s['latency_ms']['p95']}ms statuses={s['statuses']}", flush=True)
    for c in [8, 16, 32]:
        s = await run_level(c, 15, stream=True)
        report["levels"].append(s)
        print(f"SSE  c={c:>2} qps={s['qps']:>6} ok={s['success_rate']:.3f} p95={s['latency_ms']['p95']}ms statuses={s['statuses']}", flush=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    report["run_id"] = RUN_ID
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("saved", OUT)

if __name__ == "__main__":
    asyncio.run(main())
