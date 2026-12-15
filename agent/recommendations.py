"""小米 / Redmi 手机客服的智能问题推荐引擎。

推荐按三层融合：当前 RAG 证据、意图/情绪上下文、手机领域安全兜底模板。
所有兜底问题都必须属于当前知识库领域，避免旧工业设备/智能家居内容泄漏到前端。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Dict, List, Optional, Set, Tuple

# Layer 3: 手机领域推荐模板。id 稳定，便于前端埋点与历史报告关联。
_BASE_TEMPLATES: List[Dict[str, Any]] = [
    {"id": "product-catalog", "title": "查看产品系列", "text": "小米和 Redmi 目前有哪些手机系列？", "icon": "▦", "category": "product", "intent": "product_catalog", "keywords": ["小米", "Redmi", "系列", "产品"]},
    {"id": "product-compare", "title": "产品对比", "text": "小米 15 和 Redmi K80 有什么区别？", "icon": "⚖", "category": "product", "intent": "product_compare", "keywords": ["对比", "区别", "哪个"]},
    {"id": "product-recommend", "title": "产品推荐", "text": "按我的预算推荐一款小米或 Redmi 手机", "icon": "⭐", "category": "product", "intent": "product_recommend", "keywords": ["推荐", "预算", "适合"]},
    {"id": "product-specs", "title": "查看手机参数", "text": "小米 15 Ultra 的参数和价格是多少？", "icon": "▤", "category": "product", "intent": "product_specs", "keywords": ["参数", "价格", "处理器", "电池"]},
    {"id": "purchase-channel", "title": "购买渠道", "text": "小米和 Redmi 手机在哪里购买？", "icon": "🛒", "category": "purchase", "intent": "purchase_channel", "keywords": ["购买", "渠道", "官网", "门店"]},
    {"id": "promotion-tradein", "title": "优惠与换新", "text": "现在有优惠或以旧换新活动吗？", "icon": "🏷", "category": "purchase", "intent": "promotion_query", "keywords": ["优惠", "促销", "以旧换新", "活动"]},
    {"id": "order-progress", "title": "查询物流", "text": "我的手机订单什么时候能送到？", "icon": "↗", "category": "order", "intent": "order_query", "keywords": ["订单", "物流", "发货", "送到"]},
    {"id": "order-cancel", "title": "取消订单", "text": "我想取消手机订单，应该怎么操作？", "icon": "✕", "category": "order", "intent": "order_cancel", "keywords": ["取消", "订单"]},
    {"id": "order-refund", "title": "查询退款", "text": "我的退款什么时候到账？", "icon": "💰", "category": "order", "intent": "refund_query", "keywords": ["退款", "到账", "退钱"]},
    {"id": "returns", "title": "退货换货", "text": "手机不合适，怎么申请退货或换货？", "icon": "↩", "category": "after_sales", "intent": "return_query", "keywords": ["退货", "换货", "退款"]},
    {"id": "warranty", "title": "保修政策", "text": "小米手机的保修期是多久？", "icon": "◇", "category": "after_sales", "intent": "warranty_query", "keywords": ["保修", "售后", "保修期"]},
    {"id": "repair", "title": "申请维修", "text": "手机坏了，怎么申请维修？", "icon": "🔧", "category": "after_sales", "intent": "repair_service", "keywords": ["维修", "报修", "坏了"]},
    {"id": "charge-fault", "title": "充电故障", "text": "手机充不上电或充电很慢怎么办？", "icon": "⚡", "category": "troubleshooting", "intent": "charge_fault", "keywords": ["充电", "充不上", "快充", "电池"]},
    {"id": "phone-wont-start", "title": "无法开机", "text": "手机无法开机，应该如何处理？", "icon": "⏻", "category": "troubleshooting", "intent": "power_on_fault", "keywords": ["开机", "黑屏", "无法启动"]},
    {"id": "overheating", "title": "手机发热", "text": "手机发热严重，怎么排查？", "icon": "♨", "category": "troubleshooting", "intent": "overheating_fault", "keywords": ["发热", "烫", "温度"]},
    {"id": "network-fault", "title": "网络故障", "text": "手机 Wi-Fi、蓝牙或 5G 连接不上怎么办？", "icon": "⌁", "category": "troubleshooting", "intent": "network_fault", "keywords": ["WiFi", "蓝牙", "5G", "网络"]},
    {"id": "camera-fault", "title": "相机故障", "text": "手机相机打不开或拍照异常怎么办？", "icon": "▣", "category": "troubleshooting", "intent": "camera_fault", "keywords": ["相机", "拍照", "摄像头"]},
    {"id": "performance-storage", "title": "性能与存储", "text": "手机卡顿或存储空间不足怎么处理？", "icon": "◫", "category": "troubleshooting", "intent": "performance_fault", "keywords": ["卡顿", "存储", "空间", "内存"]},
    {"id": "system-update", "title": "系统更新", "text": "HyperOS 系统怎么更新？更新失败怎么办？", "icon": "⟳", "category": "system", "intent": "system_update", "keywords": ["HyperOS", "系统", "更新"]},
    {"id": "data-transfer", "title": "数据迁移", "text": "换新手机怎么迁移旧手机数据？", "icon": "⇄", "category": "account", "intent": "data_transfer", "keywords": ["换机", "数据迁移", "备份"]},
    {"id": "xiaomi-account", "title": "小米账号", "text": "小米账号无法登录或忘记密码怎么办？", "icon": "🔒", "category": "account", "intent": "account_security", "keywords": ["小米账号", "登录", "密码"]},
    {"id": "privacy-security", "title": "隐私与安全", "text": "如何设置手机隐私权限和查找手机？", "icon": "🛡", "category": "account", "intent": "privacy_security", "keywords": ["隐私", "权限", "查找手机"]},
    {"id": "invoice", "title": "发票问题", "text": "购买小米手机可以开电子发票吗？", "icon": "▧", "category": "purchase", "intent": "invoice_query", "keywords": ["发票", "开票", "电子发票"]},
    {"id": "complaint", "title": "我要投诉", "text": "我的手机售后体验很差，想要投诉", "icon": "⚠", "category": "support", "intent": "complaint", "keywords": ["投诉", "不满", "差评"]},
]

INTENT_DEFAULT_RECOMMENDATIONS: Dict[str, List[str]] = {
    "product_catalog": ["product-catalog", "product-compare", "product-recommend", "purchase-channel"],
    "product_compare": ["product-compare", "product-recommend", "product-specs", "promotion-tradein"],
    "product_recommend": ["product-recommend", "product-compare", "product-specs", "promotion-tradein"],
    "product_specs": ["product-specs", "product-compare", "product-recommend", "purchase-channel"],
    "purchase_channel": ["purchase-channel", "promotion-tradein", "product-catalog", "invoice"],
    "promotion_query": ["promotion-tradein", "purchase-channel", "product-recommend", "product-compare"],
    "order_query": ["order-progress", "order-cancel", "order-refund", "returns"],
    "order_cancel": ["order-cancel", "order-progress", "returns", "complaint"],
    "refund_query": ["order-refund", "returns", "order-progress", "complaint"],
    "return_query": ["returns", "order-refund", "warranty", "complaint"],
    "warranty_query": ["warranty", "repair", "returns", "complaint"],
    "repair_service": ["repair", "warranty", "returns", "complaint"],
    "charge_fault": ["charge-fault", "warranty", "repair", "phone-wont-start"],
    "power_on_fault": ["phone-wont-start", "charge-fault", "repair", "warranty"],
    "overheating_fault": ["overheating", "performance-storage", "warranty", "repair"],
    "network_fault": ["network-fault", "system-update", "repair", "warranty"],
    "camera_fault": ["camera-fault", "system-update", "repair", "warranty"],
    "performance_fault": ["performance-storage", "system-update", "repair", "warranty"],
    "system_update": ["system-update", "performance-storage", "network-fault", "repair"],
    "data_transfer": ["data-transfer", "xiaomi-account", "privacy-security", "product-recommend"],
    "account_security": ["xiaomi-account", "privacy-security", "data-transfer", "repair"],
    "privacy_security": ["privacy-security", "xiaomi-account", "data-transfer", "warranty"],
    "invoice_query": ["invoice", "purchase-channel", "order-progress", "promotion-tradein"],
    "complaint": ["complaint", "repair", "warranty", "returns"],
    "consult": ["product-catalog", "product-recommend", "purchase-channel", "warranty"],
}

EMOTION_RECOMMENDATIONS: Dict[str, List[str]] = {
    "angry": ["complaint", "repair", "warranty"],
    "sad": ["warranty", "repair", "complaint"],
    "anxious": ["repair", "charge-fault", "order-progress"],
    "happy": ["product-recommend", "product-catalog", "promotion-tradein"],
    "neutral": ["product-catalog", "product-recommend", "warranty", "order-progress"],
}

SOURCE_TO_RECOMMENDATIONS: Dict[str, List[str]] = {
    "product-info": ["product-catalog", "product-compare", "product-recommend", "product-specs"],
    "shipping-logistics": ["order-progress", "order-cancel", "returns"],
    "returns-refunds": ["returns", "order-refund", "complaint"],
    "warranty-service": ["warranty", "repair", "returns"],
    "troubleshooting": ["charge-fault", "phone-wont-start", "overheating", "network-fault", "repair"],
    "error-codes": ["system-update", "repair", "warranty"],
    "account-security": ["xiaomi-account", "privacy-security", "data-transfer"],
    "billing-invoices": ["invoice", "purchase-channel", "order-progress"],
    "promotions-membership": ["promotion-tradein", "product-recommend", "purchase-channel"],
    "faq": ["product-catalog", "purchase-channel", "warranty", "order-progress"],
}

# ============================================================
# Layer 1: 基于 RAG 检索结果的推荐
# ============================================================

# SOURCE_TO_RECOMMENDATIONS 在文件顶部统一定义，避免新旧模板映射分叉。


def _score_rag_recommendations(
    rag_results: Optional[List[Dict[str, Any]]],
    top_k: int = 3,
) -> List[Tuple[str, float]]:
    """从 RAG 结果中提取推荐问题并打分。

    打分逻辑：
    - 知识来源匹配：命中 SOURCE_TO_RECOMMENDATIONS 映射 → 基础分 1.0
    - 文档内容关键词匹配：文档 snippet 中包含推荐问题的 keywords → +0.3
    - 去重：同一问题只保留最高分
    """
    if not rag_results:
        return []

    scores: Dict[str, float] = {}

    for result in rag_results:
        source = result.get("source", "") or result.get("title", "")
        snippet = result.get("snippet", "") or result.get("text", "") or ""
        score = result.get("score", 0.5)

        # 1. 知识来源匹配
        for src_pattern, rec_ids in SOURCE_TO_RECOMMENDATIONS.items():
            if src_pattern in source:
                for rec_id in rec_ids:
                    scores[rec_id] = max(scores.get(rec_id, 0), 0.8 + score * 0.2)

        # 2. 内容关键词匹配
        snippet_lower = snippet.lower()
        for template in _BASE_TEMPLATES:
            rec_id = template["id"]
            for kw in template.get("keywords", []):
                if kw.lower() in snippet_lower:
                    scores[rec_id] = max(scores.get(rec_id, 0), 0.5 + score * 0.3)

    # 排序并取 Top-K
    ranked = sorted(scores.items(), key=lambda x: -x[1])[:top_k]
    return ranked


# ============================================================
# Layer 2: 基于意图 + 情绪的推荐
# ============================================================

def _score_intent_emotion_recommendations(
    intent: str = "",
    intent_detail: str = "",
    emotion: str = "",
    emotion_intensity: int = 1,
    user_history: Optional[List[str]] = None,
    top_k: int = 3,
) -> List[Tuple[str, float]]:
    """基于意图和情绪生成推荐问题并打分。

    打分逻辑：
    - 意图匹配：intent_detail 在 INTENT_DEFAULT_RECOMMENDATIONS 中 → 基础分 0.7
    - 情绪匹配：emotion 在 EMOTION_RECOMMENDATIONS 中 → 基础分 0.4
    - 用户历史去重：如果用户之前问过相关问题 → 降权 0.2
    - 情绪强度加权：高情绪强度（≥3）时，对应情绪的推荐 +0.15
    """
    scores: Dict[str, float] = {}

    # 1. 意图推荐
    # intent 是旧调用方常用的别名；intent_detail 优先保留更细粒度分类。
    effective_intent = intent_detail or intent
    if effective_intent and effective_intent in INTENT_DEFAULT_RECOMMENDATIONS:
        rec_ids = INTENT_DEFAULT_RECOMMENDATIONS[effective_intent]
        for i, rec_id in enumerate(rec_ids):
            # 排在前面的优先级更高
            base_score = 0.7 - i * 0.15
            scores[rec_id] = max(scores.get(rec_id, 0), base_score)

    # 2. 情绪推荐
    if emotion and emotion in EMOTION_RECOMMENDATIONS:
        rec_ids = EMOTION_RECOMMENDATIONS[emotion]
        for i, rec_id in enumerate(rec_ids):
            base_score = 0.4 - i * 0.1
            # 高情绪强度时加权
            if emotion_intensity >= 3:
                base_score += 0.15
            scores[rec_id] = max(scores.get(rec_id, 0), base_score)

    # 3. 用户历史去重（降权已出现过的推荐）
    if user_history:
        history_text = " ".join(user_history).lower()
        for template in _BASE_TEMPLATES:
            if template["id"] in scores:
                for kw in template.get("keywords", []):
                    if kw.lower() in history_text:
                        scores[template["id"]] *= 0.6  # 降权

    # 排序并取 Top-K
    ranked = sorted(scores.items(), key=lambda x: -x[1])[:top_k]
    return ranked


# ============================================================
# Layer 3: 兜底模板
# ============================================================

def _fallback_recommendations(
    last_intent: str = "",
    limit: int = 4,
) -> List[str]:
    """当 RAG 和意图推荐都为空时，返回通用推荐。"""
    # 没有可靠意图时也只返回当前手机客服领域的问题。
    return ["product-catalog", "product-recommend", "purchase-channel", "warranty"]


# ============================================================
# 主入口：三层融合推荐
# ============================================================

def recommended_questions(
    *,
    intent: str = "",
    last_intent: str = "",
    intent_detail: str = "",
    emotion: str = "",
    emotion_intensity: int = 1,
    rag_results: Optional[List[Dict[str, Any]]] = None,
    user_history: Optional[List[str]] = None,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """智能问题推荐主入口。

    三层融合推荐：
      Layer 1 (RAG): 基于检索结果，最高相关性
      Layer 2 (Intent+Emotion): 基于对话上下文，次高相关性
      Layer 3 (Fallback): 兜底模板

    Args:
        last_intent: 最近一次粗分类意图 (consult/complaint/chat/ending)
        intent_detail: 最近一次细分类意图 (product_catalog/charge_fault 等)
        emotion: 最近一次情绪 (neutral/angry/sad/anxious/happy)
        emotion_intensity: 情绪强度 1-5
        rag_results: RAG 检索结果列表，每项包含 source/snippet/score
        user_history: 用户历史消息列表（用于去重降权）
        limit: 返回数量 (1-5)

    Returns:
        推荐问题列表，每项包含 id/title/text/icon/category
    """
    limit = max(1, min(int(limit), 5))

    # 收集所有候选推荐及其分数
    candidate_scores: Dict[str, float] = {}
    candidate_sources: Dict[str, List[str]] = {}

    # --- Layer 1: RAG 推荐 ---
    rag_recs = _score_rag_recommendations(rag_results, top_k=3)
    for rec_id, score in rag_recs:
        candidate_scores[rec_id] = candidate_scores.get(rec_id, 0) + score * 0.6
        candidate_sources.setdefault(rec_id, []).append("rag")

    # --- Layer 2: 意图+情绪推荐 ---
    ie_recs = _score_intent_emotion_recommendations(
        intent=last_intent,
        intent_detail=intent_detail,
        emotion=emotion,
        emotion_intensity=emotion_intensity,
        user_history=user_history,
        top_k=3,
    )
    for rec_id, score in ie_recs:
        candidate_scores[rec_id] = candidate_scores.get(rec_id, 0) + score * 0.3
        candidate_sources.setdefault(rec_id, []).append("intent_emotion")

    # --- Layer 3: 兜底 ---
    fallback = _fallback_recommendations(last_intent=last_intent, limit=limit)
    for i, rec_id in enumerate(fallback):
        candidate_scores[rec_id] = candidate_scores.get(rec_id, 0) + (0.1 - i * 0.02)
        candidate_sources.setdefault(rec_id, []).append("fallback")

    # --- 合并排序，取 Top-K ---
    ranked_ids = sorted(candidate_scores.keys(), key=lambda x: -candidate_scores[x])[:limit]

    # --- 构建结果 ---
    template_map = {t["id"]: t for t in _BASE_TEMPLATES}
    results = []
    for rec_id in ranked_ids:
        template = template_map.get(rec_id)
        if template:
            results.append({
                "id": template["id"],
                "title": template["title"],
                "text": template["text"],
                "icon": template["icon"],
                "category": template["category"],
                "sources": candidate_sources.get(rec_id, []),
                "score": round(candidate_scores.get(rec_id, 0), 3),
            })

    return results


# ============================================================
# 旧接口兼容（向后兼容）
# ============================================================

def recommended_questions_legacy(
    *,
    last_intent: str = "",
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """旧接口：仅基于意图的简单排序推荐（向后兼容）。"""
    return recommended_questions(
        last_intent=last_intent,
        intent_detail="",
        emotion="",
        emotion_intensity=1,
        rag_results=None,
        user_history=None,
        limit=limit,
    )


