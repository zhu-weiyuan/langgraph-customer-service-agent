"""End-of-conversation long-term memory consolidation tests."""
import hashlib
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from langchain_core.messages import AIMessage, HumanMessage

from agent import user_memory as um
from agent.nodes import finalize


def _fake_embed(text):
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [b / 255.0 for b in digest[:8]]


def _store():
    fd, path = tempfile.mkstemp(prefix="mem-consolidate-", suffix=".db")
    os.close(fd)
    return um.MemoryStore(db_path=path, embed_fn=_fake_embed, ttl_days=30)


def test_extract_and_store_uses_llm_items_and_dedupes_batch():
    store = _store()
    messages = [
        {"role": "user", "content": "预算三千，喜欢金属边框，现在用小米14"},
        {"role": "assistant", "content": "好的，我记下了。"},
    ]

    def fake_llm(_dialogue):
        return {"memories": [
            {"content": "预算三千", "kind": "preference", "importance": 0.6},
            {"content": "喜欢金属边框", "kind": "preference", "importance": 0.6},
            {"content": "在用小米14", "kind": "fact", "importance": 0.4},
        ]}

    first = store.extract_and_store("u1", messages, source_session="s1", llm_fn=fake_llm)
    assert len(first["stored"]) == 3
    assert first["deduped"] == 0

    second = store.extract_and_store("u1", messages, source_session="s1", llm_fn=fake_llm)
    assert second["stored"] == []
    assert second["deduped"] == 3


def test_batch_redaction_matches_online_key():
    store = _store()
    raw = "我的手机13812345678坏了"
    online_id = store.add_memory("u1", raw, kind="issue", source_session="s1")
    assert online_id

    result = store.extract_and_store(
        "u1",
        [{"role": "user", "content": raw}],
        source_session="s1",
        llm_fn=lambda _d: [{"content": raw, "kind": "issue", "importance": 0.8}],
    )
    assert result["stored"] == []
    assert result["deduped"] == 1


def test_extract_memories_with_llm_parses_nested_json():
    class FakeClient:
        def chat(self, messages, temperature=None, max_tokens=None):
            return '```json\n{"memories":[{"content":"喜欢金属边框","kind":"preference","importance":0.6}]}\n```'

    with mock.patch("agent.llm_client.get_llm_client", return_value=FakeClient()):
        items = um.extract_memories_with_llm("用户: 我喜欢金属边框")
    assert len(items) == 1
    assert items[0]["content"] == "喜欢金属边框"


def _finalize_state(session_id, satisfaction, **extra):
    state = {
        "session_id": session_id,
        "user_id": "u1",
        "tenant_id": "default",
        "messages": [HumanMessage(content="你好"), AIMessage(content="您好")],
        "satisfaction": satisfaction,
        "emotion": "neutral",
        "emotion_intensity": 1,
        "suggestions": [],
    }
    state.update(extra)
    return state


def test_finalize_schedules_consolidation_once_per_session():
    with mock.patch("agent.nodes.mark_resolved"), \
         mock.patch("agent.nodes._schedule_ticket_summary"), \
         mock.patch("agent.nodes._schedule_memory_consolidation", return_value=True) as sched:
        first = finalize(_finalize_state("s1", True))
        second = finalize(_finalize_state("s1", True, memory_consolidated=True))
    assert first.get("memory_consolidated") is True
    assert not second.get("memory_consolidated")
    sched.assert_called_once()


def test_finalize_skips_mid_conversation_retry_turn():
    with mock.patch("agent.nodes.mark_resolved"), \
         mock.patch("agent.nodes._schedule_ticket_summary"), \
         mock.patch("agent.nodes._schedule_memory_consolidation", return_value=True) as sched:
        finalize(_finalize_state("s1", False, retry_count=1))
    sched.assert_not_called()
