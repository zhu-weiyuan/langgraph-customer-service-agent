# -*- coding: utf-8 -*-
"""Unit tests for emotion-driven RAG parameter adjustment.

The strategy maps (emotion, intensity) -> (min_rerank, boost_weight,
min_overlap, top_k_mult).  Search fns must accept emotion kwargs and the
final threshold values must flow into the gates.
"""
import inspect
import sys
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.rag_backend import _emotion_rag_strategy, _accepts_emotion


def test_neutral_baseline():
    s = _emotion_rag_strategy("neutral", 1)
    assert s["min_rerank"] == 0.05
    assert s["boost_weight"] == 0.3
    assert s["min_overlap"] == 0.04
    assert s["top_k_mult"] == 4


def test_happy_is_tighter():
    s = _emotion_rag_strategy("happy", 3)
    assert s["min_rerank"] >= 0.05, "happy should not lower the rerank bar"
    assert s["top_k_mult"] <= 4, "happy should keep top_k compact"


def test_angry_high_widens_recall():
    s4 = _emotion_rag_strategy("angry", 5)
    s2 = _emotion_rag_strategy("angry", 2)
    # angry 高强度应当放大召回倍数 + 提高 boost
    assert s4["top_k_mult"] >= 5
    assert s4["boost_weight"] >= 0.3
    assert s4["min_rerank"] >= s2["min_rerank"]


def test_anxious_balanced_strategy():
    s = _emotion_rag_strategy("anxious", 4)
    # anxious 不应过度放宽, 但要保证足够召回
    assert 0.03 <= s["min_rerank"] <= 0.07
    assert s["top_k_mult"] >= 4


def test_sad_lowers_threshold():
    s = _emotion_rag_strategy("sad", 4)
    # 失望的用户需要更宽松的检索门槛, 减少"答不上来"的挫败感
    assert s["min_rerank"] <= 0.05


def test_unknown_emotion_falls_back_to_neutral():
    s_known = _emotion_rag_strategy("neutral", 1)
    s_unknown = _emotion_rag_strategy("mystery", 3)
    assert s_unknown == s_known, "unknown emotions should use neutral baseline"


def test_strategy_keys_complete():
    """Every strategy must include all four required keys."""
    for emo in ("neutral", "happy", "angry", "sad", "anxious", "weird"):
        for intensity in (1, 3, 5):
            s = _emotion_rag_strategy(emo, intensity)
            for key in ("min_rerank", "boost_weight", "min_overlap", "top_k_mult"):
                assert key in s, f"{emo}/{intensity} missing {key}"
                assert isinstance(s[key], (int, float)), f"{key} must be numeric"


def test_accepts_emotion_legacy_and_new():
    """A 2-arg lambda should be detected as not accepting emotion kwargs."""
    legacy = lambda q, k: []
    assert _accepts_emotion(legacy) is False

    def new_fn(query, top_k, *, emotion="neutral", emotion_intensity=1):
        return []

    assert _accepts_emotion(new_fn) is True

    def kwargs_fn(query, top_k, **kwargs):
        return []

    assert _accepts_emotion(kwargs_fn) is True


def test_production_search_fns_accept_emotion():
    """Both real backend search functions must accept emotion kwargs."""
    from agent import rag_backend
    # Force lazy initialization paths so we can introspect the closures
    pg_search = rag_backend._get_pg_search_fn()
    hybrid_search = rag_backend._get_hybrid_search_fn()
    assert _accepts_emotion(pg_search) is True
    assert _accepts_emotion(hybrid_search) is True


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
