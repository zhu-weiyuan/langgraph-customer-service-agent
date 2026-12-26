import logging
import os
from unittest.mock import patch

from agent.llm_client import LLMClient
from agent.sentiment import analyze, clear_cache


def test_extract_json_accepts_emotion_schema():
    parsed = LLMClient._extract_json('{"emotion":"angry","intensity":4}')
    assert parsed == {"emotion": "angry", "intensity": 4}


def test_explicit_anger_is_fast_path():
    clear_cache()
    outcome = analyze("我很生气，你们这是什么处理方式？")
    assert outcome["emotion"] == "angry"
    assert outcome["intensity"] >= 4


def test_contextual_complaint_uses_model_not_keyword_only():
    clear_cache()
    with patch.dict(os.environ, {"SENTIMENT_LLM_FALLBACK_ENABLED": "1"}):
        with patch("agent.sentiment._call_llm_json", return_value={"emotion": "angry", "intensity": 4}):
            outcome = analyze("不是哥们，你失忆了吗啊，你给我整这出")
    assert outcome == {"emotion": "angry", "intensity": 4}


def test_default_neutral_fallback_does_not_call_llm():
    clear_cache()
    with patch.dict(os.environ, {"SENTIMENT_LLM_FALLBACK_ENABLED": "0"}):
        with patch("agent.sentiment._call_llm_json", side_effect=AssertionError("LLM must not be called")) as m:
            outcome = analyze("发票抬头写错了怎么办", cache_key="test:no-llm-default")
            assert m.call_count == 0
    assert outcome == {"emotion": "neutral", "intensity": 1}


def test_llm_fallback_none_logs_warning_not_silent(caplog):
    from agent.sentiment import _call_llm_json
    with caplog.at_level(logging.WARNING, logger="agent.sentiment"):
        with patch("agent.sentiment.get_llm_client") as mock_client:
            mock_client.return_value.chat_json.return_value = None
            res = _call_llm_json([{"role": "user", "content": "hi"}], "sys")
    assert res == {"emotion": "neutral", "intensity": 1}
    assert any("empty/invalid JSON" in rec.message for rec in caplog.records)


def test_operational_question_without_distress_is_not_forced_anxious():
    clear_cache()
    with patch("agent.sentiment._call_llm_json", return_value={"emotion": "neutral", "intensity": 1}):
        outcome = analyze("发票抬头写错了怎么办", cache_key="test:invoice")
    assert outcome["emotion"] == "neutral"


def test_mobile_failure_phrases_are_anxious():
    for text in (
        "手机丢了，怎么办",
        "手机发热严重正常吗",
        "手机进水了还能开机吗",
        "快递显示签收但我没收到",
        "系统更新后变卡了",
        "手机声音突然没了",
    ):
        clear_cache()
        outcome = analyze(text, cache_key=f"test:{text}")
        assert outcome["emotion"] == "anxious", text


def test_resolved_message_is_happy():
    clear_cache()
    outcome = analyze("好的没问题了", cache_key="test:resolved")
    assert outcome["emotion"] == "happy"


def test_null_intensity_does_not_crash_conversation():
    clear_cache()
    with patch.dict(os.environ, {"SENTIMENT_LLM_FALLBACK_ENABLED": "1"}):
        with patch("agent.sentiment._call_llm_json", return_value={"emotion": "angry", "intensity": None}):
            outcome = analyze("不是哥们，你失忆了吗啊，你给我整这出", cache_key="test:null-intensity")
    assert outcome["emotion"] == "angry"
    assert outcome["intensity"] == 1


def test_string_intensity_is_coerced_and_clamped():
    clear_cache()
    with patch.dict(os.environ, {"SENTIMENT_LLM_FALLBACK_ENABLED": "1"}):
        with patch("agent.sentiment._call_llm_json", return_value={"emotion": "anxious", "intensity": "9"}):
            outcome = analyze("不是哥们，你失忆了吗啊，你给我整这出", cache_key="test:str-intensity")
        assert outcome["intensity"] == 5

        clear_cache()
        with patch("agent.sentiment._call_llm_json", return_value={"emotion": "anxious", "intensity": "abc"}):
            outcome2 = analyze("不是哥们，你失忆了吗啊，你给我整这出", cache_key="test:bad-intensity")
    assert outcome2["intensity"] == 1
