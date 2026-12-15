from __future__ import annotations

import asyncio
import threading

import pytest

from agent import runner


def test_timed_out_sync_graph_work_keeps_its_capacity_slot(monkeypatch):
    """A request timeout cannot admit another graph while the worker still runs."""
    monkeypatch.setenv("SYNC_GRAPH_MAX_WORKERS", "1")
    monkeypatch.setenv("SYNC_GRAPH_QUEUE_WAIT_SECONDS", "0.03")
    runner._shutdown_sync_graph_executor()

    started = threading.Event()
    release = threading.Event()
    calls = 0

    def blocking_work():
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=2)
        return "done"

    async def scenario():
        loop = asyncio.get_running_loop()
        first = await runner._submit_sync_graph(loop, blocking_work)
        assert started.wait(timeout=0.5)

        # Simulate the HTTP/request timeout.  Shield avoids cancelling the
        # underlying running thread future, just like runner.run().
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(first), timeout=0.01)

        # The worker is still running, therefore a second admission is rejected
        # after the configured short queue wait instead of oversubscribing it.
        with pytest.raises(runner.GraphCapacityExceeded):
            await runner._submit_sync_graph(loop, blocking_work)
        assert calls == 1

        release.set()
        assert await asyncio.wait_for(first, timeout=1) == "done"

        third = await runner._submit_sync_graph(loop, blocking_work)
        assert await asyncio.wait_for(third, timeout=1) == "done"
        assert calls == 2

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        runner._shutdown_sync_graph_executor()
