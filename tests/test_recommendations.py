"""Tests for the intelligent recommendation engine."""
from agent.recommendations import recommended_questions


def test_rag_results_drive_recommendations():
    """RAG 检索结果应该主导推荐排序。"""
    recs = recommended_questions(
        intent="consult",
        rag_results=[
            {"source": "troubleshooting", "snippet": "手机充不上电，检查充电器和接口", "score": 0.9},
        ],
        limit=4,
    )
    ids = [r["id"] for r in recs]
    # 故障相关的问题应该排在前面
    assert "charge-fault" in ids[:3] or "repair" in ids[:3]


def test_intent_drives_recommendations():
    """意图应该影响推荐排序。"""
    recs = recommended_questions(
        intent="consult",
        intent_detail="charge_fault",
        limit=4,
    )
    ids = [r["id"] for r in recs]
    # AGV 故障相关的问题应该优先
    assert ids[0] == "charge-fault" or ids[0] == "repair"


def test_emotion_affects_ranking():
    """高情绪强度应该提升对应情绪的推荐。"""
    recs_angry = recommended_questions(
        intent="complaint",
        emotion="angry",
        emotion_intensity=5,
        limit=4,
    )
    ids_angry = [r["id"] for r in recs_angry]

    recs_neutral = recommended_questions(
        intent="complaint",
        emotion="neutral",
        emotion_intensity=1,
        limit=4,
    )
    ids_neutral = [r["id"] for r in recs_neutral]

    # 愤怒时"我要投诉"应该排在更前面
    angry_complaint_rank = ids_angry.index("complaint") if "complaint" in ids_angry else 99
    neutral_complaint_rank = ids_neutral.index("complaint") if "complaint" in ids_neutral else 99
    assert angry_complaint_rank <= neutral_complaint_rank


def test_fallback_works():
    """没有 RAG 结果时，应该使用兜底推荐。"""
    recs = recommended_questions(
        intent="consult",
        intent_detail="order_query",
        rag_results=None,
        limit=4,
    )
    assert 1 <= len(recs) <= 5
    ids = [r["id"] for r in recs]
    assert len(ids) == len(set(ids))  # 无重复


def test_limit_is_enforced():
    """limit 参数应该被正确限制在 1~5 之间。"""
    recs_max = recommended_questions(limit=99)
    recs_min = recommended_questions(limit=0)
    assert len(recs_max) <= 5
    assert len(recs_min) >= 1


def test_legacy_interface_compatible():
    """旧接口应该向后兼容。"""
    recs = recommended_questions(last_intent="product_catalog", limit=4)
    assert 1 <= len(recs) <= 5
    ids = [r["id"] for r in recs]
    # 手机目录意图应该优先返回产品相关问题。
    product_recs = [r for r in recs if r["category"] == "product"]
    assert len(product_recs) >= 2


def test_complaint_includes_complaint_recommendation():
    """投诉场景应该包含'我要投诉'推荐。"""
    recs = recommended_questions(
        intent="complaint",
        emotion="angry",
        emotion_intensity=5,
        limit=4,
    )
    ids = [r["id"] for r in recs]
    assert "complaint" in ids
