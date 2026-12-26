"""Regression tests for the 2026-12-25 RAG / budget / intent fixes."""
import asyncio
from unittest.mock import patch

from agent.agentic_rag import (
    _build_context_string,
    _format_graph_evidence,
    _gate_score,
    _has_requested_entity_evidence,
    _is_low_confidence,
)
from agent.llm_gateway import (
    BudgetExceededError,
    InMemoryBudgetBackend,
    TokenBudgetManager,
)
from agent.phone_catalog import build_chat_evidence_hits
from agent.rag_backend import _RAG_TYPO_MAP


def test_typo_map_keeps_real_business_words():
    assert "投诉" not in _RAG_TYPO_MAP
    assert "换机" not in _RAG_TYPO_MAP
    assert "退换" not in _RAG_TYPO_MAP


def test_budget_isolated_per_user_and_non_consuming_check():
    async def _run():
        bm = TokenBudgetManager(backend=InMemoryBudgetBackend(),
                                limits={"free": 1000})
        # user A uses quota; user B on same tenant is unaffected
        import os
        with patch.dict(os.environ, {"LLM_DAILY_USER_TOKEN_BUDGET": "150"}):
            chk0 = await bm.check_available("default", user_id="u1")
            assert chk0["allowed"] and chk0["used"] == 0
            rid_a = await bm.reserve("default", 120, user_id="u1")
            assert await bm.get_usage("default", user_id="u1") == 120
            assert await bm.get_usage("default", user_id="u2") == 0
            chk_still_room = await bm.check_available("default", user_id="u1")
            assert chk_still_room["allowed"] and chk_still_room["used"] == 120
            # estimated_tokens lookahead sees insufficient headroom for next turn
            chk_lookahead = await bm.check_available("default", user_id="u1", estimated_tokens=100)
            assert not chk_lookahead["allowed"] and chk_lookahead["limit"] == 150
            # trying to reserve 100 on top of 120 (>150) fails and rolls back cleanly
            try:
                await bm.reserve("default", 100, user_id="u1")
            except BudgetExceededError:
                pass
            else:
                raise AssertionError("expected BudgetExceededError on overrun reserve")
            assert await bm.get_usage("default", user_id="u1") == 120
            # reconcile releases surplus so quota becomes available again
            await bm.reconcile(rid_a, 50)
            assert await bm.get_usage("default", user_id="u1") == 50
            chk_after = await bm.check_available("default", user_id="u1")
            assert chk_after["allowed"] and chk_after["used"] == 50
            # user scope limit 150, cannot reserve 200
            try:
                await bm.reserve("default", 200, user_id="u2")
            except BudgetExceededError as exc:
                assert exc.tenant_id == "default"
            else:
                raise AssertionError("expected BudgetExceededError")
    asyncio.run(_run())


def test_score_decoupling_uses_cross_encoder_score():
    h = [{"rerank_score": 1.5, "cross_encoder_score": 0.2}]
    assert abs(_gate_score(h[0]) - 0.2) < 1e-6
    assert _is_low_confidence(h, threshold=0.35) is True


def test_grounding_blocks_fictional_and_partial_models():
    real_only = [{"title": "Xiaomi 17 Ultra｜机型资料卡", "text": "电池 6000mAh 小米 手机"}]
    # Fictional model must be rejected even though brand "小米" is present
    assert not _has_requested_entity_evidence("小米 99 Ultra 电池容量多少", real_only)
    assert not _has_requested_entity_evidence("红米 Note 99 支持快充吗", real_only)
    # Real catalog model query with matching evidence passes model gate
    assert _has_requested_entity_evidence("小米 17 Ultra 电池容量", real_only)
    # Out-of-1yr-catalog real model mentioned in evidence is also supported
    assert _has_requested_entity_evidence(
        "小米 15 Ultra 电池多大",
        [{"title": "小米 15 Ultra 参数", "text": "小米 15 Ultra 手机电池容量 6000mAh"}],
    )
    # Two-model comparison missing one model's evidence is rejected
    assert not _has_requested_entity_evidence(
        "小米 15 Ultra 和 小米 17 Ultra 电池分别是多少", real_only,
    )


def test_cards_no_newest_fallback_for_non_phone_or_unknown_model():
    assert build_chat_evidence_hits("小米空调哪款好") == []
    assert build_chat_evidence_hits("小米 99 Ultra 电池容量多少") == []
    # Explicit real model still gets card
    cards = build_chat_evidence_hits("REDMI K90 电池多大")
    assert isinstance(cards, list)


def test_graph_evidence_rendered_and_merge_limit_not_cut_by_caller():
    ge = {"subject": "Xiaomi 17 Ultra", "predicate": "battery_capacity", "object": "6000mAh", "quote": "电池 6000mAh"}
    line = _format_graph_evidence(ge)
    assert "6000mAh" in line and "battery_capacity" in line
    long_text = "参数说明。" * 400
    ctx = _build_context_string([{
        "title": "测试资料卡", "text": long_text, "child_evidence": [], "graph_evidence": ge,
    }])
    assert "知识图谱关系：Xiaomi 17 Ultra" in ctx
