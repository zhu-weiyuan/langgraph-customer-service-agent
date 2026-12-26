"""MacBERT 在线意图分类接入测试：高置信走模型、低置信/失败回退 LLM、领域规则仍生效。"""
import importlib.util
import sys
from pathlib import Path
from unittest import mock

import pytest
from langchain_core.messages import HumanMessage

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import intent_classifier
from agent.intent_classifier import IntentPrediction, classify_intent_macbert
from agent.nodes import _identify_intent_inner


def _state(text: str) -> dict:
    return {
        "messages": [HumanMessage(content=text)],
        "session_id": "macbert-online-session",
        "user_id": "tester",
    }


def test_macbert_high_confidence_skips_llm():
    with mock.patch(
        "agent.nodes.classify_intent_macbert",
        return_value=IntentPrediction(intent="ending", confidence=0.92),
    ), mock.patch(
        "agent.nodes._call_llm_json",
        side_effect=AssertionError("LLM should not be called when MacBERT is confident"),
    ), mock.patch(
        "agent.nodes.sentiment_analyze",
        return_value={"emotion": "neutral", "intensity": 1},
    ):
        result = _identify_intent_inner(_state("再见"))
    assert result["intent"] == "ending"
    assert result["ending"] is True


def test_macbert_low_confidence_falls_back_to_llm():
    with mock.patch(
        "agent.nodes.classify_intent_macbert",
        return_value=None,
    ), mock.patch(
        "agent.nodes._call_llm_json",
        return_value={"intent": "complaint", "ending": False},
    ) as llm_call, mock.patch(
        "agent.nodes.sentiment_analyze",
        return_value={"emotion": "negative", "intensity": 3},
    ):
        result = _identify_intent_inner(_state("手机充不进电，要退货"))
    llm_call.assert_called_once()
    assert result["intent"] == "complaint"


def test_macbert_chat_still_overridden_by_business_rule():
    with mock.patch(
        "agent.nodes.classify_intent_macbert",
        return_value=IntentPrediction(intent="chat", confidence=0.95),
    ), mock.patch(
        "agent.nodes.sentiment_analyze",
        return_value={"emotion": "neutral", "intensity": 1},
    ):
        result = _identify_intent_inner(_state("你给我推荐啊。"))
    assert result["intent"] == "consult"
    assert result["intent_detail"] == "product_recommend"
    assert result["ending"] is False


def test_backend_llm_returns_none(monkeypatch):
    monkeypatch.setenv("INTENT_CLASSIFIER_BACKEND", "llm")
    intent_classifier.reset_intent_classifier()
    assert classify_intent_macbert("你好") is None


def test_missing_checkpoint_returns_none(monkeypatch, tmp_path):
    monkeypatch.setenv("INTENT_CLASSIFIER_BACKEND", "macbert")
    monkeypatch.setenv("INTENT_MACBERT_MODEL_DIR", str(tmp_path / "no-such-model"))
    intent_classifier.reset_intent_classifier()
    assert classify_intent_macbert("你好") is None


@pytest.mark.skipif(
    not (importlib.util.find_spec("torch") and importlib.util.find_spec("transformers")),
    reason="torch/transformers not installed",
)
def test_real_checkpoint_predicts_ending(monkeypatch):
    ckpt = ROOT / "eval" / "reports" / "intent_macbert_checkpoint"
    if not ckpt.is_dir():
        pytest.skip("MacBERT checkpoint not present")
    monkeypatch.setenv("INTENT_CLASSIFIER_BACKEND", "macbert")
    monkeypatch.setenv("INTENT_MACBERT_MODEL_DIR", str(ckpt))
    monkeypatch.setenv("INTENT_MACBERT_MIN_CONFIDENCE", "0.5")
    monkeypatch.setenv("INTENT_MACBERT_DEVICE", "cpu")
    intent_classifier.reset_intent_classifier()
    try:
        pred = classify_intent_macbert("再见")
        assert pred is not None
        assert pred.intent == "ending"
        assert pred.confidence >= 0.5
    finally:
        intent_classifier.reset_intent_classifier()
