# -*- coding: utf-8 -*-
"""CS-04：finalize 仅在用户明确满意（satisfaction is True）时标记 resolved。

三条进入 finalize 的路径：
1. 满意收尾（satisfaction=True）           -> mark_resolved 被调用；
2. 不满意且重试耗尽（satisfaction=False）   -> 不调用；
3. 转人工（escalate=True, satisfaction=False）-> 不调用。
另补 satisfaction=None（无法判定）也不调用。
"""
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.nodes import finalize


def _state(session_id, satisfaction, **extra):
    state = {
        "session_id": session_id,
        "messages": [],
        "satisfaction": satisfaction,
        "emotion": "neutral",
        "emotion_intensity": 1,
        "suggestions": [],
    }
    state.update(extra)
    return state


def _run(state):
    with mock.patch("agent.nodes.mark_resolved") as mr, \
         mock.patch("agent.nodes._schedule_ticket_summary"):
        result = finalize(state)
    return mr, result


def test_finalize_marks_resolved_only_when_satisfied():
    mr, result = _run(_state("sat-ok", True))
    mr.assert_called_once_with("sat-ok")
    assert result["messages"]


def test_finalize_keeps_unresolved_when_dissatisfied_and_retries_exhausted():
    mr, _ = _run(_state("dissat-exhausted", False, retry_count=2))
    mr.assert_not_called()


def test_finalize_keeps_unresolved_when_escalated_to_human():
    mr, _ = _run(_state("human-escalated", False, escalate=True))
    mr.assert_not_called()


def test_finalize_keeps_unresolved_when_satisfaction_unknown():
    mr, _ = _run(_state("unknown-feedback", None))
    mr.assert_not_called()
