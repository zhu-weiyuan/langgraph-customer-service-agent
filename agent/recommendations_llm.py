"""LLM-based multi-agent question recommendation engine.

架构：
  - 生成 Agent：正常回答用户问题（现有流程）
  - 推荐 Agent：基于对话上下文 + RAG 结果 + 意图/情绪，生成个性化后续问题

推荐 Agent 提示词工程：
  - 输入：用户问题、助手回答、RAG 检索结果、意图、情绪、对话历史
  - 输出：3-5 个个性化后续问题（JSON 格式）
  - 策略：结合用户可能关心的业务流程 + 知识库相关问题
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ============================================================
# 推荐 Agent 系统提示词
# ============================================================

RECOMMENDATION_SYSTEM_PROMPT = """你是小米手机客服的智能问题推荐助手。

任务：基于用户刚才的问题、客服的回答、RAG 检索到的相关知识、用户意图和情绪，生成 3-5 个用户最可能继续追问的后续问题。

原则：
1. 紧贴业务流程：按用户办理业务的自然顺序推荐（如：问保修→推荐换机/维修；问配网→推荐App下载/蓝牙连接）
2. 结合知识库：利用 RAG 检索到的文档片段，推荐与当前回答直接相关的细节问题
3. 情绪感知：用户愤怒/焦虑时，推荐投诉/升级人工/退换货；用户开心时，推荐产品对比/套装优惠
4. 去重：不要推荐用户刚问过或回答中已涵盖的问题
5. 个性化：根据意图类别推荐最相关的问题

输出格式（严格 JSON）：
{
  "questions": [
    {"title": "简短标题", "text": "完整问题文本", "category": "分类", "reason": "推荐理由"},
    ...
  ]
}

分类：warranty(保修售后) | troubleshooting(故障排查) | purchase(购买选购) | setup(设置配网) | account(账号安全) | promotion(促销活动) | other(其他)
"""


# ============================================================
# 简化版提示词（用于无 LLM 兜底）
# ============================================================

FALLBACK_RECOMMENDATIONS: Dict[str, List[Dict[str, str]]] = {
    "warranty": [
        {"title": "换机流程", "text": "15天内换机需要什么条件？", "category": "warranty", "reason": "保修后自然延伸"},
        {"title": "维修价格", "text": "屏幕碎了维修大概多少钱？", "category": "warranty", "reason": "常见人为损坏咨询"},
        {"title": "延保服务", "text": "小米Care+延保值得买吗？", "category": "warranty", "reason": "延保转化"},
    ],
    "troubleshooting": [
        {"title": "常见故障", "text": "手机发热严重怎么解决？", "category": "troubleshooting", "reason": "高频故障"},
        {"title": "信号问题", "text": "5G信号不好怎么办？", "category": "troubleshooting", "reason": "高频故障"},
        {"title": "电池续航", "text": "电池不耐用怎么更换？", "category": "troubleshooting", "reason": "高频故障"},
    ],
    "purchase": [
        {"title": "产品对比", "text": "小米15和15 Pro区别大吗？", "category": "purchase", "reason": "选购决策"},
        {"title": "以旧换新", "text": "旧手机能抵扣多少钱？", "category": "purchase", "reason": "促进转化"},
        {"title": "分期免息", "text": "现在买手机有免息分期吗？", "category": "promotion", "reason": "支付决策"},
    ],
    "setup": [
        {"title": "数据迁移", "text": "旧手机数据怎么迁移过来？", "category": "setup", "reason": "新机必做"},
        {"title": "小米账号", "text": "小米账号怎么注册登录？", "category": "account", "reason": "基础设置"},
        {"title": "查找手机", "text": "查找手机功能怎么开启？", "category": "account", "reason": "安全设置"},
    ],
    "account": [
        {"title": "账号安全", "text": "怎么开启双重验证？", "category": "account", "reason": "安全加固"},
        {"title": "找回密码", "text": "忘记小米账号密码怎么办？", "category": "account", "reason": "高频问题"},
        {"title": "隐私保护", "text": "怎么设置应用权限管理？", "category": "account", "reason": "隐私意识"},
    ],
    "promotion": [
        {"title": "大促时间", "text": "618双11什么时候最便宜？", "category": "promotion", "reason": "购买时机"},
        {"title": "会员权益", "text": "小米会员等级有什么用？", "category": "promotion", "reason": "会员转化"},
        {"title": "企业采购", "text": "公司批量买手机有优惠吗？", "category": "promotion", "reason": "B端转化"},
    ],
    "general": [
        {"title": "保修政策", "text": "小米手机保修期是多久？", "category": "warranty", "reason": "通用基础"},
        {"title": "售后网点", "text": "附近小米之家在哪里？", "category": "warranty", "reason": "线下服务"},
        {"title": "官方客服", "text": "人工客服电话是多少？", "category": "other", "reason": "兜底联系"},
    ],
}


def _intent_to_category(intent: str, intent_detail: str = "") -> str:
    """将意图映射到推荐分类。"""
    intent_lower = (intent or "").lower()
    detail_lower = (intent_detail or "").lower()

    if "warranty" in detail_lower or "repair" in detail_lower or "complaint" in detail_lower:
        return "warranty"
    if "troubleshoot" in detail_lower or "fault" in detail_lower or "error" in detail_lower:
        return "troubleshooting"
    if "purchase" in detail_lower or "product" in detail_lower or "compare" in detail_lower or "recommend" in detail_lower:
        return "purchase"
    if "wifi" in detail_lower or "setup" in detail_lower or "install" in detail_lower or "pair" in detail_lower:
        return "setup"
    if "account" in detail_lower or "security" in detail_lower or "password" in detail_lower:
        return "account"
    if "promotion" in detail_lower or "package" in detail_lower:
        return "promotion"

    if "warranty" in intent_lower or "repair" in intent_lower or "complaint" in intent_lower:
        return "warranty"
    if "consult" in intent_lower:
        return "general"

    return "general"


def _emotion_to_priority(emotion: str, intensity: int) -> List[str]:
    """根据情绪调整推荐优先级。"""
    if emotion in ("angry", "sad") and intensity >= 3:
        return ["warranty", "troubleshooting", "account"]  # 愤怒/难过→投诉/维修/安全
    if emotion == "anxious" and intensity >= 3:
        return ["troubleshooting", "warranty", "setup"]  # 焦急→故障/保修/设置
    if emotion == "happy":
        return ["purchase", "promotion", "setup"]  # 开心→选购/促销/设置
    return ["warranty", "troubleshooting", "purchase", "setup", "account", "promotion"]


# ============================================================
# LLM 推荐 Agent
# ============================================================

async def generate_recommendations_llm(
    *,
    user_message: str,
    assistant_reply: str,
    rag_results: Optional[List[Dict[str, Any]]] = None,
    intent: str = "",
    intent_detail: str = "",
    emotion: str = "neutral",
    emotion_intensity: int = 1,
    conversation_history: Optional[List[Dict[str, str]]] = None,
    model: str = "gpt-4o-mini",
    temperature: float = 0.3,
) -> List[Dict[str, Any]]:
    """调用 LLM 生成个性化推荐问题。

    Args:
        user_message: 用户当前问题
        assistant_reply: 助手的回答
        rag_results: RAG 检索结果
        intent: 粗分类意图
        intent_detail: 细分类意图
        emotion: 情绪
        emotion_intensity: 情绪强度 1-5
        conversation_history: 历史对话（最近 3 轮）
        model: LLM 模型
        temperature: 温度

    Returns:
        推荐问题列表，每项包含 title/text/category/reason
    """
    # 延迟导入避免循环依赖
    try:
        from agent.llm_gateway import get_gateway
    except ImportError:
        logger.warning("LLM Gateway 不可用，使用兜底推荐")
        return _generate_fallback_recommendations(intent, intent_detail, emotion, emotion_intensity)

    # 构建上下文
    rag_context = ""
    if rag_results:
        for i, r in enumerate(rag_results[:3], 1):
            source = r.get("source", r.get("title", "未知来源"))
            snippet = r.get("snippet", r.get("text", ""))[:200]
            rag_context += f"文档{i}({source}): {snippet}\n"

    history_context = ""
    if conversation_history:
        for msg in conversation_history[-3:]:
            role = "用户" if msg.get("role") == "user" else "客服"
            content = msg.get("content", "")[:150]
            history_context += f"{role}: {content}\n"

    user_prompt = f"""用户问题：{user_message}

客服回答：{assistant_reply[:500]}

RAG 检索到的相关知识：
{rag_context or "无"}

对话历史（最近3轮）：
{history_context or "无"}

用户意图：{intent_detail or intent}
用户情绪：{emotion}（强度 {emotion_intensity}/5）

请生成 3-5 个用户最可能继续追问的后续问题，输出严格 JSON 格式。"""

    gateway = get_gateway()
    try:
        response = await gateway.chat_completion(
            messages=[
                {"role": "system", "content": RECOMMENDATION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            model=model,
            temperature=temperature,
            max_tokens=800,
            response_format={"type": "json_object"},
        )
        content = response.choices[0].message.content
        data = json.loads(content)
        questions = data.get("questions", [])

        # 校验格式
        valid_questions = []
        for q in questions[:5]:
            if all(k in q for k in ("title", "text", "category", "reason")):
                valid_questions.append(q)

        if valid_questions:
            logger.info(f"LLM 推荐生成成功：{len(valid_questions)} 个问题")
            return valid_questions

    except Exception as e:
        logger.warning(f"LLM 推荐生成失败：{e}，使用兜底推荐")

    return _generate_fallback_recommendations(intent, intent_detail, emotion, emotion_intensity)


def _generate_fallback_recommendations(
    intent: str,
    intent_detail: str,
    emotion: str,
    emotion_intensity: int,
) -> List[Dict[str, Any]]:
    """基于规则的兜底推荐。"""
    category = _intent_to_category(intent, intent_detail)
    priorities = _emotion_to_priority(emotion, emotion_intensity)

    # 收集候选问题
    candidates = []

    # 1. 意图分类优先
    if category in FALLBACK_RECOMMENDATIONS:
        for q in FALLBACK_RECOMMENDATIONS[category]:
            q_copy = q.copy()
            q_copy["source"] = "intent"
            candidates.append(q_copy)

    # 2. 情绪优先分类
    for cat in priorities:
        if cat in FALLBACK_RECOMMENDATIONS and cat != category:
            for q in FALLBACK_RECOMMENDATIONS[cat]:
                q_copy = q.copy()
                q_copy["source"] = "emotion"
                candidates.append(q_copy)

    # 3. 通用兜底
    for q in FALLBACK_RECOMMENDATIONS.get("general", []):
        q_copy = q.copy()
        q_copy["source"] = "fallback"
        candidates.append(q_copy)

    # 去重（按 text）
    seen = set()
    unique = []
    for q in candidates:
        if q["text"] not in seen:
            seen.add(q["text"])
            unique.append(q)

    # 返回前 5 个
    return unique[:5]


# ============================================================
# 统一入口：三层融合（LLM + 规则 + 兜底）
# ============================================================

async def recommend_questions_intelligent(
    *,
    user_message: str = "",
    assistant_reply: str = "",
    rag_results: Optional[List[Dict[str, Any]]] = None,
    intent: str = "",
    intent_detail: str = "",
    emotion: str = "neutral",
    emotion_intensity: int = 1,
    conversation_history: Optional[List[Dict[str, str]]] = None,
    use_llm: bool = True,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """智能问题推荐主入口（供 API 调用）。

    三层策略：
      Layer 1 (LLM)：调用推荐 Agent 生成个性化问题（最智能）
      Layer 2 (规则)：基于意图+情绪的规则推荐（次智能）
      Layer 3 (兜底)：静态模板（必有输出）
    """
    limit = max(1, min(int(limit), 5))

    # Layer 1: LLM 推荐
    if use_llm:
        try:
            llm_recs = await generate_recommendations_llm(
                user_message=user_message,
                assistant_reply=assistant_reply,
                rag_results=rag_results,
                intent=intent,
                intent_detail=intent_detail,
                emotion=emotion,
                emotion_intensity=emotion_intensity,
                conversation_history=conversation_history,
            )
            if llm_recs:
                # 标准化输出格式
                for q in llm_recs:
                    q.setdefault("id", f"llm_{hash(q['text']) % 10000}")
                    q.setdefault("icon", _category_icon(q.get("category", "other")))
                    q.setdefault("score", 0.9)
                return llm_recs[:limit]
        except Exception as e:
            logger.warning(f"LLM 推荐层失败：{e}")

    # Layer 2 + 3: 规则 + 兜底
    fallback_recs = _generate_fallback_recommendations(
        intent, intent_detail, emotion, emotion_intensity
    )

    # 标准化输出
    for q in fallback_recs:
        q.setdefault("id", f"rule_{hash(q['text']) % 10000}")
        q.setdefault("icon", _category_icon(q.get("category", "other")))
        q.setdefault("score", 0.5 if q.get("source") == "intent" else 0.3)

    return fallback_recs[:limit]


def _category_icon(category: str) -> str:
    icons = {
        "warranty": "🛡",
        "troubleshooting": "🔧",
        "purchase": "🛒",
        "setup": "⚙",
        "account": "🔐",
        "promotion": "🎁",
        "other": "💡",
    }
    return icons.get(category, "💡")


# ============================================================
# 兼容旧接口（供现有 API 调用）
# ============================================================

def recommend_questions_compat(
    *,
    last_intent: str = "",
    intent_detail: str = "",
    emotion: str = "",
    emotion_intensity: int = 1,
    rag_results: Optional[List[Dict[str, Any]]] = None,
    user_history: Optional[List[str]] = None,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """兼容旧同步接口（不调用 LLM，仅规则+兜底）。"""
    limit = max(1, min(int(limit), 5))

    # 直接用规则推荐
    recs = _generate_fallback_recommendations(
        last_intent, intent_detail, emotion, emotion_intensity
    )

    for q in recs:
        q.setdefault("id", f"compat_{hash(q['text']) % 10000}")
        q.setdefault("icon", _category_icon(q.get("category", "other")))
        q.setdefault("score", 0.5)

    return recs[:limit]


# ============================================================
# 测试 / 演示
# ============================================================

if __name__ == "__main__":
    import asyncio

    async def demo():
        print("=" * 60)
        print("LLM 智能推荐演示（模拟）")
        print("=" * 60)

        # 场景 1：查询保修
        print("\n📌 场景 1: 用户查询保修期")
        recs = await recommend_questions_intelligent(
            user_message="小米15 Ultra保修期多久？",
            assistant_reply="小米15 Ultra整机保修1年，主要部件（主板、屏幕、电池、摄像头）保修2年。购买后30天内可购买延保服务，延长至2-3年。",
            rag_results=[
                {"source": "warranty-service", "snippet": "整机保修 1 年，主要部件保修 2 年", "score": 0.95},
                {"source": "warranty-service", "snippet": "延保服务可在购机后 30 天内购买", "score": 0.9},
            ],
            intent="consult",
            intent_detail="warranty_query",
            emotion="neutral",
            emotion_intensity=2,
            use_llm=False,  # 演示用兜底
        )
        for r in recs:
            print(f"  [{r['icon']}] {r['title']}: {r['text']} ({r['category']})")

        # 场景 2：配网问题
        print("\n📌 场景 2: 用户问 WiFi 配网")
        recs = await recommend_questions_intelligent(
            user_message="小米15怎么连WiFi？",
            assistant_reply="小米15支持WiFi 7，连接方法：设置→WLAN→选择网络→输入密码。注意：仅支持2.4GHz/5GHz，不支持6GHz。首次开机会引导配网。",
            rag_results=[
                {"source": "installation-guide", "snippet": "连接WiFi：设置→WLAN→选择网络→输入密码", "score": 0.92},
            ],
            intent="consult",
            intent_detail="wifi_setup",
            emotion="anxious",
            emotion_intensity=4,
            use_llm=False,
        )
        for r in recs:
            print(f"  [{r['icon']}] {r['title']}: {r['text']} ({r['category']})")

        # 场景 3：产品对比
        print("\n📌 场景 3: 用户问产品对比")
        recs = await recommend_questions_intelligent(
            user_message="小米15和Redmi K80 Pro哪个值得买？",
            assistant_reply="小米15是影像旗舰，莱卡镜头、1英寸大底、IP68、无线充电；Redmi K80 Pro是性能旗舰，骁龙8Gen3、6000mAh、120W快充、性价比高。看重拍照选小米15，看重性能续航选K80 Pro。",
            rag_results=[
                {"source": "product-info", "snippet": "小米15：莱卡影像、IP68、无线充", "score": 0.9},
                {"source": "product-info", "snippet": "Redmi K80 Pro：6000mAh、120W、性价比", "score": 0.88},
            ],
            intent="consult",
            intent_detail="product_compare",
            emotion="happy",
            emotion_intensity=3,
            use_llm=False,
        )
        for r in recs:
            print(f"  [{r['icon']}] {r['title']}: {r['text']} ({r['category']})")

        # 场景 4：投诉
        print("\n📌 场景 4: 用户投诉")
        recs = await recommend_questions_intelligent(
            user_message="手机买了三天屏幕就绿线了，太差了！",
            assistant_reply="非常抱歉给您带来不便。屏幕绿线属于硬件故障，在保修范围内。建议您申请15天换机服务，或前往小米之家免费更换屏幕。",
            rag_results=[
                {"source": "warranty-service", "snippet": "15天换机：购买后15天内非人为故障可换新", "score": 0.95},
                {"source": "warranty-service", "snippet": "屏幕非人为损坏保修1年", "score": 0.9},
            ],
            intent="complaint",
            intent_detail="complaint",
            emotion="angry",
            emotion_intensity=5,
            use_llm=False,
        )
        for r in recs:
            print(f"  [{r['icon']}] {r['title']}: {r['text']} ({r['category']})")

        print("\n" + "=" * 60)

    asyncio.run(demo())