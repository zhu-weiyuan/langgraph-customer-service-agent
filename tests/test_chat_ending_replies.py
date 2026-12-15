# -*- coding: utf-8 -*-
"""Unit tests for chat/ending dedicated reply path."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from unittest import mock
from langchain_core.messages import HumanMessage, AIMessage
from agent.nodes import _get_chat_ending_reply, _generate_reply_inner


def _make_state(intent, user_msg="你好", user_id="zwy"):
    return {
        "intent": intent,
        "messages": [HumanMessage(content=user_msg)],
        "session_id": "test-session-001",
        "emotion": "neutral",
        "emotion_intensity": 1,
        "retry_count": 0,
        "user_id": user_id,
    }


@mock.patch("agent.nodes.save_conversation")
def test_chat_greeting(mock_save):
    state = _make_state("chat")
    result = _generate_reply_inner(state)
    assert result["bot_reply"]
    assert "智能客服" in result["bot_reply"] or "小米" in result["bot_reply"]
    assert result["rag_results"] == []
    assert result["rag_round"] == 0
    mock_save.assert_called_once()


@mock.patch("agent.nodes.save_conversation")
def test_ending_goodbye(mock_save):
    state = _make_state("ending", user_msg="谢谢，再见")
    result = _generate_reply_inner(state)
    assert result["bot_reply"]
    assert result["rag_results"] == []
    mock_save.assert_called_once()


@mock.patch("agent.nodes.save_conversation")
def test_consult_still_calls_llm(mock_save):
    """consult intent should NOT use the shortcut path."""
    state = _make_state("consult", user_msg="小米15电池多大")
    with mock.patch("agent.nodes.build_reply_context") as mock_ctx:
        mock_ctx.return_value = {
            "context_messages": [],
            "system_prompt": "",
            "rag_info": {"hits": [], "context": "", "rounds": 1, "queries_tried": ["q1"]},
            "latest_user": "小米15电池多大",
            "token_budget": {"total": 100, "within_budget": True, "system_tokens": 50, "messages_tokens": 30, "remaining_for_output": 512},
            "compaction": mock.MagicMock(compacted=False),
            "tool_schema": [],
        }
        with mock.patch("agent.nodes._call_llm", return_value="小米15 配备 5400mAh 电池"):
            result = _generate_reply_inner(state)
    assert "小米15" in result["bot_reply"]
