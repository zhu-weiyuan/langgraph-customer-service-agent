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

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger("agent.agentic_rag")

from .json_parsing import parse_json_array
from .llm_client import get_llm_client
from .rag import retrieve as rag_retrieve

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


def _gate_score(h: dict) -> float:
    """Read raw cross-encoder score for thresholds (boosted rerank_score is ranking-only)."""
    val = h.get("cross_encoder_score")
    if val is None:
        val = h.get("rerank_score", 0)
    return float(val or 0.0)


def _is_low_confidence(hits: list[dict], threshold: float = 0.35) -> bool:
    """判定检索置信度是否过低（需触发改写），读取未加 boost 的原始重排分。"""
    if not hits:
        return True
    top_score = max((_gate_score(h) for h in hits), default=0.0)
    return top_score < threshold


def _is_better_retrieval(original: list[dict], retry: list[dict]) -> bool:
    """判定 retry 检索是否优于 original（防改写变差）。"""
    if not retry:
        return False
    if not original:
        return True
    orig_top = max((_gate_score(h) for h in original), default=0.0)
    retry_top = max((_gate_score(h) for h in retry), default=0.0)
    return retry_top > orig_top


def _lowconf_rewrite_enabled() -> bool:
    """检查低置信改写是否启用（环境变量开关）。"""
    import os
    return os.getenv("AGENTIC_RAG_LOWCONF_REWRITE", "1").strip() in {"1", "true", "yes", "on"}


def agentic_rag(user_query: str, max_rounds: int = 2, *, tenant_id: str = "default",
                emotion: str = "neutral", emotion_intensity: int = 1,
                history_messages: list[dict] | None = None) -> dict[str, Any]:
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
        "graph_supervision": [],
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
        except Exception as exc:
            logger.warning("history query rewrite failed, using original query: %s", exc, exc_info=True)
            current_query = user_query

    # ── 域外一次性门控（以用户原始措辞判定，改写轮无法绕过）─────────
    # rag_backend.retrieve 对每条查询做 OOD 判定，但 LLM 改写后的变体
    # （如"旧业务 配网"）措辞改变后可能不再命中域外词表，导致域外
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
                        orig_top = max((_gate_score(h) for h in initial_hits), default=0.0)
                        retry_top = max((_gate_score(h) for h in retry_hits), default=0.0)
                        initial_hits = retry_hits
                        grounded = _has_requested_entity_evidence(normalized, retry_hits)
                        result["rounds"] = 2
                        logger.info("agentic rag fast mode: low-confidence rewrite improved result (top score %.3f → %.3f)",
                                    orig_top, retry_top)
            except Exception as exc:
                logger.warning("agentic rag fast mode: low-confidence rewrite failed, using original result: %s", exc)

        result["context"] = _build_context_string(initial_hits) if grounded else ""
        if not grounded:
            initial_hits = _supplement_missing_aspect_evidence(
                normalized, initial_hits, result,
                tenant_id=tenant_id, emotion=emotion, emotion_intensity=emotion_intensity,
            )
            grounded = _has_requested_entity_evidence(normalized, initial_hits)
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


def _normalise_aliases(value: Any) -> tuple[str, ...]:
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
def _load_entity_grounding_rules() -> tuple[tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...], tuple[str, ...]]:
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


import re as _re

_MODEL_TOKEN_BRAND_RE = _re.compile(
    r"(?:小米|红米|xiaomi|redmi)\s*(?:(?:k|note|turbo)\s*\d{2,3}|\d{2,3})"
    r"(?:\s*(?:ultra|pro\s*max|promax|pro|max|plus|t|s|se|fold|flip))*",
    _re.I,
)
_MODEL_TOKEN_CODE_RE = _re.compile(
    r"(?<![a-z0-9])(?:k|note|turbo)\s*\d{2,3}(?:\s*(?:ultra|pro\s*max|pro|max|s|至尊版))*"
    r"|(?<![a-z0-9])civi\s*\d(?:\s*(?:pro|s))?",
    _re.I,
)
_MODEL_COMPACT_STRIP_RE = _re.compile(r"[\s\-—_/()（）·]+")


def _model_nc(text: Any) -> str:
    return _MODEL_COMPACT_STRIP_RE.sub("", str(text or "").lower())


def _brand_variants(token_compact: str) -> set[str]:
    out = {token_compact}
    for zh, en in (("小米", "xiaomi"), ("红米", "redmi")):
        if token_compact.startswith(zh):
            out.add(en + token_compact[len(zh):])
        if token_compact.startswith(en):
            out.add(zh + token_compact[len(en):])
    return out


@lru_cache(maxsize=4)
def _model_catalog_index(signature: tuple = ()) -> tuple[list[tuple[str, str, frozenset]], dict]:
    """Build non-overlapping catalog alias list and canonical->aliases mapping.

    Uses phone_catalog items (cached per signature of model names) so grounding
    checks real model identities rather than generic words like "小米"/"手机".
    """
    from .phone_catalog import load_items
    items, _ = load_items(prefer_db=True)
    alias_pairs: list[tuple[str, str]] = []
    model_map: dict[str, set] = {}
    for m in items:
        name = m["model_name"]
        raw_als = {m.get("model_name"), m.get("model_id"), *(m.get("aliases") or [])}
        extra = set()
        for a in list(raw_als):
            if a:
                a2 = _re.sub(r"^(?:REDMI|Redmi|红米|Xiaomi|小米)\s*", "", str(a)).strip()
                if len(_model_nc(a2)) >= 3:
                    extra.add(a2)
        als_c = set()
        for a in raw_als | extra:
            ca = _model_nc(a)
            if len(ca) >= 3:
                alias_pairs.append((ca, name))
                als_c.add(ca)
        model_map[name] = als_c
    alias_pairs = sorted(set(alias_pairs), key=lambda x: (-len(x[0]), x[0]))
    return alias_pairs, model_map


def _extract_query_models(query: str) -> list[tuple[str, frozenset]]:
    """Extract named model entities in query -> [(label, compact_alias_set)]."""
    q = query or ""
    try:
        from .phone_catalog import load_items
        items, _ = load_items(prefer_db=True)
        sig = tuple(sorted(m["model_name"] for m in items))
        alias_pairs, model_map = _model_catalog_index(sig)
    except Exception as exc:
        logger.warning("model catalog index unavailable for grounding: %s", exc, exc_info=True)
        return []

    cq = _model_nc(q)
    c2o = []
    for oi, ch in enumerate(q.lower()):
        if not _MODEL_COMPACT_STRIP_RE.match(ch):
            c2o.append(oi)
    spans = []
    for ca, name in alias_pairs:
        pos = cq.find(ca)
        while pos >= 0:
            end = pos + len(ca)
            nxt = cq[end] if end < len(cq) else ""
            if not (nxt and nxt.isascii() and nxt.isalnum()) and pos < len(c2o) and end - 1 < len(c2o):
                os_i, oe_i = c2o[pos], c2o[end - 1] + 1
                if not any(s <= os_i and oe_i <= e for s, e, _ in spans):
                    spans.append((os_i, oe_i, name))
            pos = cq.find(ca, pos + 1)
    spans.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    clean = []
    for sp in spans:
        if not any(sp[0] < c[1] and c[0] < sp[1] for c in clean):
            clean.append(sp)

    out: list[tuple[str, frozenset]] = []
    used_names = set()
    for _, _, name in clean:
        if name not in used_names:
            used_names.add(name)
            out.append((name, frozenset(model_map[name])))

    # Also catch model-shaped tokens not in 1-year catalog (e.g. 小米15 Ultra or 虚构 小米99 Ultra)
    seen_tokens = []
    for pat in (_MODEL_TOKEN_BRAND_RE, _MODEL_TOKEN_CODE_RE):
        for m in pat.finditer(q):
            os_i, oe_i = m.span()
            # skip if overlapping a catalog model span OR an already accepted larger token span
            if any(os_i < c[1] and c[0] < oe_i for c in clean):
                continue
            if any(os_i >= s and oe_i <= e for s, e in seen_tokens):
                continue
            tok_c = _model_nc(m.group(0))
            if not any(ch.isdigit() for ch in tok_c):
                continue
            seen_tokens.append((os_i, oe_i))
            out.append((tok_c, frozenset(_brand_variants(tok_c))))
    return out


def _model_present_in_hits(aliases: frozenset, hits: list[dict]) -> bool:
    for h in hits:
        if not isinstance(h, dict):
            continue
        child_txt = " ".join(str(x) for x in (h.get("child_evidence") or []) if x)
        txt = _model_nc(f"{h.get('title', '')} {h.get('text', '')} {child_txt}")
        for al in aliases:
            if len(al) < 4 and not al.startswith(("小米", "红米", "xiaomi", "redmi")):
                continue
            idx = txt.find(al)
            while idx >= 0:
                end = idx + len(al)
                nxt = txt[end] if end < len(txt) else ""
                if not (nxt and nxt.isascii() and nxt.isalpha() and nxt in "pmsut"):
                    return True
                idx = txt.find(al, idx + 1)
    return False


def _models_supported(query: str, hits: list[dict]) -> bool:
    """Require every explicitly named phone model to appear in retrieved evidence."""
    models = _extract_query_models(query)
    if not models:
        return True
    missing = [label for label, als in models if not _model_present_in_hits(als, hits)]
    if missing:
        logger.info("grounding model-identity gate rejected: missing models=%s query=%s",
                    missing, (query or "")[:60])
        return False
    return True


def _has_requested_entity_evidence(query: str, hits: list[dict]) -> bool:
    """Require affirmative evidence for configured named support objects AND explicit model identities.

    A configured rule applies only when its ``query_aliases`` occur in the user
    query.  Its ``evidence_aliases`` must then occur affirmatively in retrieved
    chunks. A negative mention invalidates only that local mention window, so a
    negative chunk cannot hide an affirmative chunk elsewhere in the evidence.
    """
    if not _models_supported(query, hits):
        return False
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

    if not applied_rule:
        # 未命中具体实体规则时，至少要有一条非全否定证据；避免把
        # “当前产品不支持/无法……”这类否定片段当成已落地事实。
        def _has_affirmative_hit(hit: dict) -> bool:
            text = f"{hit.get('title', '')} {hit.get('text', '')}".strip()
            return bool(text) and not any(phrase in text for phrase in negative_phrases)

        return any(_has_affirmative_hit(hit) for hit in hits if isinstance(hit, dict))
    return True


def _retrieve_queries(queries: list[str], result: dict[str, Any], *, tenant_id: str = "default",
                      emotion: str = "neutral", emotion_intensity: int = 1) -> list[dict]:
    """Retrieve each query, add grounded graph evidence, then deduplicate hits.

    Graph traversal is deliberately after the normal retrieval: it can only add
    chunks that have stored evidence, and never replaces the hybrid candidates.
    """
    all_results = []
    seen_titles = set()
    for q in queries:
        result["queries_tried"].append(q)
        hits = _backend_retrieve(q, top_k=6, emotion=emotion,
                                 emotion_intensity=emotion_intensity)
        hits = _augment_with_graph(q, hits, result, tenant_id=tenant_id)
        for h in hits:
            key = (h.get("id") or h.get("chunk_id") or h.get("title"), h.get("source"))
            if key not in seen_titles:
                seen_titles.add(key)
                all_results.append(h)
    # 语义 rerank 场景下应按 rerank_score 排序（最终相关性），fallback 到 score（RRF）。
    # Graph 补充证据始终排在同轮直接召回之后，不参与跨分数尺度的直接比较。
    all_results.sort(key=lambda x: (
        1 if x.get("graph_supplement") else 0,
        -float(x.get("rerank_score") or x.get("score") or 0),
    ))
    base_items = [h for h in all_results if not h.get("graph_supplement")]
    graph_items = [h for h in all_results if h.get("graph_supplement")]
    # Reserve up to 2 slots for graph-only evidence so supplement is never 100%
    # crowded out by a full set of 5 base hits; fill remaining slots from base.
    chosen_graph = graph_items[:2]
    base_quota = max(3, 5 - len(chosen_graph))
    chosen_base = base_items[:base_quota]
    if len(chosen_base) + len(chosen_graph) < 5:
        chosen_graph = graph_items[: max(0, 5 - len(chosen_base))]
    selected = (chosen_base + chosen_graph)[:5]
    _remember_hits(result, selected)
    return selected


_ASPECT_SUPPLEMENT_QUERIES = {
    "battery": ("电池容量 续航 mAh", "电池容量 {model}"),
    "charging": ("有线充电功率 快充", "{model} 有线充电功率"),
    "price": ("官方售价 起售价", "{model} 官方价格"),
    "soc": ("处理器芯片 型号", "{model} 处理器"),
    "screen": ("屏幕尺寸 分辨率 刷新率", "{model} 屏幕参数"),
    "camera": ("后置相机 像素 主摄", "{model} 相机参数"),
    "memory": ("内存 存储 规格", "{model} 内存存储"),
    "warranty": ("整机保修期限 全国联保 保修政策", "{model} 保修政策"),
    "refund": ("七天无理由退货政策 退款条件", "{model} 退货政策"),
    "shipping": ("发货时间 物流配送时效", "{model} 发货物流"),
}


def _supplement_missing_aspect_evidence(
    query: str, hits: list[dict], result: dict[str, Any], *,
    tenant_id: str, emotion: str, emotion_intensity: int,
) -> list[dict]:
    """For multi-aspect questions ONLY: fetch evidence for an explicitly asked
    aspect missing from the merged top-5, so a secondary policy term (e.g. 保修)
    does not cause otherwise grounded facts (e.g. 电池容量) to be discarded.

    Keeps fail-closed semantics: returns the merged pool to the unchanged
    ``_has_requested_entity_evidence`` gate, which still decides ``sufficient``
    and ``context`` (``""`` when any required rule remains unsupported).
    """
    try:
        import re as _re

        from .graph_supervisor import query_aspects
    except Exception as exc:
        logger.warning("aspect query analyzer unavailable, skip supplement: %s", exc, exc_info=True)
        return hits
    aspects = query_aspects(query)
    if len(aspects) < 2:
        return hits  # single-aspect queries keep original single-shot behavior

    def _blob(hs: list[dict]) -> str:
        return " ".join(f"{h.get('title', '')} {h.get('text', '') or h.get('content', '')}" for h in hs)

    blob = _blob(hits)
    missing = [name for name, pat in aspects.items() if not _re.search(pat, blob, _re.I)]
    if not missing:
        return hits

    # Identify target model anchor so sibling-model catalog cards are not
    # preferred ahead of the exact requested model's chunks.
    model_label = ""
    try:
        from .knowledge_graph import _is_model_entity, extract_entities
        models = [e for e in extract_entities(query) if _is_model_entity(e)]
        model_label = models[0] if models else ""
    except Exception:
        model_label = ""

    base_sorted = sorted(
        hits or [],
        key=lambda h: 0 if (model_label and model_label.lower() in _blob([h]).lower()) else 1,
    )
    added: list[dict] = []
    seen = {(h.get("id") or h.get("title"), h.get("source")) for h in base_sorted}
    for name in missing[:2]:
        spec = _ASPECT_SUPPLEMENT_QUERIES.get(name)
        if not spec:
            continue
        policy_q, model_q = spec
        # Store-wide policy aspects use pure policy phrasing so generic
        # warranty/refund docs are not drowned out by phone spec tables;
        # model-specific spec aspects include the target model anchor.
        if name in {"warranty", "refund", "shipping"} or not model_label:
            eq = policy_q
        else:
            eq = model_q.format(model=model_label)
        result.setdefault("queries_tried", []).append(eq)
        try:
            extra = _backend_retrieve(eq, top_k=3, emotion=emotion, emotion_intensity=emotion_intensity) or []
        except Exception as exc:
            logger.warning("aspect supplement retrieve failed for query=%s: %s", eq, exc, exc_info=True)
            extra = []
        rx = _re.compile(aspects[name], _re.I)
        for h in extra:
            text = f"{h.get('title', '')} {h.get('text', '') or h.get('content', '')}"
            key = (h.get("id") or h.get("title"), h.get("source"))
            if key not in seen and rx.search(text):
                seen.add(key)
                added.append(h)
                break
        if len(added) >= 2:
            break

    if not added:
        return hits
    merged = base_sorted[: max(0, 5 - len(added))] + added[:2]
    return merged[:5]


def _augment_with_graph(query: str, base_hits: list[dict], result: dict[str, Any], *, tenant_id: str) -> list[dict]:
    """Supplement a retrieval round with source-backed graph traversal.

    With ``GRAPH_SUPERVISOR_ENABLED`` (default on), a sufficiency supervisor steps
    hop-by-hop: it stops after hop 1 when evidence already covers the asked
    aspects, and only takes up to ``GRAPH_SUPERVISOR_MAX_EXTRA_HOPS`` (default 2)
    extra hops when evidence is insufficient — filtering noise hits.  Set the
    flag to 0 to fall back to legacy fixed max_hops=2 expansion.

    Any database outage remains isolated to Graph-RAG and therefore preserves
    the established pgvector/TF-IDF answer path.
    """
    try:
        import os as _os
        if _os.getenv("GRAPH_RAG_ENABLED", "1").strip().lower() in {"0", "false", "no", "off"}:
            return base_hits
        from .knowledge_graph import (
            PostgresKnowledgeGraph,
            extract_entities,
            merge_evidence,
        )
        entities = extract_entities(query)
        for entity in entities:
            if entity not in result["graph_entities"]:
                result["graph_entities"].append(entity)
        if not entities:
            return base_hits
        flag = _os.getenv("GRAPH_SUPERVISOR_ENABLED", "1").strip().lower()
        if flag in {"0", "false", "no", "off"}:
            graph_hits = PostgresKnowledgeGraph().expand(
                query, tenant_id=tenant_id, max_hops=2, limit=5)
            result["graph_hits"] += len(graph_hits)
            result["graph_used"] = bool(result["graph_used"] or graph_hits)
            # Pass full pool size so graph-only chunks are NOT sliced off here;
            # _retrieve_queries reserves up to 2 Top-5 slots for graph supplements.
            return merge_evidence(base_hits, graph_hits,
                                  limit=len(base_hits) + max(1, len(graph_hits)))

        from .graph_supervisor import retrieve_supervised_graph
        try:
            max_extra = int(_os.getenv("GRAPH_SUPERVISOR_MAX_EXTRA_HOPS", "2"))
        except (TypeError, ValueError):
            max_extra = 2
        try:
            sup_limit = max(1, int(_os.getenv("GRAPH_SUPERVISOR_LIMIT", "3")))
        except (TypeError, ValueError):
            sup_limit = 3
        graph_hits, trace = retrieve_supervised_graph(
            query, tenant_id=tenant_id, limit=sup_limit, max_extra_hops=max_extra,
        )
        trace_list = result.setdefault("graph_supervision", [])
        if isinstance(trace_list, list) and len(trace_list) < 6:
            trace_list.append(trace)
        result["graph_hits"] += len(graph_hits)
        result["graph_used"] = bool(result["graph_used"] or graph_hits)
        return merge_evidence(base_hits, graph_hits,
                              limit=len(base_hits) + max(1, len(graph_hits)))
    except Exception as exc:
        logger.warning("graph rag augmentation degraded, using base hits: %s", exc, exc_info=True)
        return base_hits


def _remember_hits(result: dict[str, any], hits: list[dict]) -> None:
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

def _rewrite_query(llm, query: str) -> list[str]:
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


def _format_results(results: list[dict]) -> str:
    """Format retrieval results for LLM evaluation."""
    lines = []
    for i, r in enumerate(results, 1):
        text_preview = r["text"][:200]
        lines.append(f"[{i}] {r['title']} (score={r['score']:.2f}, source={r['source']})\n{text_preview}")
    return "\n\n".join(lines)


def _build_context_string(results: list[dict]) -> str:
    """Build the final context string to inject into system prompt."""
    if not results:
        return ""
    parts = ["\n## 参考资料（知识库 · Agentic RAG）\n"]
    for r in results:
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
        graph_line = _format_graph_evidence(r.get("graph_evidence"))
        parts.append(f"\n### 资料：{r['title']}\n{text}{graph_line}\n")
    return "".join(parts)


def _format_graph_evidence(ge: Any) -> str:
    """Render graph relation triples into LLM-readable evidence lines (never silently drop)."""
    if not ge:
        return ""
    items = ge if isinstance(ge, list) else [ge]
    lines = []
    for item in items[:3]:
        if not isinstance(item, dict):
            continue
        subj = str(item.get("subject") or "").strip()
        obj = str(item.get("object") or "").strip()
        pred = str(item.get("predicate") or "related_to").strip()
        if not (subj and obj):
            continue
        quote = str(item.get("quote") or "").strip().replace("\n", " ")
        line = f"知识图谱关系：{subj} —{pred}→ {obj}"
        if quote:
            line += f"（关系原文摘录：{quote[:120]}）"
        lines.append(line)
    return ("\n" + "\n".join(lines)) if lines else ""


def _truncate(text: str, max_len: int) -> str:
    """Truncate text to max_len characters."""
    if len(text) <= max_len:
        return text
    return text[:max_len]


def _fallback_queries(query: str) -> list[str]:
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
