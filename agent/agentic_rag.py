# -*- coding: utf-8 -*-
"""
Agentic RAG — Let the LLM decide how to search.

Instead of blindly calling retrieve(query, top_k), an Agentic RAG loop:
  1. Rewrites the user query into better search keywords
  2. Retrieves & returns results to the LLM for evaluation
  3. If results are insufficient, generates alternative queries and retries
  4. After max rounds, returns the best available context (may be empty)

This is a function-level agent — no LangGraph node needed here.
The calling node passes user_query and gets back enriched context.
"""

from typing import Any, Dict, List, Tuple

from functools import lru_cache
import json
import logging
from pathlib import Path

logger = logging.getLogger("agent.agentic_rag")

from .rag import retrieve as rag_retrieve
from .llm_client import get_llm_client
from .json_parsing import parse_json_array

# RAG_BACKEND=tfidf|hybrid|pgvector 后端选择（含运行期优雅降级 TF-IDF）。
# rag_backend 不可用时保持旧行为（直接走 rag.retrieve）。
try:
    from .rag_backend import retrieve as _runtime_backend_retrieve
except Exception:  # pragma: no cover
    _runtime_backend_retrieve = None

# 查询错别字规范化映射（与 rag_backend 共用同一份，避免两处维护）
try:
    from .rag_backend import _RAG_TYPO_MAP as _QUERY_TYPO_MAP
except Exception:  # pragma: no cover
    _QUERY_TYPO_MAP = {}

# Keep the legacy rag_retrieve symbol as a dependency-injection seam.
# Pure tests patch it; production still uses the configured runtime backend.
_ORIGINAL_RAG_RETRIEVE = rag_retrieve

def _backend_retrieve(query, top_k=3, emotion="neutral", emotion_intensity=1):
    if rag_retrieve is not _ORIGINAL_RAG_RETRIEVE:
        return rag_retrieve(query, top_k=top_k)
    if _runtime_backend_retrieve is not None:
        return _runtime_backend_retrieve(query, top_k=top_k,
                                         emotion=emotion,
                                         emotion_intensity=emotion_intensity)
    return rag_retrieve(query, top_k=top_k)

# ---------------------------------------------------------------------------
# Prompts (Improved with Few-Shot and Entity Extraction)
# ---------------------------------------------------------------------------

REWRITE_PROMPT = """你是智能客服检索助手。将用户问题改写为 2-3 个知识库搜索查询。

【改写策略】
1. **提取关键词**：保留核心实体（产品名、错误码、功能名）
2. **标准化表达**：口语→书面语（"连不上"→"无法连接"，"咋弄"→"如何操作"）
3. **补充隐含信息**：根据上下文补全型号、场景等
4. **多角度覆盖**：从症状、原因、解决方案不同角度构造

【特殊处理】
- **错误码**：E001/E018 等直接保留，生成"错误码 E001"、"E001 解决方法"
- **产品型号**：小米 15、MIX Fold 4、Civi 5 Pro、Redmi K80 Pro、Redmi Note 14 等保留，可生成型号专用查询
- **口语产品咨询**："你卖啥"/"有啥机子"改写为"小米 Redmi 手机产品线和在售型号"
- **多跳问题**：拆分因果链（"手机发热还掉电"→["手机发热原因", "电池耗电快排查"]）

【输出格式】
严格 JSON 数组，无其他文字：["查询 1", "查询 2", "查询 3"]

【示例】
用户："你卖啥东西" → ["小米 Redmi 手机产品线", "小米手机在售系列和型号", "Redmi 手机产品介绍"]
用户："手机连不上 WiFi" → ["小米手机 WiFi 连接失败排查", "手机无线网络设置", "HyperOS 网络故障处理"]

现在改写："""

EVALUATE_PROMPT = """你是一个信息质量评估专家。下面是一次知识库检索的结果，请判断这些结果是否能回答用户的问题。

用户问题：{query}

检索结果：
{results}

返回严格的 JSON 格式（不要其他文字）：
{{"sufficient": true/false, "reason": "简短理由", "new_queries": ["新查询 1", "新查询 2"]}}

规则：
- 如果结果中包含了回答用户问题所需的关键信息 → sufficient: true
- 如果结果完全不相关或信息不足 → sufficient: false，并给出新的搜索查询词
- 如果不确定但有一定相关性 → sufficient: true（宁可多给一点上下文）"""


def _is_low_confidence(hits: List[dict], threshold: float = 0.35) -> bool:
    """判定检索置信度是否过低（需触发改写）。
    
    低置信信号（语义 rerank 场景）：
    1. 无结果（被 rerank 门槛全滤掉）
    2. top rerank_score < threshold（错字/弱匹配）
    
    实测：干净查询 top score ≥ 0.644，未知错字 ≤ 0.058，0.35 阈值清晰分开。
    """
    if not hits:
        return True
    top_score = max((float(h.get("rerank_score", 0) or 0) for h in hits), default=0.0)
    return top_score < threshold


def _is_better_retrieval(original: List[dict], retry: List[dict]) -> bool:
    """判定 retry 检索是否优于 original（防改写变差）。
    
    优先级：retry 有结果 > retry top 分更高。
    """
    if not retry:
        return False
    if not original:
        return True
    orig_top = max((float(h.get("rerank_score", 0) or 0) for h in original), default=0.0)
    retry_top = max((float(h.get("rerank_score", 0) or 0) for h in retry), default=0.0)
    return retry_top > orig_top


def _lowconf_rewrite_enabled() -> bool:
    """检查低置信改写是否启用（环境变量开关）。"""
    import os
    return os.getenv("AGENTIC_RAG_LOWCONF_REWRITE", "1").strip() in {"1", "true", "yes", "on"}


def agentic_rag(user_query: str, max_rounds: int = 2, *, tenant_id: str = "default",
                emotion: str = "neutral", emotion_intensity: int = 1,
                history_messages: List[dict] | None = None) -> Dict[str, Any]:
    """Run the Agentic RAG loop.

    Args:
        user_query: Original user question
        max_rounds: Maximum retrieval rounds (default 2)
        tenant_id: tenant isolation key
        emotion / emotion_intensity: user emotion, drives retrieval parameter
            adjustment in rag_backend (angry->wider recall, anxious->steps, etc.)

    Returns:
        {
            "context": str,          # Final formatted context string
            "rounds": int,           # How many rounds were used
            "queries_tried": list,   # All queries attempted
            "sufficient": bool,      # Whether results are deemed sufficient
        }
    """
    # Fast mode is the interactive default: perform one PostgreSQL + pgvector
    # retrieval and immediately reserve the local LLM for the user-visible
    # answer stream.  The former default used one or more planner/evaluator
    # LLM calls before generation and could hit the 120-second graph timeout.
    # Set AGENTIC_RAG_MODE=deep for the slower evaluate/rewrite loop.
    import os as _os
    mode = _os.environ.get("AGENTIC_RAG_MODE", "fast").strip().lower()
    if mode not in {"fast", "deep"}:
        mode = "fast"
    _env_rounds = _os.environ.get("AGENTIC_RAG_MAX_ROUNDS", "").strip()
    if _env_rounds.isdigit():
        max_rounds = max(1, int(_env_rounds))
    _skip_eval = _os.environ.get("AGENTIC_RAG_EVAL", "").strip() == "0"
    result = {
        "context": "",
        "rounds": 1,
        "queries_tried": [],
        "sufficient": False,
        "hits": [],
        "mode": mode,
        "planner_llm_calls": 0,
        # Graph-RAG is an evidence-only supplement to the normal hybrid path.
        "graph_entities": [],
        "graph_hits": 0,
        "graph_used": False,
    }

    current_query = user_query
    # Resolve elliptical follow-ups before retrieval while keeping the original
    # user wording for answer generation and observability.
    if history_messages:
        try:
            from .query_rewrite import rewrite_query_with_history
            current_query = rewrite_query_with_history(
                user_query, {"conversation": history_messages}
            ) or user_query
        except Exception:
            current_query = user_query

    # ── 域外一次性门控（以用户原始措辞判定，改写轮无法绕过）─────────
    # rag_backend.retrieve 对每条查询做 OOD 判定，但 LLM 改写后的变体
    # （如"小米音箱 配网"）措辞改变后可能不再命中域外词表，导致域外
    # 请求经改写轮混入检索。判定必须锚定用户原始消息。
    try:
        from .rag_backend import is_out_of_domain_query
        if is_out_of_domain_query(user_query):
            logger.info("agentic rag: out-of-domain query rejected before "
                        "retrieval: %s", user_query[:40])
            return result
    except Exception:  # pragma: no cover - rag_backend unavailable in tests
        pass

    # ── 查询规范化：常见错别字 → 标准词 ──────────────────────────────
    # 错字（如"保需"）的嵌入向量与标准词（"保修"）语义距离远，直接用错字
    # 查询会召回完全无关的内容（如发票/账单）。因此规范化后的查询同时用于
    # 向量检索与 entity evidence check，保证召回与证据校验口径一致。
    normalized = current_query
    for typo, std in _QUERY_TYPO_MAP.items():
        normalized = normalized.replace(typo, std)

    # Literal-query retrieval remains quality-safe because rag_backend performs
    # pgvector retrieval, reranking and lexical relevance filtering.
    initial_hits = _retrieve_queries([normalized], result, tenant_id=tenant_id,
                                     emotion=emotion, emotion_intensity=emotion_intensity)
    if mode == "fast":
        # A non-empty score alone is not evidence. Fast mode still fails closed
        # when a named support object is absent from the retrieved evidence.
        grounded = _has_requested_entity_evidence(normalized, initial_hits)
        
        # ── 低置信触发一次 LLM 改写（语义 rerank 分数低/空结果）──────────
        # 干净查询（top score ≥ 0.644）不触发，零额外延迟；
        # 未知错字（≤ 0.058）或空结果触发一次改写（+1~2s），LLM 修正错字。
        import os as _rewrite_os
        threshold = float(_rewrite_os.getenv("AGENTIC_RAG_LOWCONF_THRESHOLD", "0.35"))
        if _lowconf_rewrite_enabled() and _is_low_confidence(initial_hits, threshold):
            try:
                llm = get_llm_client()
                rewritten_queries = _rewrite_query(llm, user_query)
                if rewritten_queries and rewritten_queries != [normalized]:
                    retry_hits = _retrieve_queries(rewritten_queries, result,
                                                   tenant_id=tenant_id,
                                                   emotion=emotion,
                                                   emotion_intensity=emotion_intensity)
                    if _is_better_retrieval(initial_hits, retry_hits):
                        initial_hits = retry_hits
                        grounded = _has_requested_entity_evidence(normalized, retry_hits)
                        result["rounds"] = 2
                        logger.info("agentic rag fast mode: low-confidence rewrite improved result (top score %.3f → %.3f)",
                                   max((float(h.get("rerank_score", 0) or 0) for h in (initial_hits or [{}])), default=0.0) if initial_hits != retry_hits else 0.0,
                                   max((float(h.get("rerank_score", 0) or 0) for h in retry_hits), default=0.0))
            except Exception as exc:
                logger.warning("agentic rag fast mode: low-confidence rewrite failed, using original result: %s", exc)
        
        result["context"] = _build_context_string(initial_hits) if grounded else ""
        result["sufficient"] = grounded
        return result

    # Deep mode only: let the LLM evaluate/rewrite weak retrieval results.
    llm = get_llm_client()
    if initial_hits:
        initial_formatted = _format_results(initial_hits)
        if _skip_eval:
            result["context"] = _build_context_string(initial_hits)
            result["sufficient"] = True
            return result
        result["planner_llm_calls"] += 1
        initial_eval = _evaluate(llm, user_query, initial_formatted)
        if initial_eval.get("sufficient", False):
            result["context"] = _build_context_string(initial_hits)
            result["sufficient"] = True
            return result
        next_queries = initial_eval.get("new_queries") or []
    else:
        next_queries = []

    # 原始检索不充分后，才进入改写检索。max_rounds 表示最多改写次数，
    # 因此默认 2 表示最差情况会改写两次，而不是“原始轮 + 一次改写”。
    for rewrite_round in range(1, max(0, max_rounds) + 1):
        result["rounds"] = rewrite_round + 1
        queries = [str(q).strip() for q in next_queries if str(q).strip()][:3]
        if not queries:
            result["planner_llm_calls"] += 1
            queries = _rewrite_query(llm, current_query)
        logger.debug("agentic rag rewrite round=%s queries=%s", rewrite_round, queries)
        all_results = _retrieve_queries(queries, result, tenant_id=tenant_id,
                                        emotion=emotion, emotion_intensity=emotion_intensity)

        if not all_results:
            logger.debug("agentic rag rewrite round=%s returned no hits", rewrite_round)
            break

        formatted = _format_results(all_results)
        logger.debug("agentic rag rewrite round=%s retrieved=%s", rewrite_round, len(all_results))
        if _skip_eval:
            result["context"] = _build_context_string(all_results)
            result["sufficient"] = True
            break

        # 只有评估明确判定证据充分时才放行上下文。达到重试上限仍
        # 不充分时必须 fail closed，避免把“有结果”误当成“可回答”。
        result["planner_llm_calls"] += 1
        eval_result = _evaluate(llm, user_query, formatted)
        if eval_result.get("sufficient", False):
            result["context"] = _build_context_string(all_results)
            result["sufficient"] = True
            break
        if rewrite_round >= max(0, max_rounds):
            result["context"] = ""
            result["sufficient"] = False
            result["hits"] = []
            break
        next_queries = eval_result.get("new_queries") or []

    return result


_ENTITY_RULES_PATH = Path(__file__).resolve().parent.parent / "config" / "rag_entity_rules.json"
_DEFAULT_NEGATIVE_PHRASES = (
    "暂不支持", "尚不支持", "不支持", "没有", "未提供", "未提及",
    "无法", "不能", "不具备", "暂未", "尚未支持",
)
_DEFAULT_ENTITY_RULES = (
    ("xiaomi_phone", ("小米", "小米手机"), ("小米", "手机", "机型")),
    ("redmi_phone", ("红米", "redmi"), ("redmi", "红米", "手机")),
    ("phone_model", ("手机", "机型", "型号"), ("手机", "机型", "型号", "小米", "redmi")),
    ("wifi", ("wifi",), ("wifi", "wi-fi", "无线网络", "无线连接")),
    ("bluetooth", ("蓝牙",), ("蓝牙",)),
    ("invoice", ("发票",), ("发票", "开票")),
    ("refund", ("退款",), ("退款", "退货", "退换货")),
    ("warranty", ("保修",), ("保修", "维修", "售后")),
)


def _normalise_aliases(value: Any) -> Tuple[str, ...]:
    """Normalize an alias list, keeping order and discarding invalid values."""
    if not isinstance(value, list):
        return ()
    aliases = []
    for item in value:
        alias = str(item).strip().lower() if isinstance(item, str) else ""
        if alias and alias not in aliases:
            aliases.append(alias)
    return tuple(aliases)


@lru_cache(maxsize=1)
def _load_entity_grounding_rules() -> Tuple[Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...]], ...], Tuple[str, ...]]:
    """Load named-entity grounding rules, falling back safely on bad config.

    The JSON file is an operational configuration seam: adding a product entity
    or a support object should not require a Python release.  A malformed or
    missing file must never break the chat path, so the tested built-in rules
    remain the fail-safe fallback.
    """
    try:
        payload = json.loads(_ENTITY_RULES_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            raise ValueError("unsupported entity-rule schema")
        raw_entities = payload.get("entities")
        if not isinstance(raw_entities, list):
            raise ValueError("entities must be a list")

        rules = []
        seen_ids = set()
        for raw in raw_entities:
            if not isinstance(raw, dict):
                continue
            entity_id = raw.get("id")
            entity_id = entity_id.strip() if isinstance(entity_id, str) else ""
            query_aliases = _normalise_aliases(raw.get("query_aliases"))
            evidence_aliases = _normalise_aliases(raw.get("evidence_aliases"))
            if not entity_id or entity_id in seen_ids or not query_aliases or not evidence_aliases:
                logger.warning("Ignoring invalid RAG entity grounding rule: %r", raw)
                continue
            seen_ids.add(entity_id)
            rules.append((entity_id, query_aliases, evidence_aliases))

        negative_phrases = _normalise_aliases(payload.get("negative_phrases"))
        if not rules:
            raise ValueError("no valid entity grounding rules")
        return tuple(rules), (negative_phrases or _DEFAULT_NEGATIVE_PHRASES)
    except Exception as exc:
        logger.warning(
            "Could not load RAG entity grounding rules from %s; using built-in defaults: %s",
            _ENTITY_RULES_PATH,
            exc,
        )
        return _DEFAULT_ENTITY_RULES, _DEFAULT_NEGATIVE_PHRASES


def _has_requested_entity_evidence(query: str, hits: List[dict]) -> bool:
    """Require affirmative evidence for configured named support objects.

    A configured rule applies only when its ``query_aliases`` occur in the user
    query.  Its ``evidence_aliases`` must then occur affirmatively in retrieved
    chunks. A negative mention invalidates only that local mention window, so a
    negative chunk cannot hide an affirmative chunk elsewhere in the evidence.
    """
    if not hits:
        return False
    evidence = " ".join(
        f"{h.get('title', '')} {h.get('text', '')}"
        for h in hits if isinstance(h, dict)
    ).lower()
    query_lower = (query or "").lower()
    entity_rules, negative_phrases = _load_entity_grounding_rules()
    applied_rule = False
    for _entity_id, query_aliases, evidence_aliases in entity_rules:
        if not any(alias in query_lower for alias in query_aliases):
            continue
        applied_rule = True
        supported = False
        for alias in evidence_aliases:
            pos = evidence.find(alias)
            while pos >= 0:
                        # Include text before and after the object so a negative product
                # statement cannot be mistaken for positive evidence.
                local = evidence[max(0, pos - 16): min(len(evidence), pos + len(alias) + 24)]
                if not any(phrase in local for phrase in negative_phrases):
                    supported = True
                    break
                pos = evidence.find(alias, pos + len(alias))
            if supported:
                break
        if not supported:
            return False

    # Reject stale/foreign-domain requests when no current entity rule applies.
    # This is important after a knowledge-base migration: a generic non-empty
    # hit must not make an old smart-home query look grounded.
    if not applied_rule:
        stale_domain_aliases = ("空调", "智能音箱", "音箱", "smartlink", "x-100")
        for alias in stale_domain_aliases:
            if alias not in query_lower:
                continue
            positions = []
            start = 0
            while True:
                pos = evidence.find(alias, start)
                if pos < 0:
                    break
                positions.append(pos)
                start = pos + len(alias)
            if not positions or not any(
                not any(phrase in evidence[max(0, pos - 16): min(len(evidence), pos + len(alias) + 24)]
                           for phrase in negative_phrases)
                for pos in positions
            ):
                return False
    return True


def _retrieve_queries(queries: List[str], result: Dict[str, Any], *, tenant_id: str = "default",
                      emotion: str = "neutral", emotion_intensity: int = 1) -> List[dict]:
    """Retrieve each query, add grounded graph evidence, then deduplicate hits.

    Graph traversal is deliberately after the normal retrieval: it can only add
    chunks that have stored evidence, and never replaces the hybrid candidates.
    """
    all_results = []
    seen_titles = set()
    for q in queries:
        result["queries_tried"].append(q)
        hits = _backend_retrieve(q, top_k=3, emotion=emotion,
                                 emotion_intensity=emotion_intensity)
        hits = _augment_with_graph(q, hits, result, tenant_id=tenant_id)
        for h in hits:
            key = (h.get("id") or h.get("chunk_id") or h.get("title"), h.get("source"))
            if key not in seen_titles:
                seen_titles.add(key)
                all_results.append(h)
    # 语义 rerank 场景下应按 rerank_score 排序（最终相关性），fallback 到 score（RRF）
    all_results.sort(key=lambda x: float(x.get("rerank_score") or x.get("score") or 0), reverse=True)
    selected = all_results[:5]
    _remember_hits(result, selected)
    return selected


def _augment_with_graph(query: str, base_hits: List[dict], result: Dict[str, Any], *, tenant_id: str) -> List[dict]:
    """Supplement a retrieval round with source-backed graph traversal.

    Any database outage remains isolated to Graph-RAG and therefore preserves
    the established pgvector/TF-IDF answer path.
    """
    try:
        from .knowledge_graph import (PostgresKnowledgeGraph, extract_entities,
                                      merge_evidence)
        entities = extract_entities(query)
        for entity in entities:
            if entity not in result["graph_entities"]:
                result["graph_entities"].append(entity)
        if not entities:
            return base_hits
        graph_hits = PostgresKnowledgeGraph().expand(
            query, tenant_id=tenant_id, max_hops=2, limit=5)
        result["graph_hits"] += len(graph_hits)
        result["graph_used"] = bool(result["graph_used"] or graph_hits)
        return merge_evidence(base_hits, graph_hits, limit=5)
    except Exception:
        logger.debug("graph rag augmentation unavailable", exc_info=True)
        return base_hits


def _remember_hits(result: Dict[str, any], hits: List[dict]) -> None:
    """Keep a compact, deduplicated copy of retrieval hits for observability."""
    stored = result.setdefault("hits", [])
    seen = {(h.get("title"), h.get("source")) for h in stored if isinstance(h, dict)}
    for h in hits:
        if not isinstance(h, dict):
            continue
        key = (h.get("title"), h.get("source"))
        if key in seen:
            continue
        seen.add(key)
        stored.append({
            "title": h.get("title", ""),
            "source": h.get("source", ""),
            "score": float(h.get("score") or 0.0),
            # Keep the ranking diagnostics visible to the API and observability
            # panel; these fields are attached by the pgvector reranker.
            "rrf_score": float(h.get("rrf_score") or 0.0),
            "orig_score": float(h.get("orig_score") or 0.0),
            "rerank_score": float(h.get("rerank_score") or 0.0),
            "lexical_overlap": float(h.get("lexical_overlap") or 0.0),
            "reranker_provider": h.get("reranker_provider", ""),
            "reranker_model": h.get("reranker_model", ""),
            "text": str(h.get("text") or "")[:800],
            "child_evidence": [str(x)[:500] for x in (h.get("child_evidence") or []) if x],
            "graph_evidence": h.get("graph_evidence"),
        })


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _rewrite_query(llm, query: str) -> List[str]:
    """Ask LLM to generate alternative search queries."""
    try:
        # 修复：LLMClient.chat(messages, temperature=..., max_tokens=...) 没有
        # system 位置参数；旧写法把 REWRITE_PROMPT 传给了 temperature，又与
        # temperature=0.5 关键字冲突 → TypeError。system prompt 应放进 messages。
        text = llm.chat(
            [
                {"role": "system", "content": REWRITE_PROMPT},
                {"role": "user", "content": f"用户问题：{query}\n请生成搜索查询词。"},
            ],
            max_tokens=128,
            temperature=0.5,
        )
        # LLM output may contain Markdown/explanation and more than one JSON
        # value.  Do not use a greedy regex here: it can swallow two arrays and
        # make a valid rewrite silently fall back to rules.
        queries = parse_json_array(text)
        if queries:
            return queries[:3]
    except Exception:
        logger.warning("agentic RAG query rewrite failed; using rule fallback", exc_info=True)

    # Fallback: use original query + keyword extraction (no LLM needed)
    return _fallback_queries(query)


def _evaluate(llm, query: str, results_text: str) -> dict:
    """Ask LLM to evaluate if results are sufficient."""
    prompt = EVALUATE_PROMPT.format(query=query, results=results_text)
    try:
        return llm.chat_json(
            [{"role": "user", "content": prompt}],
            "你是一个评估助手，只返回 JSON。",
            max_tokens=256,
        )
    except Exception:
        # Preserve availability, but do not claim the evidence was judged.
        logger.warning("agentic RAG evidence evaluation failed; accepting retrieved evidence", exc_info=True)
        return {"sufficient": True, "reason": "evaluation unavailable", "new_queries": []}


def _format_results(results: List[dict]) -> str:
    """Format retrieval results for LLM evaluation."""
    lines = []
    for i, r in enumerate(results, 1):
        text_preview = r["text"][:200]
        lines.append(f"[{i}] {r['title']} (score={r['score']:.2f}, source={r['source']})\n{text_preview}")
    return "\n\n".join(lines)


def _build_context_string(results: List[dict]) -> str:
    """Build the final context string to inject into system prompt."""
    if not results:
        return ""
    parts = ["\n## 参考资料（知识库 · Agentic RAG）\n"]
    for i, r in enumerate(results, 1):
        # Parent text preserves conditions around the match; lead with the child
        # that actually matched so a long parent does not hide the answer after
        # a fixed prefix truncation.
        evidence = []
        seen = set()
        for text in list(r.get("child_evidence") or []) + [r.get("text", "")]:
            text = str(text).strip()
            if text and text not in seen:
                seen.add(text)
                evidence.append(text)
        text = "\n\n".join(evidence)
        if len(text) > 900:
            text = text[:900] + "..."
        parts.append(f"\n### [{i}] {r['title']}\n{text}\n")
    return "".join(parts)


def _truncate(text: str, max_len: int) -> str:
    """Truncate text to max_len characters."""
    if len(text) <= max_len:
        return text
    return text[:max_len]


def _fallback_queries(query: str) -> List[str]:
    """Generate search query variants without LLM — used when rewrite fails.

    Strips common stop words and generates keyword combinations.
    This is better than naive truncation because it preserves semantic keywords.
    """
    # Common Chinese stop words to strip for keyword extraction
    STOP_WORDS = {'的', '了', '是', '在', '有', '和', '就', '都', '而',
                  '与', '及', '这', '那', '吧', '吗', '呢', '啊', '哦',
                  '什么', '怎么', '如何', '可以', '能够', '请问', '一下',
                  '一下下', '帮我', '我想', '我要', '能不能', '有没有'}

    # 修复：旧版 `for w in query` 逐字符遍历，多字停用词（如"什么"）永远
    # 匹配不上，还会误删正常词里的单字（如"的哥"→"哥"）。改为按词遍历：
    # 先按长度降序把停用词整体剔除，再拼回核心关键词。
    import re as _re
    core = query
    for word in sorted(STOP_WORDS, key=len, reverse=True):
        core = core.replace(word, ' ')
    tokens = [t for t in _re.split(r'\s+', core) if t.strip()]
    core = ''.join(tokens)

    queries = [query]  # Always include original
    compact = ''.join(ch for ch in query.lower() if not ch.isspace())
    if any(token in compact for token in ('卖啥', '卖什么', '卖哪些', '有什么卖', '有啥')):
        queries.extend(['小米 Redmi 手机产品线 在售系列 型号', '小米手机 Redmi手机 产品介绍'])
    if core and core != query:
        queries.append(core)  # Core keywords without stop words
    if len(query) > 4:
        queries.append(_truncate(query, 4))  # Short version

    # Deduplicate while preserving order
    seen = set()
    result = []
    for q in queries:
        if q not in seen:
            seen.add(q)
            result.append(q)

    return result[:3]
