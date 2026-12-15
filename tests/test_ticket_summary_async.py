from __future__ import annotations

import threading

from langchain_core.messages import AIMessage, HumanMessage

from agent import nodes


class _RecordingExecutor:
    def __init__(self) -> None:
        self.calls = []

    def submit(self, fn, *args):
        self.calls.append((fn, args))
        return object()


def _ending_state() -> dict:
    return {
        "session_id": "ticket-async-test",
        "messages": [
            HumanMessage(content="设备无法启动"),
            AIMessage(content="请检查急停按钮。"),
        ],
        "satisfaction": True,
        "emotion": "neutral",
        "emotion_intensity": 1,
    }


def test_finalize_returns_closing_message_without_running_ticket_generation(monkeypatch):
    """The closing response must not wait for model-backed ticket creation."""
    executor = _RecordingExecutor()
    monkeypatch.setattr(nodes, "_ticket_summary_executor", executor)
    monkeypatch.setattr(nodes, "_ticket_summary_slots", threading.BoundedSemaphore(value=1))
    monkeypatch.setattr(nodes, "mark_resolved", lambda _session_id: None)

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("ticket generation ran on the response path")

    monkeypatch.setattr(nodes, "generate_summary", fail_if_called)

    result = nodes.finalize(_ending_state())

    assert result["messages"][0].content == "很高兴能帮到您，感谢您的使用，祝您一切顺利！"
    assert len(executor.calls) == 1
    assert executor.calls[0][0] is nodes._generate_and_save_ticket_async


def test_background_ticket_failure_is_isolated_and_releases_capacity(monkeypatch):
    """A failed derived ticket task cannot break chat and must release its slot."""
    slots = threading.BoundedSemaphore(value=1)
    assert slots.acquire(blocking=False)
    monkeypatch.setattr(nodes, "_ticket_summary_slots", slots)
    monkeypatch.setattr(nodes, "generate_summary", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("LLM unavailable")))

    nodes._generate_and_save_ticket_async(
        "ticket-async-test",
        _ending_state()["messages"],
        "neutral",
        1,
        None,
    )

    assert slots.acquire(blocking=False)


def test_ticket_summary_queue_full_is_non_blocking(monkeypatch):
    """When the bounded queue is full, finalization remains successful."""
    slots = threading.BoundedSemaphore(value=1)
    assert slots.acquire(blocking=False)
    executor = _RecordingExecutor()
    monkeypatch.setattr(nodes, "_ticket_summary_slots", slots)
    monkeypatch.setattr(nodes, "_ticket_summary_executor", executor)
    monkeypatch.setattr(nodes, "mark_resolved", lambda _session_id: None)

    result = nodes.finalize(_ending_state())

    assert result["messages"][0].content
    assert executor.calls == []
