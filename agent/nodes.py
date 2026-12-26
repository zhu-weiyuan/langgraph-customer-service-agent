"""
节点函数 - LangGraph 智能客服 Agent (本地 LLM via llama.cpp)

新流程：
1. 用户提问 → bot 回复（不问满意度）
2. 用户继续问 → bot 继续回答
3. 用户表示结束（"再见"、"谢谢"、"好了"）→ 才问满意度
4. 满意 → 结束语；不满意 → 重试或转人工
"""

import asyncio
import contextvars
import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from .domain.command_policy import build_command_plan
from .domain.intent_parser import parse_intent
from .intent_classifier import classify_intent_macbert
from .multi_agent import build_multi_agent_plan
from .token_estimator import (
    estimate_messages_tokens as _estimate_messages_tokens,
)
from .token_estimator import (
    estimate_tokens as _unified_estimate_tokens,
)

logger = logging.getLogger("agent.nodes")

# Bound by runner.run_stream() for the graph worker that owns this request.
# Only reply generation writes token events; the runner forwards them immediately as SSE.
_stream_queue = None
_stream_queue_local = threading.local()
# Async graph execution runs in the request event loop, so the per-request
# event queue is propagated with a ContextVar instead of thread-local state.
_stream_queue_var: contextvars.ContextVar = contextvars.ContextVar(
    "cs_stream_queue", default=None)


def _active_stream_queue():
    return (_stream_queue_var.get() or getattr(_stream_queue_local, "queue", None)
            or _stream_queue)


def _emit_stream_event(event: dict[str, Any]) -> None:
    stream_queue = _active_stream_queue()
    if stream_queue is not None:
        with suppress(Exception):
            if hasattr(stream_queue, "put_nowait"):
                # Works for both queue.Queue (sync path) and asyncio.Queue.
                stream_queue.put_nowait(dict(event))
            else:
                stream_queue.put(dict(event))


def _emit_stream_progress(stage: str) -> None:
    _emit_stream_event({"progress": stage})


# ── Token 预算管理 ────────────────────────────────────────
MAX_INPUT_TOKENS = 120_000     # 模型上下文上限（留余量）
RESERVED_OUTPUT_TOKENS = 5120   # 预留给输出的 Token
MAX_SYSTEM_PROMPT_CHARS = 8000 # System prompt 最大字符数

# ============================================================
# History Recall Query Detection (JavaGuide Context Engineering)
# ============================================================

def _is_history_recall_query(user_message: str) -> bool:
    """判断用户是否在询问之前的对话内容（历史回忆类查询）。
    
    这类查询应该跳过 RAG，直接从 conversation history 中查找答案。
    
    Args:
        user_message: 用户消息内容
        
    Returns:
        True if the query is asking about previous conversation content
        
    Examples:
        >>> _is_history_recall_query("我刚才问你的订单问题")
        True
        >>> _is_history_recall_query("你刚才说了什么？")
        True
        >>> _is_history_recall_query("订单物流什么时候到？")
        False
    """
    # Time-reference keywords indicating past conversation
    time_keywords = [
        '刚才', '刚刚', '之前', '之前说的', '之前我问的', '上次', '上回',
        '你说的', '你刚说', '你之前说', '你说过', '我记得', '记得吗',
        '失忆', '忘了', '忘记了', '不记得', '想不起来',
    ]

    # Memory-reference patterns
    memory_patterns = [
        ('刚才', True), ('刚刚', True), ('之前', True), ('之前说', True),
        ('之前问', True), ('上次', True), ('上回', True), ('你说的', True),
        ('你刚说', True), ('你之前说', True), ('你说过', True), ('我记得', True),
        ('记得吗', True), ('失忆', True), ('忘了吗', True), ('忘记了', True),
    ]

    message_lower = user_message.lower()

    # Check for explicit time/memory references
    for keyword in time_keywords:
        if keyword in message_lower:
            # Additional check: should be a question or recall request
            question_indicators = ['什么', '哪', '哪些', '谁', '为什么', '怎么', '吗', '呢', '？', '?']
            has_question = any(ind in message_lower for ind in question_indicators)

            # If contains time reference and appears to be asking something, it's likely a history recall
            if has_question or len(user_message) < 30:  # Short queries are often follow-ups
                return True

    # Pattern matching for common recall phrases
    for pattern, is_recall in memory_patterns:
        if pattern in message_lower:
            return is_recall

    return False

# ============================================================
# Node timing middleware (LangGraph best practice: monitor node latency)
# ============================================================

_node_timings: dict[str, deque] = {}  # bounded samples per node


def _time_node(node_name: str):
    """Context manager that tracks execution time per node.

    Usage:
        with _time_node('identify_intent'):
            ...  # node logic
    """
    import contextlib
    @contextlib.contextmanager
    def timer():
        t0 = time.time()
        try:
            yield
        finally:
            elapsed = time.time() - t0
            _node_timings.setdefault(node_name, deque(maxlen=1000)).append(elapsed)
            count = len(_node_timings[node_name])
            avg = sum(_node_timings[node_name]) / count
            logger.info("node=%s elapsed_ms=%.0f avg_ms=%.0f count=%s", node_name, elapsed * 1000, avg * 1000, count)
            if record_node_duration is not None:
                with suppress(Exception):
                    record_node_duration(node_name, elapsed)
    return timer()


def get_node_timings() -> dict[str, dict[str, float]]:
    """Return aggregated timing stats for all nodes."""
    stats = {}
    for name, times in _node_timings.items():
        stats[name] = {
            'count': len(times),
            'avg_ms': sum(times) / len(times) * 1000,
            'max_ms': max(times) * 1000,
            'min_ms': min(times) * 1000,
        }
    return stats


def reset_node_timings() -> None:
    """Clear all timing data."""
    _node_timings.clear()

# RAG integration (legacy)
# Agentic RAG — LLM-driven retrieval loop
from .agentic_rag import agentic_rag
from .json_parsing import parse_json_object
from .llm_gateway import GatewayRequest, get_gateway_context, get_llm_gateway

# Multi-turn memory
from .memory import (
    build_memory_context,
    mark_resolved,
    save_conversation,
)

# Sentiment analysis integration
from .sentiment import analyze as sentiment_analyze
from .sentiment import get_tone_adjustment

# Dialogue summary
from .summary import generate_summary

try:
    from .metrics import record_node_duration, record_rag_query
except Exception:  # metrics must never make chat unavailable
    record_rag_query = None
    record_node_duration = None

# Context Compaction — 对话历史压缩（替代简单截断）
from .context_compaction import get_compactor
from .response_sanitizer import (
    StreamingCitationFilter,
    strip_citation_markers,
)

# Security: prompt injection defense
from .security.prompt_guard import reinforce_system_prompt

# Base system prompt (without security layer)
_BASE_SYSTEM_PROMPT = """你是一个专业的智能客服助手，服务于"小米科技"公司。
公司产品：小米手机（小米数字旗舰系列、MIX Fold 折叠屏、Civi 轻薄系列）、Redmi 手机（K 性能旗舰、中端系列、入门系列）、小米云服务。

你的职责：
1. 友好地回答用户关于小米/Redmi 手机的咨询（参数、选购、对比、价格）
2. 处理用户投诉、售后问题（保修、换机、维修、退换货），保持耐心和同理心
3. 解答设置配网问题（数据迁移、小米账号、WiFi/蓝牙、查找手机）
4. 如果是闲聊，礼貌回应并引导到产品话题

回复要求：
- 用中文回复
- 语气自然、亲切，像一个真人客服
- 根据用户的问题给出有针对性的回答，不要模板化
- 如果用户投诉，先道歉再解决问题
- 如果不确定，诚实说不知道，不要编造信息
- 优先使用下方参考资料中的信息回答产品相关问题
- 不要在回复中出现 [1]、[2]、[3] 等引用编号或【1】这类标记，参考资料只作为你内部的回答依据"""

# Security-hardened system prompt with anti-injection instructions
SYSTEM_PROMPT = reinforce_system_prompt(_BASE_SYSTEM_PROMPT)

# RAG-enhanced system prompt template (uses hardened base)
RAG_SYSTEM_PROMPT_TEMPLATE = SYSTEM_PROMPT + """

{rag_context}
以上资料由 Agentic RAG 系统智能检索而来，已针对你的问题进行了多轮优化。
请基于以上参考资料回答用户问题。如果参考资料中没有相关信息，诚实说明你不确定。"""

# 引用纪律：防幻觉 + 防错引（Faithfulness / Citation Accuracy 加固）
RAG_SYSTEM_PROMPT_TEMPLATE += """

回答纪律（必须遵守）：
- 回答中的每个事实点都必须能在上方参考资料中找到依据，禁止补充资料之外的信息
- 不要输出 [1]、[2]、[3] 等引用编号或【1】这类标记；参考资料只作为你内部依据，直接自然回答
- 如果某条资料与问题无关或你未使用它，不要提及或引用它
- 不确定或资料缺失时，直接说"这个我暂时无法确认"，不要编造"""


def _call_llm(messages: list[dict], system: str = SYSTEM_PROMPT,
              max_tokens: int = 512, *, stream: bool = False) -> str:
    """Call the model gateway and forward every provider token in stream mode."""
    full_messages: list[dict] = []
    if system:
        full_messages.append({"role": "system", "content": system})
    full_messages.extend(messages or [])
    scoped = get_gateway_context()
    request = GatewayRequest(
        messages=full_messages,
        scene=str(scoped.get("scene") or "chat"),
        tenant_id=str(scoped.get("tenant_id") or "default"),
        user_id=scoped.get("user_id"),
        trace_id=str(scoped.get("trace_id") or ""),
        idempotency_key=scoped.get("idempotency_key"),
        max_output_tokens=max_tokens,
        metadata={"prompt_version": "chat-v1"},
    )
    gateway = get_llm_gateway()
    if not stream:
        return strip_citation_markers(gateway.chat_sync(request).content)
    _emit_stream_progress("generating")
    parts: list[str] = []
    citation_filter = StreamingCitationFilter()
    for token in gateway.stream_sync(request):
        cleaned = citation_filter.feed(str(token or ""))
        if not cleaned:
            continue
        parts.append(cleaned)
        _emit_stream_event({"token": cleaned})
    tail = citation_filter.flush()
    if tail:
        parts.append(tail)
        _emit_stream_event({"token": tail})
    return "".join(parts)


def _call_llm_json(
    messages: list[dict], system: str, max_tokens: int = 256, *,
    scene: str = "intent_classification", required_keys: tuple[str, ...] = (),
) -> dict:
    """Use the gateway for a structured node response, then decode one JSON object."""
    full_messages: list[dict] = []
    if system:
        full_messages.append({"role": "system", "content": system})
    full_messages.extend(messages or [])
    scoped = get_gateway_context()
    request = GatewayRequest(
        messages=full_messages,
        scene=scene,
        tenant_id=str(scoped.get("tenant_id") or "default"),
        user_id=scoped.get("user_id"),
        trace_id=str(scoped.get("trace_id") or ""),
        idempotency_key=scoped.get("idempotency_key"),
        max_output_tokens=max_tokens,
        metadata={"prompt_version": "structured-node-v1"},
    )
    try:
        response = get_llm_gateway().chat_sync(request)
    except Exception:
        logger.warning("structured LLM node call failed: scene=%s", scene, exc_info=True)
        return {}
    return parse_json_object(response.content, required_keys=required_keys) or {}


# ============================================================
# 意图识别（包含对话结束检测）
# ============================================================

INTENT_SYSTEM = """你是一个意图分类器。分析用户消息，判断其意图。

返回严格的 JSON 格式（不要任何其他文字）：
{"intent": "consult", "ending": false}

意图类型（intent 只能取下面四个英文小写值之一，不要输出其他词）：
- "consult"：产品咨询、功能询问、技术支持
- "complaint"：投诉、抱怨、退款、退货、差评
- "chat"：打招呼、闲聊（如"你好"、"hi"、"在吗"）
- "ending"：用户想结束对话（"再见"、"谢谢"、"好了"、"没问题了"、"bye"、"thanks"、"that's all"）

"ending" 字段只有在 intent 为 "ending" 时才为 true，否则为 false。
注意："谢谢"单独出现 = ending；"谢谢但是..." = 不是 ending（还有问题）。"""


def identify_intent(state: dict[str, Any]) -> dict[str, Any]:
    """意图识别节点 — 使用本地 LLM 进行意图分类 + 情感分析。"""
    with _time_node('identify_intent'):
        return _identify_intent_inner(state)


def _identify_intent_inner(state: dict[str, Any]) -> dict[str, Any]:
    messages = state.get('messages', [])

    user_message = ''
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            user_message = msg.content
            break

    if not user_message:
        return {'intent': 'consult', 'ending': False, 'emotion': 'neutral', 'emotion_intensity': 1}

    # Intent classification: MacBERT serves the four-class intent when enabled
    # and confident; otherwise fall back to the LLM classifier. The business
    # domain parser and rule guard below stay unchanged either way.
    intent_source = "llm"
    intent_confidence = None
    macbert_pred = classify_intent_macbert(user_message)
    if macbert_pred is not None:
        result = {
            "intent": macbert_pred.intent,
            "ending": macbert_pred.intent == "ending",
        }
        intent_source = "macbert"
        intent_confidence = macbert_pred.confidence
    else:
        result = _call_llm_json(
            [{"role": "user", "content": user_message}],
            INTENT_SYSTEM,
            scene="intent_classification",
            required_keys=("intent",),
        )

    # Keep the legacy four-class intent because current RAG, analytics and
    # historical data depend on it.  The deterministic domain parser supplies
    # the business-level intent/slots separately and never turns LLM output
    # into a write action.
    intent = result.get('intent', 'consult')
    if intent not in {"consult", "complaint", "chat", "ending"}:
        intent = "consult"
    ending = bool(result.get('ending', False) or intent == "ending")
    domain = parse_intent(user_message, llm_hint=result.get("intent_detail"),
                          llm_slots=result.get("slots"))
    # The small LLM classifier occasionally labels short/implicit business
    # requests such as "你给我推荐啊。" as chat/ending.  Deterministic domain
    # rules already matched a concrete phone-service intent (e.g. 推荐 ->
    # product_recommend), so trust that business signal and do not let the
    # fast chat/ending reply bypass RAG/LLM generation.
    if domain.source.startswith("rule:") and intent in {"chat", "ending"}:
        intent = "complaint" if domain.intent == "complaint" else "consult"
        ending = False
    command_plan = build_command_plan(domain)
    multi_agent_plan = build_multi_agent_plan(
        message=user_message, domain_intent=domain.intent, slots=domain.slots,
        command_plan=command_plan.to_dict(),
    )

    # Sentiment analysis (lightweight — cached per message)
    sentiment = sentiment_analyze(user_message, cache_key=state.get('session_id', '') + user_message[:30])
    emotion = sentiment.get('emotion', 'neutral')
    intensity = sentiment.get('intensity', 1)

    logger.info("intent classified: session=%s intent=%s ending=%s source=%s confidence=%s",
                state.get("session_id", ""), intent, ending, intent_source,
                "n/a" if intent_confidence is None else f"{intent_confidence:.3f}")
    logger.debug("sentiment classified: session=%s emotion=%s intensity=%s",
                 state.get("session_id", ""), emotion, intensity)

    return {
        'intent': intent,
        'intent_detail': domain.intent,
        'slots': domain.slots,
        'command_plan': command_plan.to_dict(),
        'ending': ending,
        'emotion': emotion,
        'emotion_intensity': intensity,
        'multi_agent_plan': multi_agent_plan,
    }


# ============================================================
# 回复生成
# ============================================================

def estimate_tokens(text: str) -> int:
    """兼容旧调用点，统一委托给 ``agent.token_estimator``。

    Token 预算、网关用量记录和上下文组装必须采用同一套估算规则；
    统一入口会优先使用 tiktoken，暂不可用时安全地降级为 CJK/英文启发式估算。
    """
    return _unified_estimate_tokens(text)


def estimate_total_tokens(messages: list, system_prompt: str) -> dict[str, Any]:
    """估算整个请求的 Token 用量（与统一估算器保持一致）。

    ``messages_tokens`` 包含角色、分隔符等每条消息的结构性开销，因此它
    比单纯将 content 相加更接近实际模型请求的输入长度。
    """
    system_tokens = _unified_estimate_tokens(system_prompt)
    messages_tokens = _estimate_messages_tokens(messages)
    total = system_tokens + messages_tokens
    remaining = MAX_INPUT_TOKENS - total - RESERVED_OUTPUT_TOKENS

    return {
        'system_tokens': system_tokens,
        'messages_tokens': messages_tokens,
        'total': total,
        'within_budget': total <= MAX_INPUT_TOKENS - RESERVED_OUTPUT_TOKENS,
        'remaining_for_output': remaining,
    }


def _trim_messages(messages: list, keep_last: int = 10) -> list:
    """Trim message list to prevent unbounded growth in checkpointer state.

    LangGraph best practice (docs.langchain.com/oss/python/langgraph/add-memory):
    Long conversations pose a challenge — full history may not fit inside an LLM's
    context window, and most LLMs perform poorly over long contexts. This function
    keeps the last N message pairs (user+assistant), preserving recency while
    reducing state bloat in checkpoints.

    Args:
        messages: Full message list from state
        keep_last: Number of recent message pairs to keep (default 10 = 20 messages)

    Returns:
        Trimmed message list
    """
    if len(messages) <= keep_last * 2:
        return messages
    # Keep the last N pairs — preserves the most recent conversation context
    return messages[-keep_last * 2:]


def _trim_messages_by_tokens(messages: list, max_tokens: int) -> list:
    """按 Token 预算裁剪消息，从最旧的开始删。

    Args:
        messages: 完整消息列表
        max_tokens: 最大允许的 Token 数

    Returns:
        裁剪后的消息列表（保证总 Token <= max_tokens）
    """
    if not messages:
        return messages

    # 与 request 预算使用完全相同的“内容 + 消息结构开销”估算方式。
    total = _estimate_messages_tokens(messages)

    if total <= max_tokens:
        return messages

    # 从最旧的开始删，直到满足预算
    trimmed = list(messages)
    while len(trimmed) > 2 and total > max_tokens:
        removed = trimmed.pop(0)
        removed_tokens = _estimate_messages_tokens([removed])
        total -= removed_tokens

    logger.info(f"[Token Trim] {len(messages)} -> {len(trimmed)} messages ({total} tokens <= {max_tokens})")
    return trimmed


# ============================================================
# Shared reply context builder (used by both graph nodes and streaming API)
# ============================================================

from .context_assembler import ContextAssembler


def build_reply_context(
    messages: list,
    intent: str = 'consult',
    user_query: str = '',
    session_id: str = '',
    emotion: str = 'neutral',
    emotion_intensity: int = 1,
    retry_count: int = 0,
    state: dict = None,
    user_id: str = '',
    need_rag: bool | None = None,
    registry=None,
) -> dict[str, Any]:
    """Build context for reply generation (shared between graph node and streaming API).

    Token 预算管理流程：
    1. Context Compaction — 如果对话过长，用 LLM 压缩早期消息为摘要
    2. 估算当前消息 + system prompt 的总 Token
    3. 如果超出预算，按 Token 裁剪（从最旧的消息开始删）
    4. 确保预留 RESERVED_OUTPUT_TOKENS 给模型输出

    Returns a dict with:
      - context_messages: compacted conversation history as dicts
      - system_prompt: full system prompt with RAG + memory + tone adjustment + compaction summary
      - rag_info: Agentic RAG result dict or None
      - latest_user: last user message text
      - token_budget: Token 预算信息（用于可观测性）
      - compaction: Context Compaction 结果
    """
    # ── Step 1: Context Compaction ──────────────────────────────
    _emit_stream_progress("assembling_context")
    compactor = get_compactor()
    compaction = compactor.maybe_compact(messages, session_id=session_id)

    if compaction.compacted:
        logger.info("context compacted: session=%s old_messages=%s new_messages=%s tokens_saved=%s",
                    session_id, compaction.old_count, compaction.new_count, compaction.tokens_saved)
    elif compaction.summary:
        logger.debug("using cached context summary: session=%s summary_chars=%s",
                     session_id, len(compaction.summary))

    trimmed = compaction.messages
    context_messages = []
    for msg in trimmed:
        if isinstance(msg, HumanMessage):
            context_messages.append({"role": "user", "content": msg.content})
        elif isinstance(msg, AIMessage):
            context_messages.append({"role": "assistant", "content": msg.content})

    # Extract latest user message
    latest_user = user_query
    if not latest_user:
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                latest_user = msg.content
                break

    # --- Agentic RAG: LLM-driven retrieval with adaptive re-search ---
    rag_context = ""
    rag_info = None
    partial_rag_info = None
    effective_need_rag = (intent == 'consult') if need_rag is None else bool(need_rag)
    if effective_need_rag and latest_user:
        _emit_stream_progress("retrieving_knowledge")
        current_state = state or {}
        rag_info = agentic_rag(
            latest_user, max_rounds=2,
            tenant_id=current_state.get("tenant_id", "default") or "default",
            emotion=emotion or "neutral",
            emotion_intensity=int(emotion_intensity or 1),
            history_messages=context_messages,
        )
        if record_rag_query is not None:
            with suppress(Exception):
                record_rag_query(bool(rag_info.get('hits') or rag_info.get('context')))
        rag_context = rag_info.get('context', '')
        if isinstance(rag_info, dict) and not rag_info.get("sufficient"):
            partial_context = str(rag_info.get("context") or "").strip()
            partial_hits = rag_info.get("hits") or []
            if partial_context and isinstance(partial_hits, (list, tuple)) and partial_hits:
                partial_rag_info = dict(rag_info)
                partial_rag_info["evidence_status"] = "partial"
        if rag_context:
            sections = rag_context.count('###')
            logger.info("agentic rag completed: session=%s sections=%s rounds=%s sufficient=%s query_count=%s",
                        session_id, sections, rag_info.get("rounds"), rag_info.get("sufficient"),
                        len(rag_info.get("queries_tried") or []))
        else:
            logger.info("agentic rag found no sufficient evidence: session=%s", session_id)

    # Use ContextAssembler to manage full component integration
    assembler = ContextAssembler(registry=registry)

    # Prepare state-like structure for assembler input
    assembler_state = {
        "messages": trimmed,
        "task_goal": "Provide helpful customer support",  # Could be dynamic
        "constraints": [],  # e.g. compliance rules
        "memory_summary": build_memory_context(user_id or session_id) if (user_id or session_id) else None,
        "rag_results": (
            [rag_info] if rag_info and rag_info.get("sufficient")
            else ([partial_rag_info] if partial_rag_info else [])
        ),
        "available_tools": []  # No tools currently used in this agent
    }

    # Assemble final context using the progressive assembly pipeline
    bundle = assembler.assemble(
        state=assembler_state,
        user_message=latest_user,
        session_id=session_id
    )

    # Extract structured components from bundle
    context_messages = bundle.messages[1:]  # Exclude first system message
    system_prompt = bundle.messages[0]["content"]
    tool_schema = list(bundle.tool_schema)

    # Apply the sentiment-aware tone guidance after the shared context
    # assembler has built the system prompt.  This keeps the rule in one
    # place for both the normal graph path and the SSE path; previously
    # get_tone_adjustment was imported but never applied, so angry/anxious
    # turns silently used the neutral tone.
    tone_adjustment = get_tone_adjustment(
        emotion or "neutral", int(emotion_intensity or 1)
    )
    if tone_adjustment:
        system_prompt += tone_adjustment

    if partial_rag_info is not None:
        system_prompt += (
            "\n\n## \u77e5\u8bc6\u5e93\u8bc1\u636e\u72b6\u6001\n"
            "\u5f53\u524d\u68c0\u7d22\u5230\u4e86\u90e8\u5206\u8bc1\u636e\uff0c\u4f46\u4e0d\u8db3\u4ee5\u652f\u6301\u5b8c\u6574\u7ed3\u8bba\u3002"
            "\u53ea\u80fd\u9648\u8ff0\u4e0b\u65b9\u53c2\u8003\u8d44\u6599\u660e\u786e\u652f\u6301\u7684\u4e8b\u5b9e\uff0c\u4e0d\u5f97\u8865\u5168\u3001\u63a8\u65ad\u6216\u5916\u63a8\u3002"
            "\u5173\u952e\u6761\u4ef6\u7f3a\u5931\u65f6\u8bf7\u660e\u786e\u8bf4\u660e\u4e0d\u786e\u5b9a\uff0c\u7d22\u53d6\u578b\u53f7\u7b49\u5fc5\u8981\u4fe1\u606f\u6216\u8f6c\u4eba\u5de5\u3002"
        )
    elif effective_need_rag and not rag_context:
        system_prompt += (
            "\n\n## \u77e5\u8bc6\u5e93\u8bc1\u636e\u72b6\u6001\n"
            "\u5f53\u524d\u672a\u68c0\u7d22\u5230\u8db3\u591f\u7684\u77e5\u8bc6\u5e93\u8bc1\u636e\u3002\u4e0d\u5f97\u6839\u636e\u5e38\u8bc6\u3001\u731c\u6d4b\u6216\u8bad\u7ec3\u8bb0\u5fc6\u7f16\u9020\u4ea7\u54c1\u4e8b\u5b9e\uff1b"
            "\u8bf7\u660e\u786e\u8bf4\u660e\u6682\u672a\u627e\u5230\u76f8\u5173\u8d44\u6599\uff0c\u5e76\u5efa\u8bae\u7528\u6237\u63d0\u4f9b\u578b\u53f7\u6216\u8f6c\u4eba\u5de5\u3002"
        )

    rag_label = f"agentic({rag_info['rounds']}轮)" if rag_info and rag_info.get('queries_tried') else ('yes' if rag_context else 'no')
    logger.info("reply context assembled: session=%s intent=%s retry=%s rag=%s",
                session_id, intent, retry_count, rag_label)

    # ── Token 预算管理 ────────────────────────────────────────
    token_budget = estimate_total_tokens(context_messages, system_prompt)
    # Surface the assembler's authoritative allocation metadata alongside the
    # legacy total/remaining fields used by the LLM gateway.
    token_budget.update({
        key: bundle.metadata[key]
        for key in ("utilization", "token_estimate", "target_range",
                    "degraded", "prompt_version")
        if key in bundle.metadata
    })
    logger.debug("token budget: session=%s total=%s system=%s messages=%s remaining=%s",
                 session_id, token_budget["total"], token_budget["system_tokens"],
                 token_budget["messages_tokens"], token_budget["remaining_for_output"])

    # 如果超出预算，按 Token 裁剪
    if not token_budget['within_budget']:
        max_msg_tokens = MAX_INPUT_TOKENS - token_budget['system_tokens'] - RESERVED_OUTPUT_TOKENS
        context_messages = _trim_messages_by_tokens(context_messages, max_msg_tokens)
        token_budget = estimate_total_tokens(context_messages, system_prompt)  # 重新估算
        logger.debug("token budget after trim: session=%s total=%s remaining=%s",
                     session_id, token_budget["total"], token_budget["remaining_for_output"])

    return {
        'context_messages': context_messages,
        'system_prompt': system_prompt,
        'rag_info': rag_info,
        'latest_user': latest_user,
        'token_budget': token_budget,
        'compaction': compaction,
        'tool_schema': tool_schema,
    }


def generate_reply(state: dict[str, Any]) -> dict[str, Any]:
    """生成回复节点 — 使用本地 LLM + RAG 生成自然对话回复。"""
    with _time_node('generate_reply'):
        return _generate_reply_inner(state)



# ============================================================
# Chat / Ending 专用回复（不调 RAG，不调用 LLM）
# ============================================================

_CHAT_GREETING = "您好，我是您的智能客服助手，请问想咨询哪款小米或 Redmi 手机呢？"
_ENDING_GOODBYE = "好的，如需继续咨询小米或 Redmi 手机问题，随时可以回来。"

def _get_chat_ending_reply(intent: str, state: dict[str, Any]) -> dict[str, Any]:
    """chat/ending 意图的快速回复路径。
    
    - chat: 问候引导，引导用户具体询问
    - ending: 礼貌结束语
    这两种情况不调用 RAG、不调 LLM，避免不必要的 token 消耗。
    仍保存到会话历史。
    """
    session_id = state.get("session_id", "")
    messages = state.get("messages", [])
    emotion = state.get("emotion", "neutral")
    emotion_intensity = state.get("emotion_intensity", 1)

    if intent == "ending":
        reply_text = _ENDING_GOODBYE
    else:  # intent == "chat"
        reply_text = _CHAT_GREETING

    ai_message = AIMessage(content=reply_text)

    # Save to memory
    latest_user = ""
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            latest_user = msg.content
            break

    if session_id and latest_user:
        save_conversation(
            session_id=session_id,
            user_message=latest_user,
            bot_reply=reply_text,
            intent=intent,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            user_id=state.get("user_id", "") or None,
        )

    return {
        "messages": [ai_message],
        "bot_reply": reply_text,
        "rag_results": [],
        "rag_round": 0,
        "graph_entities": [],
        "graph_hits": 0,
        "graph_used": False,
        "graph_supervision": [],
    }


def _generate_reply_inner(state: dict[str, Any]) -> dict[str, Any]:
    intent = state.get('intent', 'consult')
    retry_count = state.get('retry_count', 0)
    messages = state.get('messages', [])
    session_id = state.get('session_id', '')
    emotion = state.get('emotion', 'neutral')
    emotion_intensity = state.get('emotion_intensity', 1)

    # chat / ending 直接返回专用回复，不调 RAG / LLM
    if intent in ('chat', 'ending'):
        return _get_chat_ending_reply(intent, state)

    ctx = build_reply_context(
        messages=messages,
        intent=intent,
        session_id=session_id,
        emotion=emotion,
        emotion_intensity=emotion_intensity,
        retry_count=retry_count,
        user_id=state.get('user_id', '') or '',
        state=state,
    )

    # 复杂请求的协调计划（写操作工具计划当前恒为空）
    multi_agent_plan = state.get("multi_agent_plan") or {}
    if multi_agent_plan.get("enabled"):
        ctx["system_prompt"] += (
            "\n\n## 任务协调计划\n"
            + __import__("json").dumps(multi_agent_plan, ensure_ascii=False)
            + "\n按步骤回答；不得绕过权限、确认或工具安全策略。"
        )

    reply = _call_llm(ctx['context_messages'], ctx['system_prompt'], max_tokens=512, stream=True)
    reply = strip_citation_markers(reply)
    if not reply or not reply.strip():
        reply = "抱歉，我现在无法生成回复，请稍后再试。"
    ai_message = AIMessage(content=reply)

    # Save to memory
    if session_id and ctx['latest_user']:
        save_conversation(
            session_id=session_id,
            user_message=ctx['latest_user'],
            bot_reply=reply,
            intent=intent,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            user_id=state.get('user_id', '') or None,
        )

    # Conversation persistence is synchronous. Derived memory indexing is
    # best-effort and cannot make an acknowledged chat disappear after refresh.
    _schedule_long_term_memory_extraction(
        state.get('user_id', '') or session_id, ctx['latest_user'], session_id
    )

    rag_info = ctx.get('rag_info') or {}
    return {
        'messages': [ai_message], 'bot_reply': reply,
        'rag_results': rag_info.get('hits') or [],
        'rag_round': int(rag_info.get('rounds') or 0),
        'graph_entities': list(rag_info.get('graph_entities') or []),
        'graph_hits': int(rag_info.get('graph_hits') or 0),
        'graph_used': bool(rag_info.get('graph_used')),
        'graph_supervision': list(rag_info.get('graph_supervision') or []),
    }


# ============================================================
# 满意度检查（仅在对话结束时调用）
# ============================================================


# Derived long-term-memory indexing runs after persistence, outside the token path.
_memory_extract_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="memory-extract")
_memory_extract_slots = threading.BoundedSemaphore(value=8)

# Ticket creation is also derived work.  It may call the model and PostgreSQL, so it
# must never delay the closing SSE event or occupy the synchronous graph worker.
_ticket_summary_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ticket-summary")
_ticket_summary_slots = threading.BoundedSemaphore(value=8)


def _extract_long_term_memory_async(user_id: str, user_message: str, session_id: str) -> None:
    try:
        from .user_memory import extract_from_message
        extract_from_message(user_id=user_id, user_message=user_message, source_session=session_id)
    except Exception:
        logger.warning("long-term memory indexing failed: session=%s", session_id, exc_info=True)
    finally:
        _memory_extract_slots.release()


def _schedule_long_term_memory_extraction(user_id: str, user_message: str, session_id: str) -> None:
    if not (user_id and user_message and session_id):
        return
    # Prefer the Redis Streams queue + independent Agent Worker. If Redis is
    # unavailable, fall back to the bounded in-process best-effort executor.
    try:
        from .task_queue import enqueue_task_sync, task_queue_enabled
        if task_queue_enabled() and isinstance(_memory_extract_executor, ThreadPoolExecutor):
            tenant_id = str(get_gateway_context().get("tenant_id") or "default")
            task_id = enqueue_task_sync("memory_extract", {
                "user_id": user_id,
                "user_message": user_message,
                "session_id": session_id,
            }, tenant_id=tenant_id)
            if task_id:
                logger.debug("memory extraction enqueued: task=%s session=%s", task_id, session_id)
                return
    except Exception:
        logger.warning("failed to enqueue memory extraction; using local fallback", exc_info=True)
    if not _memory_extract_slots.acquire(blocking=False):
        logger.warning("long-term memory indexing queue full: session=%s", session_id)
        return
    try:
        _memory_extract_executor.submit(_extract_long_term_memory_async, user_id, user_message, session_id)
    except Exception:
        _memory_extract_slots.release()
        logger.warning("failed to schedule long-term memory indexing: session=%s", session_id, exc_info=True)


# End-of-conversation memory consolidation: one LLM extraction over the whole
# dialogue, queued off the response path and degraded to rules on failure.
_memory_consolidate_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="memory-consolidate")
_memory_consolidate_slots = threading.BoundedSemaphore(value=4)


def _serialize_task_messages(messages) -> list[dict[str, str]]:
    serialized: list[dict[str, str]] = []
    for msg in messages or []:
        if isinstance(msg, HumanMessage):
            role = "user"
        elif isinstance(msg, AIMessage):
            role = "assistant"
        else:
            continue
        serialized.append({"role": role, "content": str(msg.content or "")})
    return serialized


def _should_consolidate_memory(state: dict[str, Any]) -> bool:
    """Only consolidate when this finalize call really closes the conversation.

    A retry turn also reaches finalize (retry_count>0) while the user still
    owes satisfaction feedback; triggering there would spend the once-per-
    session budget too early.
    """
    if state.get("memory_consolidated"):
        return False
    satisfaction = state.get("satisfaction")
    if satisfaction is True or satisfaction is None:
        return True
    if state.get("intent") == "ending" or state.get("escalate"):
        return True
    try:
        retry_count = int(state.get("retry_count", 0) or 0)
    except (TypeError, ValueError):
        retry_count = 0
    return retry_count >= 2


def _run_memory_consolidation(user_id: str, session_id: str,
                              messages: list[dict[str, str]], tenant_id: str) -> None:
    try:
        from .user_memory import extract_memories_with_llm, get_memory_store
        get_memory_store().extract_and_store(
            user_id,
            messages,
            source_session=session_id,
            tenant_id=tenant_id,
            llm_fn=extract_memories_with_llm,
        )
    except Exception:
        logger.warning("long-term memory consolidation failed: session=%s", session_id, exc_info=True)
    finally:
        _memory_consolidate_slots.release()


def _schedule_memory_consolidation(user_id: str, session_id: str,
                                   messages, tenant_id: str = "default") -> bool:
    if not (user_id and session_id):
        return False
    serialized = _serialize_task_messages(messages)
    if len(serialized) < 2:
        return False
    payload = {
        "user_id": user_id,
        "session_id": session_id,
        "tenant_id": tenant_id or "default",
        "messages": serialized,
    }
    try:
        from .task_queue import enqueue_task_sync, task_queue_enabled
        if task_queue_enabled():
            task_id = enqueue_task_sync(
                "memory_consolidate", payload, tenant_id=tenant_id or "default",
                task_id=f"memory-consolidate-{session_id}")
            if task_id:
                logger.debug("memory consolidation enqueued: session=%s task=%s", session_id, task_id)
                return True
    except Exception:
        logger.warning("failed to enqueue memory consolidation; using local fallback", exc_info=True)
    if not _memory_consolidate_slots.acquire(blocking=False):
        logger.warning("memory consolidation queue full: session=%s", session_id)
        return False
    try:
        _memory_consolidate_executor.submit(
            _run_memory_consolidation, user_id, session_id, serialized, tenant_id or "default")
        return True
    except Exception:
        _memory_consolidate_slots.release()
        logger.warning("failed to schedule memory consolidation: session=%s", session_id, exc_info=True)
        return False


def _generate_and_save_ticket_async(
    session_id: str,
    messages: list[Any],
    emotion: str,
    emotion_intensity: int,
    satisfaction: bool | None,
) -> None:
    """Create a ticket outside the customer-response path (best effort only)."""
    try:
        ticket = generate_summary(
            messages=messages,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            satisfaction=satisfaction,
        )
        from .memory import save_ticket
        save_ticket(ticket)
    except Exception:
        logger.warning("ticket generation or persistence failed: session=%s", session_id, exc_info=True)
    finally:
        _ticket_summary_slots.release()


def _schedule_ticket_summary(
    session_id: str,
    messages: list[Any],
    emotion: str,
    emotion_intensity: int,
    satisfaction: bool | None,
) -> None:
    """Queue a ticket summary asynchronously (Redis Streams first, local fallback)."""
    if not (session_id and len(messages) >= 2):
        return
    try:
        from .task_queue import enqueue_task_sync, task_queue_enabled
        if task_queue_enabled() and isinstance(_ticket_summary_executor, ThreadPoolExecutor):
            serialized: list[dict[str, str]] = []
            for msg in messages:
                if isinstance(msg, HumanMessage):
                    role = "human"
                elif isinstance(msg, AIMessage):
                    role = "ai"
                else:
                    continue
                serialized.append({"role": role, "content": str(msg.content or "")})
            tenant_id = str(get_gateway_context().get("tenant_id") or "default")
            task_id = enqueue_task_sync("ticket_summary", {
                "session_id": session_id,
                "messages": serialized,
                "emotion": emotion,
                "emotion_intensity": emotion_intensity,
                "satisfaction": satisfaction,
            }, tenant_id=tenant_id)
            if task_id:
                logger.debug("ticket summary enqueued: task=%s session=%s", task_id, session_id)
                return
    except Exception:
        logger.warning("failed to enqueue ticket summary; using local fallback", exc_info=True)
    if not _ticket_summary_slots.acquire(blocking=False):
        logger.warning("ticket summary queue full: session=%s", session_id)
        return
    try:
        _ticket_summary_executor.submit(
            _generate_and_save_ticket_async,
            session_id,
            messages,
            emotion,
            emotion_intensity,
            satisfaction,
        )
    except Exception:
        _ticket_summary_slots.release()
        logger.warning("failed to schedule ticket summary: session=%s", session_id, exc_info=True)


def check_satisfaction(state: dict[str, Any]) -> dict[str, Any]:
    """Ask for satisfaction without spending an extra model round trip."""
    prompt = "以上信息是否解决了您的问题？如果还需要帮助，请继续告诉我。"
    logger.info("satisfaction prompt generated: session=%s", state.get("session_id", ""))
    return {'messages': [AIMessage(content=prompt)]}


# ============================================================
# 处理满意度反馈
# ============================================================

SATISFACTION_SYSTEM = """你是一个满意度判断器。根据用户回复判断是否满意。

返回严格的 JSON（不要其他文字）：
{"satisfied": true} 或 {"satisfied": false}

规则：
- "满意"、"好"、"可以"、"OK"、"谢谢" → true
- "不满意"、"不好"、"不行"、"一般"、继续抱怨 → false
- 如果用户提出了新问题（不是回答满意度）→ false"""


def _classify_satisfaction_rule(message: str) -> tuple[bool | None, str]:
    """Classify obvious feedback; return None for genuinely ambiguous text."""
    text = str(message or "").strip().lower()
    negative = ("不满意", "不好", "不行", "没解决", "还是不行", "问题还在", "继续报错", "没用", "一般")
    positive = ("满意", "好了", "解决了", "可以", "好的", "谢谢", "感谢", "ok", "没问题了")
    if any(word in text for word in negative):
        return False, "rule_negative"
    # A new issue must win over a polite acknowledgement.
    if any(mark in text for mark in ("但是", "不过", "还", "仍然", "另外", "怎么", "为什么", "报错", "失败")):
        return None, "ambiguous_new_issue"
    if any(word in text for word in positive):
        return True, "rule_positive"
    return None, "ambiguous"


def process_satisfaction(state: dict[str, Any]) -> dict[str, Any]:
    """Use rules first and the model only when feedback is ambiguous."""
    messages = state.get('messages', [])
    retry_count = state.get('retry_count', 0)
    user_message = next((msg.content for msg in reversed(messages) if isinstance(msg, HumanMessage)), '')
    if not user_message:
        return {'satisfaction': None, 'retry_count': retry_count}
    satisfaction, source = _classify_satisfaction_rule(user_message)
    if satisfaction is None:
        judge_result = _call_llm_json(
            [{"role": "user", "content": f"用户回复：{user_message}\n判断用户对服务是否满意。"}],
            SATISFACTION_SYSTEM, scene="satisfaction_classification", required_keys=("satisfied",),
        )
        value = judge_result.get('satisfied')
        satisfaction = value if isinstance(value, bool) else None
        source = "llm" if satisfaction is not None else "unknown"
    new_retry = retry_count + (1 if satisfaction is False else 0)
    logger.info("satisfaction classified: session=%s satisfied=%s source=%s retry=%s",
                state.get("session_id", ""), satisfaction, source, new_retry)
    return {'satisfaction': satisfaction, 'retry_count': new_retry}


# ============================================================
# 转人工
# ============================================================

def escalate_to_human(state: dict[str, Any]) -> dict[str, Any]:
    """转人工节点 — 使用 interrupt 挂起等待人工介入。"""
    from langgraph.types import interrupt

    session_id = state.get('session_id', 'unknown')
    intent = state.get('intent', 'unknown')
    retry_count = state.get('retry_count', 0)

    logger.warning("escalating to human: session=%s intent=%s retries=%s",
                   session_id, intent, retry_count)

    human_response = interrupt({
        "type": "human_intervention_required",
        "message": "需要人工客服介入处理",
        "session_id": session_id,
        "context": {
            "intent": intent,
            "retry_count": retry_count,
            "last_user_message": [m.content for m in state.get('messages', []) if isinstance(m, HumanMessage)][-1] if state.get('messages') else None
        }
    })

    if human_response:
        return {
            'messages': [AIMessage(content=f"[人工客服]: {human_response}")],
            'escalate': False
        }
    return {'escalate': True}


# ============================================================
# 推荐后续问题
# ============================================================

def generate_suggestions(state: dict[str, Any]) -> dict[str, Any]:
    """基于当前对话上下文生成后续问题推荐。

    推荐逻辑（Layer 1-3）：
      Layer 1: RAG 检索结果 → 按 SOURCE_TO_RECOMMENDATIONS 映射评分
      Layer 2: 意图+情绪上下文 → 按 INTENT/EMOTION_RECOMMENDATIONS 加权
      Layer 3: 手机客服领域兜底模板

    推荐结果写入 state["suggestions"]，由 finalize 将其注入 AI 结束语，
    或由前端单独拉取 /api/recommendations。
    """
    intent = state.get("intent", "consult") or "consult"
    intent_detail = state.get("intent_detail", "") or ""
    emotion = state.get("emotion", "neutral") or "neutral"
    emotion_intensity = int(state.get("emotion_intensity", 1) or 1)
    rag_results = state.get("rag_results") or []

    # 从历史消息提取用户问题（用于去重）
    user_history: list[str] = []
    for msg in state.get("messages", []):
        if hasattr(msg, "type") and msg.type == "human":
            user_history.append(str(msg.content)[:200])

    try:
        from .recommendations import recommended_questions
        suggestions = recommended_questions(
            intent=intent,
            last_intent=intent,
            intent_detail=intent_detail,
            emotion=emotion,
            emotion_intensity=emotion_intensity,
            rag_results=rag_results,
            user_history=user_history[-6:],  # 最近 6 轮去重
            limit=4,
        )
    except Exception as exc:
        logger.warning("suggestion generation failed: %s", exc)
        suggestions = []

    logger.debug("suggestions generated: session=%s count=%d",
                 state.get("session_id", ""), len(suggestions))
    return {"suggestions": suggestions}


# ============================================================
# 结束对话
# ============================================================

def finalize(state: dict[str, Any]) -> dict[str, Any]:
    """结束对话节点：使用固定安全结束语，并生成工单摘要。"""
    session_id = state.get('session_id', '')
    messages = state.get('messages', [])
    satisfaction = state.get('satisfaction')
    emotion = state.get('emotion', 'neutral')
    emotion_intensity = state.get('emotion_intensity', 1)

    if satisfaction is True:
        closing = "很高兴能帮到您，感谢您的使用，祝您一切顺利！"
    elif satisfaction is False or state.get("escalate"):
        closing = "抱歉这次没能彻底解决问题，我们将为您转人工继续处理。"
    else:
        closing = "感谢您的反馈，我们会继续跟进处理。"

    suggestions = state.get("suggestions") or []
    ai_message = AIMessage(content=closing)

    # Ticket creation can involve a model call and a database write.  The customer
    # receives the closing message immediately; summary persistence is best effort.
    _schedule_ticket_summary(
        session_id=session_id,
        messages=messages,
        emotion=emotion,
        emotion_intensity=emotion_intensity,
        satisfaction=satisfaction,
    )

    memory_consolidated = False
    if _should_consolidate_memory(state):
        tenant_id = str(state.get("tenant_id") or get_gateway_context().get("tenant_id") or "default")
        memory_consolidated = _schedule_memory_consolidation(
            user_id=state.get("user_id") or session_id,
            session_id=session_id,
            messages=messages,
            tenant_id=tenant_id,
        )

    # 仅在用户明确满意（satisfaction is True）时才把整会话标记为 resolved；
    # 不满意、重试耗尽、转人工进入 finalize 的路径必须保持 resolved=FALSE。
    if session_id and satisfaction is True:
        mark_resolved(session_id)

    logger.info("conversation finalized: session=%s suggestions=%d memory_consolidated=%s",
                session_id, len(suggestions), memory_consolidated)
    result = {'messages': [ai_message], 'suggestions': suggestions}
    if memory_consolidated:
        result['memory_consolidated'] = True
    return result


# ============================================================
# Async native graph nodes (true async execution path)
#
# These mirror the synchronous nodes but await the LLM gateway directly.
# Blocking legacy integrations (RAG/DB/memory) are isolated with
# asyncio.to_thread so the event loop never blocks on them.
# ============================================================

def _build_gateway_request(messages: list[dict], system: str, max_tokens: int,
                           scene: str, prompt_version: str) -> GatewayRequest:
    full_messages: list[dict] = []
    if system:
        full_messages.append({"role": "system", "content": system})
    full_messages.extend(messages or [])
    scoped = get_gateway_context()
    return GatewayRequest(
        messages=full_messages,
        scene=scene,
        tenant_id=str(scoped.get("tenant_id") or "default"),
        user_id=scoped.get("user_id"),
        trace_id=str(scoped.get("trace_id") or ""),
        idempotency_key=scoped.get("idempotency_key"),
        max_output_tokens=max_tokens,
        metadata={"prompt_version": prompt_version},
    )


async def _acall_llm(messages: list[dict], system: str = SYSTEM_PROMPT,
                     max_tokens: int = 512, *, stream: bool = False) -> str:
    scoped = get_gateway_context()
    request = _build_gateway_request(
        messages, system, max_tokens,
        scene=str(scoped.get("scene") or "chat"), prompt_version="chat-v1")
    gateway = get_llm_gateway()
    if not stream:
        response = await gateway.chat(request)
        return strip_citation_markers(response.content)
    _emit_stream_progress("generating")
    parts: list[str] = []
    citation_filter = StreamingCitationFilter()
    async for event in gateway.stream(request):
        if isinstance(event, dict):
            if event.get("done"):
                break
            token = event.get("token")
        else:
            token = event
        cleaned = citation_filter.feed(str(token or ""))
        if not cleaned:
            continue
        parts.append(cleaned)
        _emit_stream_event({"token": cleaned})
    tail = citation_filter.flush()
    if tail:
        parts.append(tail)
        _emit_stream_event({"token": tail})
    return "".join(parts)


async def _acall_llm_json(
    messages: list[dict], system: str, max_tokens: int = 256, *,
    scene: str = "intent_classification", required_keys: tuple[str, ...] = (),
) -> dict:
    request = _build_gateway_request(
        messages, system, max_tokens, scene=scene,
        prompt_version="structured-node-v1")
    try:
        response = await get_llm_gateway().chat(request)
    except Exception:
        logger.warning("structured async LLM node call failed: scene=%s", scene, exc_info=True)
        return {}
    return parse_json_object(response.content, required_keys=required_keys) or {}


async def aidentify_intent(state: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        messages = state.get("messages", [])
        user_message = ""
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                user_message = msg.content
                break
        if not user_message:
            return {"intent": "consult", "ending": False,
                    "emotion": "neutral", "emotion_intensity": 1}

        result = await _acall_llm_json(
            [{"role": "user", "content": user_message}],
            INTENT_SYSTEM, scene="intent_classification",
            required_keys=("intent",))
        intent = result.get("intent", "consult")
        if intent not in {"consult", "complaint", "chat", "ending"}:
            intent = "consult"
        ending = bool(result.get("ending", False) or intent == "ending")
        domain = parse_intent(user_message, llm_hint=result.get("intent_detail"),
                              llm_slots=result.get("slots"))
        if domain.source.startswith("rule:") and intent in {"chat", "ending"}:
            intent = "complaint" if domain.intent == "complaint" else "consult"
            ending = False
        command_plan = build_command_plan(domain)
        multi_agent_plan = build_multi_agent_plan(
            message=user_message, domain_intent=domain.intent, slots=domain.slots,
            command_plan=command_plan.to_dict(),
        )
        # sentiment_analyze may fall back to a synchronous LLM call; run it in
        # a worker thread so one slow classification cannot freeze the asyncio
        # event loop for every concurrent request.
        sentiment = await asyncio.to_thread(
            sentiment_analyze, user_message,
            cache_key=state.get("session_id", "") + user_message[:30])
        return {
            "intent": intent,
            "intent_detail": domain.intent,
            "slots": domain.slots,
            "command_plan": command_plan.to_dict(),
            "ending": ending,
            "emotion": sentiment.get("emotion", "neutral"),
            "emotion_intensity": sentiment.get("intensity", 1),
            "multi_agent_plan": multi_agent_plan,
        }
    finally:
        if record_node_duration:
            record_node_duration("identify_intent", (time.monotonic() - started) * 1000)


async def agenerate_reply(state: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        intent = state.get("intent", "consult")
        if intent in ("chat", "ending"):
            return await asyncio.to_thread(_get_chat_ending_reply, intent, state)

        retry_count = state.get("retry_count", 0)
        messages = state.get("messages", [])
        session_id = state.get("session_id", "")
        emotion = state.get("emotion", "neutral")
        emotion_intensity = state.get("emotion_intensity", 1)
        ctx = await asyncio.to_thread(
            build_reply_context,
            messages=messages, intent=intent, session_id=session_id,
            emotion=emotion, emotion_intensity=emotion_intensity,
            retry_count=retry_count, user_id=state.get("user_id", "") or "",
            state=state,
        )
        multi_agent_plan = state.get("multi_agent_plan") or {}
        if multi_agent_plan.get("enabled"):
            ctx["system_prompt"] += (
                "\n\n## 任务协调计划\n"
                + __import__("json").dumps(multi_agent_plan, ensure_ascii=False)
                + "\n按步骤回答；不得绕过权限、确认或工具安全策略。"
            )
        reply = await _acall_llm(
            ctx["context_messages"], ctx["system_prompt"],
            max_tokens=512, stream=True)
        reply = strip_citation_markers(reply)
        if not reply or not reply.strip():
            reply = "抱歉，我现在无法生成回复，请稍后再试。"
        ai_message = AIMessage(content=reply)
        if session_id and ctx["latest_user"]:
            await asyncio.to_thread(
                save_conversation,
                session_id=session_id,
                user_message=ctx["latest_user"],
                bot_reply=reply,
                intent=intent,
                emotion=emotion,
                emotion_intensity=emotion_intensity,
                user_id=state.get("user_id", "") or None,
            )
        await asyncio.to_thread(
            _schedule_long_term_memory_extraction,
            state.get("user_id", "") or session_id,
            ctx["latest_user"], session_id)
        rag_info = ctx.get("rag_info") or {}
        return {
            "messages": [ai_message], "bot_reply": reply,
            "rag_results": rag_info.get("hits") or [],
            "rag_round": int(rag_info.get("rounds") or 0),
            "graph_entities": list(rag_info.get("graph_entities") or []),
            "graph_hits": int(rag_info.get("graph_hits") or 0),
            "graph_used": bool(rag_info.get("graph_used")),
            "graph_supervision": list(rag_info.get("graph_supervision") or []),
        }
    finally:
        if record_node_duration:
            record_node_duration("generate_reply", (time.monotonic() - started) * 1000)


async def aprocess_satisfaction(state: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        user_msg = next((msg.content for msg in reversed(state.get("messages", []))
                         if isinstance(msg, HumanMessage)), "")
        retry_count = state.get("retry_count", 0)
        if not user_msg:
            return {"satisfaction": None, "retry_count": retry_count}
        satisfaction, source = _classify_satisfaction_rule(user_msg)
        if satisfaction is None:
            result = await _acall_llm_json(
                [{"role": "user", "content": f"用户回复：{user_msg}\n判断用户对服务是否满意。"}],
                SATISFACTION_SYSTEM,
                scene="satisfaction_classification",
                required_keys=("satisfied",))
            value = result.get("satisfied")
            satisfaction = value if isinstance(value, bool) else None
            source = "llm" if satisfaction is not None else "unknown"
        new_retry = retry_count + (1 if satisfaction is False else 0)
        logger.info("satisfaction classified (async): session=%s satisfied=%s source=%s retry=%s",
                    state.get("session_id", ""), satisfaction, source, new_retry)
        return {"satisfaction": satisfaction, "retry_count": new_retry}
    finally:
        if record_node_duration:
            record_node_duration("process_satisfaction", (time.monotonic() - started) * 1000)


async def agenerate_suggestions(state: dict[str, Any]) -> dict[str, Any]:
    return generate_suggestions(state)


async def acheck_satisfaction(state: dict[str, Any]) -> dict[str, Any]:
    return check_satisfaction(state)


async def aescalate_to_human(state: dict[str, Any]) -> dict[str, Any]:
    return escalate_to_human(state)


async def afinalize(state: dict[str, Any]) -> dict[str, Any]:
    return await asyncio.to_thread(finalize, state)


ASYNC_NODES = {
    "identify_intent": aidentify_intent,
    "generate_reply": agenerate_reply,
    "generate_suggestions": agenerate_suggestions,
    "check_satisfaction": acheck_satisfaction,
    "process_satisfaction": aprocess_satisfaction,
    "escalate_to_human": aescalate_to_human,
    "finalize": afinalize,
}

