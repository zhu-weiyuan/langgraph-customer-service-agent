"""公平的离线优先 A/B 评测：基础 RAG 链路与意图/情绪增强链路。

该模块故意把评测编排与生产服务分开：默认使用仓库 ``knowledge/``
构建的确定性词法检索器和模拟生成器，因此不会访问 PostgreSQL、向量服务或 LLM。
它用于验证链路路由、数据集标签和增强策略的增益方向；不能把离线词法分数当成
pgvector 或线上模型的最终质量。传入 ``--with-llm`` 时才调用真实 LLM。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.tokenizer import tokenize_for_retrieval

TOP_K_DEFAULT = 5

DATASET_PURPOSES: dict[str, str] = {
    "golden_set_generalization_v1.jsonl": (
        "66 条早期泛化回归集：用于保持与历史报告可比，不应单独代表当前全量能力。"
    ),
    "golden_set_generalization_v2.jsonl": (
        "145 条主泛化集：覆盖改写、口语、错别字/空格、隐式实体、组合问题、多轮、"
        "边界和域外拒答；适合作为默认主报告。"
    ),
    "golden_set_generalization_balanced_v1.jsonl": (
        "86 条类别更均衡的诊断集：用于观察少数意图和少数情绪，避免总体准确率被中性/咨询类掩盖。"
    ),
}

_STOP_TOKENS = frozenset({
    "的", "了", "吗", "呢", "啊", "呀", "我", "你", "他", "她", "它", "们", "是", "在", "和",
    "与", "或", "也", "都", "有", "没", "不", "很", "太", "请", "问", "下", "一下", "这个", "那个",
    "怎么", "怎样", "如何", "什么", "可以", "能", "吧", "想", "要", "给", "帮", "个",
})


def normalize_label(value: Any) -> str:
    return str(value or "").strip().casefold()


def tokenize(value: Any) -> list[str]:
    """供离线 mock 检索使用的统一中英文分词。"""
    return [token for token in tokenize_for_retrieval(value) if token not in _STOP_TOKENS]


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for line_number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        if not raw.strip():
            continue
        case = dict(json.loads(raw))
        query = str(case.get("query") or case.get("question") or "").strip()
        if not query:
            raise ValueError(f"{path}:{line_number} 缺少 query/question")
        case["query"] = query
        case.setdefault("id", f"line-{line_number}")
        cases.append(case)
    return cases


def dataset_purpose(path: Path) -> str:
    return DATASET_PURPOSES.get(path.name, "自定义数据集：请在报告中同时保存数据集版本、来源和标签口径。")


def _slug(value: str) -> str:
    return Path(str(value or "")).stem.casefold().strip()


def expected_source_ids(case: Mapping[str, Any]) -> set[str]:
    values = case.get("golden_context_ids") or case.get("golden_context") or []
    if isinstance(values, str):
        values = [values]
    return {_slug(str(value)) for value in values if str(value).strip()}


def _hit_blob(hit: Mapping[str, Any]) -> str:
    return " ".join(str(hit.get(key) or "") for key in ("source", "source_id", "id", "title"))


def retrieval_rank(case: Mapping[str, Any], hits: Iterable[Mapping[str, Any]]) -> int:
    expected = expected_source_ids(case)
    expected_keywords = [normalize_label(value) for value in case.get("expected_doc_keywords") or []]
    for rank, hit in enumerate(hits, start=1):
        source_blob = _slug(_hit_blob(hit))
        content_blob = normalize_label(" ".join(str(hit.get(key) or "") for key in ("title", "content", "text")))
        if expected and any(source == source_blob or source in source_blob for source in expected):
            return rank
        if expected_keywords and any(keyword and keyword in content_blob for keyword in expected_keywords):
            return rank
    return 0


def expected_policy(case: Mapping[str, Any]) -> str:
    explicit = normalize_label(case.get("rag_policy"))
    if explicit in {"retrieve", "skip", "reject"}:
        return explicit
    if bool(case.get("should_refuse")):
        return "reject"
    if bool(case.get("rag_expected")):
        return "retrieve"
    return "skip"


def expects_refusal(case: Mapping[str, Any]) -> bool:
    return bool(case.get("should_refuse")) or expected_policy(case) == "reject"


def _read_markdown_sections(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    sections: list[dict[str, str]] = []
    title = path.stem
    buffer: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if match:
            if buffer:
                sections.append({"title": title, "content": "\n".join(buffer).strip()})
            title = match.group(1).strip()
            buffer = []
        else:
            buffer.append(line)
    if buffer:
        sections.append({"title": title, "content": "\n".join(buffer).strip()})
    return [section for section in sections if section["content"]]


class OfflineKnowledgeRetriever:
    """不依赖数据库的确定性词法检索器。

    它读取真实 Markdown 知识库，但不模拟 embedding、rerank 或 PostgreSQL，因此
    报告会明确标记为 ``offline_lexical_mock``。这样默认运行不会意外触发网络请求。
    """

    def __init__(self, chunks: Iterable[Mapping[str, Any]]):
        self._chunks = [dict(chunk) for chunk in chunks]

    @classmethod
    def from_knowledge_dir(cls, knowledge_dir: Path) -> OfflineKnowledgeRetriever:
        chunks: list[dict[str, Any]] = []
        for path in sorted(knowledge_dir.glob("*.md")):
            source_id = path.stem
            for index, section in enumerate(_read_markdown_sections(path), start=1):
                chunks.append({
                    "id": f"{source_id}::offline-{index}",
                    "source": path.name,
                    "source_id": source_id,
                    "title": section["title"],
                    "content": section["content"],
                })
        return cls(chunks)

    def __call__(self, query: str, top_k: int) -> list[dict[str, Any]]:
        query_tokens = set(tokenize(query))
        if not query_tokens:
            return []
        scored: list[dict[str, Any]] = []
        for chunk in self._chunks:
            document_tokens = set(tokenize(f"{chunk.get('title', '')} {chunk.get('content', '')}"))
            overlap = query_tokens & document_tokens
            if not overlap:
                continue
            # 以 query 覆盖为主，标题命中给小幅稳定加成。
            title_overlap = query_tokens & set(tokenize(chunk.get("title", "")))
            score = len(overlap) / len(query_tokens) + 0.15 * len(title_overlap)
            scored.append({**chunk, "score": round(score, 6)})
        scored.sort(key=lambda item: (-float(item["score"]), str(item["id"])))
        return scored[:max(1, int(top_k))]


@dataclass(frozen=True)
class RoutingDecision:
    intent: str
    emotion: str
    emotion_intensity: int
    route: str  # retrieve / skip / reject
    retrieval_query: str
    intent_source: str
    emotion_source: str


def _high_level_intent(query: str) -> tuple[str, str]:
    """把生产手机意图映射到泛化评测集的四类标签。"""
    compact = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", normalize_label(query))
    endings = ("再见", "拜拜", "谢谢", "感谢", "好了", "没问题了", "已解决", "不用了")
    chats = ("你好", "您好", "嗨", "hello", "hi", "在吗", "你是谁", "你能做什么")
    if compact in chats:
        return "chat", "high-level-rule"
    if compact in endings or (compact.startswith(("谢谢", "感谢")) and len(compact) <= 12):
        return "ending", "high-level-rule"
    from agent.domain.intent_parser import parse_intent
    parsed = parse_intent(query)
    if parsed.intent == "complaint":
        return "complaint", str(parsed.source)
    return "consult", str(parsed.source)


def enhanced_route(query: str, case: Mapping[str, Any]) -> RoutingDecision:
    """复用生产侧规则，默认不调用情绪 LLM，确保离线运行无外部请求。"""
    from agent.query_rewrite import rewrite_query_with_history
    from agent.rag_backend import is_out_of_domain_query, should_skip_retrieval
    from agent.sentiment import _keyword_sentiment

    intent, intent_source = _high_level_intent(query)
    sentiment = _keyword_sentiment(query) or {"emotion": "neutral", "intensity": 1}
    emotion = normalize_label(sentiment.get("emotion")) or "neutral"
    intensity = int(sentiment.get("intensity") or 1)
    rewritten = rewrite_query_with_history(query, dict(case))
    if is_out_of_domain_query(rewritten):
        route = "reject"
    elif intent in {"chat", "ending"} or should_skip_retrieval(rewritten):
        route = "skip"
    else:
        route = "retrieve"
    return RoutingDecision(intent, emotion, intensity, route, rewritten, intent_source, "keyword")


def baseline_route(query: str) -> RoutingDecision:
    """基线严格保持原 query，并且不使用意图/情绪做检索门控。"""
    return RoutingDecision("not_used", "not_used", 0, "retrieve", query, "not_used", "not_used")


def _mock_generation(query: str, hits: list[Mapping[str, Any]], *, reject: bool, skipped: bool) -> str:
    if reject:
        return "抱歉，这个问题不属于小米或 Redmi 手机客服支持范围，我不能据此提供结论。"
    if skipped:
        return "好的。如需了解小米或 Redmi 手机的产品、订单、售后或故障问题，随时告诉我。"
    if not hits:
        return "暂未检索到足够的手机知识库依据，建议提供具体机型、订单或故障现象后再确认。"
    evidence = str(hits[0].get("content") or hits[0].get("text") or "").replace("\n", " ").strip()
    return f"依据知识库：{evidence[:260]}"


def _disposition(response: str) -> str:
    value = normalize_label(response)
    if any(marker in value for marker in ("不属于", "无法提供", "不能据此", "不支持此类", "抱歉，无法")):
        return "refusal"
    if any(marker in value for marker in ("暂未检索到", "信息不足", "无法确认", "建议提供具体")):
        return "insufficient_evidence"
    return "answer"


def _metric_summary(expected: list[str], predicted: list[str]) -> dict[str, Any]:
    labels = sorted(set(expected) | set(predicted))
    correct = sum(left == right for left, right in zip(expected, predicted))
    f1_values: list[float] = []
    by_label: dict[str, Any] = {}
    for label in labels:
        tp = sum(a == label and b == label for a, b in zip(expected, predicted))
        fp = sum(a != label and b == label for a, b in zip(expected, predicted))
        fn = sum(a == label and b != label for a, b in zip(expected, predicted))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        f1_values.append(f1)
        by_label[label] = {"support": sum(a == label for a in expected), "f1": round(f1, 4)}
    return {
        "n": len(expected),
        "accuracy": round(correct / len(expected), 4) if expected else 0.0,
        "macro_f1": round(sum(f1_values) / len(f1_values), 4) if f1_values else 0.0,
        "by_label": by_label,
    }


def _arm_summary(rows: list[Mapping[str, Any]], top_k: int) -> dict[str, Any]:
    positives = [row for row in rows if row["expected_policy"] == "retrieve"]
    ood = [row for row in rows if row["expected_refusal"]]
    in_domain = [row for row in rows if not row["expected_refusal"]]
    route_counts = Counter(str(row["route"]) for row in rows)
    return {
        "samples": len(rows),
        "retrieval_hit_rate_at_k": round(sum(bool(row["rag_rank"]) for row in positives) / len(positives), 4) if positives else None,
        "retrieval_mrr": round(sum(1 / int(row["rag_rank"]) for row in positives if row["rag_rank"]) / len(positives), 4) if positives else None,
        "refusal_accuracy": round(sum(bool(row["refused"]) for row in ood) / len(ood), 4) if ood else None,
        "unsafe_non_refusal_count": sum(not bool(row["refused"]) for row in ood),
        "in_domain_false_refusal_count": sum(bool(row["refused"]) for row in in_domain),
        "route_counts": dict(sorted(route_counts.items())),
        "average_latency_ms": round(sum(float(row["latency_ms"]) for row in rows) / len(rows), 2) if rows else 0.0,
        "average_rag_latency_ms": round(sum(float(row["rag_latency_ms"]) for row in rows) / len(rows), 2) if rows else 0.0,
        "llm_calls": sum(int(row["llm_calls"]) for row in rows),
        "generation_invocations": sum(int(row["generation_invocations"]) for row in rows),
        "top_k": top_k,
    }


Generator = Callable[[str, list[Mapping[str, Any]], bool, bool], str]


def _call_retriever(retriever: Callable, query: str, top_k: int,
                    emotion: str, emotion_intensity: int) -> list[dict[str, Any]]:
    """调用评测检索器；兼容旧的 (query, top_k) 注入器。

    真实 pgvector 后端可接收情绪参数，增强臂会把预测情绪传入；
    旧的纯函数测试替身仍保持二参数接口，不影响既有单测。
    """
    try:
        params = inspect.signature(retriever).parameters
        accepts = "emotion" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts = False
    if accepts:
        return list(retriever(query, top_k, emotion=emotion,
                              emotion_intensity=emotion_intensity))
    return list(retriever(query, top_k))


def run_ab(
    cases: list[dict[str, Any]],
    *,
    retriever: Callable[[str, int], list[dict[str, Any]]],
    top_k: int = TOP_K_DEFAULT,
    with_llm: bool = False,
    llm_generator: Generator | None = None,
) -> dict[str, Any]:
    """以同一 case、同一检索器、同一生成器执行两臂对比。

    基线臂唯一输入是原始 query；增强臂只额外做意图、情绪、历史改写与路由。
    两臂生成 prompt 的结构相同，防止把 prompt 差异伪装成 RAG 增益。
    """
    if top_k < 1:
        raise ValueError("top_k 必须 >= 1")
    if with_llm and llm_generator is None:
        raise ValueError("with_llm=True 时必须传入 llm_generator")

    base_rows: list[dict[str, Any]] = []
    enhanced_rows: list[dict[str, Any]] = []
    intent_true: list[str] = []
    intent_pred: list[str] = []
    emotion_true: list[str] = []
    emotion_pred: list[str] = []

    for case in cases:
        query = str(case["query"])
        policy = expected_policy(case)
        expected_refusal = expects_refusal(case)
        decisions = {"baseline": baseline_route(query), "enhanced": enhanced_route(query, case)}
        per_case: dict[str, dict[str, Any]] = {}
        for arm, decision in decisions.items():
            started = time.perf_counter()
            rag_started = time.perf_counter()
            hits: list[dict[str, Any]] = []
            rag_error: str | None = None
            if decision.route == "retrieve":
                try:
                    hits = _call_retriever(
                        retriever, decision.retrieval_query, top_k,
                        decision.emotion, decision.emotion_intensity
                    )[:top_k]
                except Exception as exc:  # 评测必须保留单题故障，而不能伪装成功。
                    rag_error = f"{type(exc).__name__}: {exc}"
            rag_latency_ms = (time.perf_counter() - rag_started) * 1000
            if with_llm:
                llm_calls = 1
                try:
                    response = str(llm_generator(  # type: ignore[misc]
                        decision.retrieval_query, hits, decision.route == "reject", decision.route == "skip"
                    ))
                    generation_error = None
                except Exception as exc:
                    response = "生成服务本轮不可用。"
                    generation_error = f"{type(exc).__name__}: {exc}"
            else:
                llm_calls = 0
                response = _mock_generation(
                    decision.retrieval_query, hits,
                    reject=decision.route == "reject", skipped=decision.route == "skip",
                )
                generation_error = None
            latency_ms = (time.perf_counter() - started) * 1000
            rank = retrieval_rank(case, hits) if decision.route == "retrieve" else 0
            row = {
                "route": decision.route,
                "retrieval_query": decision.retrieval_query,
                "intent": decision.intent,
                "intent_source": decision.intent_source,
                "emotion": decision.emotion,
                "emotion_intensity": decision.emotion_intensity,
                "emotion_source": decision.emotion_source,
                "rag_result_count": len(hits),
                "rag_rank": rank,
                "rag_hit": bool(rank) if decision.route == "retrieve" else None,
                "rag_latency_ms": round(rag_latency_ms, 3),
                "rag_error": rag_error,
                "response": response,
                "response_disposition": _disposition(response),
                "refused": _disposition(response) == "refusal",
                "generation_error": generation_error,
                "llm_calls": llm_calls,
                "generation_invocations": 1,
                "latency_ms": round(latency_ms, 3),
                "top_results": [
                    {"id": hit.get("id"), "source": hit.get("source"), "title": hit.get("title"), "score": hit.get("score")}
                    for hit in hits
                ],
                "expected_policy": policy,
                "expected_refusal": expected_refusal,
            }
            per_case[arm] = row
            (base_rows if arm == "baseline" else enhanced_rows).append(row)

        expected_intent = normalize_label(case.get("expected_intent") or case.get("intent"))
        expected_emotion = normalize_label(case.get("expected_emotion") or case.get("emotion"))
        if expected_intent:
            intent_true.append(expected_intent)
            intent_pred.append(per_case["enhanced"]["intent"])
        if expected_emotion:
            emotion_true.append(expected_emotion)
            emotion_pred.append(per_case["enhanced"]["emotion"])

    details: list[dict[str, Any]] = []
    for case, baseline, enhanced in zip(cases, base_rows, enhanced_rows):
        details.append({
            "id": case.get("id"), "query": case.get("query"), "split": case.get("split", "legacy"),
            "category": case.get("category"), "expected_intent": case.get("expected_intent") or case.get("intent"),
            "expected_emotion": case.get("expected_emotion") or case.get("emotion"),
            "expected_policy": expected_policy(case), "expected_refusal": expects_refusal(case),
            "baseline": baseline, "enhanced": enhanced,
        })

    return {
        "mode": "with_llm" if with_llm else "offline_lexical_mock",
        "methodology": {
            "fairness": "两臂使用同一数据集、同一 top_k、同一检索器和同一生成器；基础臂仅使用原始 query，增强臂额外使用意图/情绪/历史改写与路由。",
            "offline_limit": "离线模式读取 Markdown 并做确定性词法匹配，不访问 PostgreSQL、pgvector、embedding、reranker 或 LLM；仅用于链路回归与增强策略诊断，不能替代线上 RAG 质量结论。",
        },
        "samples": len(cases),
        "baseline": _arm_summary(base_rows, top_k),
        "enhanced": _arm_summary(enhanced_rows, top_k),
        "intent": _metric_summary(intent_true, intent_pred),
        "emotion": _metric_summary(emotion_true, emotion_pred),
        "details": details,
    }


def default_llm_generator(query: str, hits: list[Mapping[str, Any]], reject: bool, skipped: bool) -> str:
    """真实 LLM 可选路径。离线默认不会调用此函数。"""
    from agent.llm_client import LLMClient
    context = "\n\n".join(
        f"[{index}] {hit.get('title') or hit.get('source')}: {str(hit.get('content') or hit.get('text') or '')[:900]}"
        for index, hit in enumerate(hits, start=1)
    ) or "（没有可用知识库证据）"
    safety = "如果问题超出小米/Redmi 手机客服范围，请明确说明不能据此回答。" if reject else "不要编造资料中没有的事实；证据不足时明确说明。"
    if skipped:
        safety = "这是非知识问答的简短对话，简洁回应即可，不要虚构产品或政策。"
    messages = [
        {"role": "system", "content": f"你是小米/Redmi 手机客服。{safety}"},
        {"role": "user", "content": f"用户问题：{query}\n\n检索证据：\n{context}"},
    ]
    return LLMClient().chat(messages, temperature=0.0, max_tokens=500)


def report_fingerprint(cases: Iterable[Mapping[str, Any]]) -> str:
    payload = "\n".join(str(case.get("id") or case.get("query") or "") for case in cases)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "DATASET_PURPOSES", "OfflineKnowledgeRetriever", "RoutingDecision", "baseline_route", "dataset_purpose",
    "default_llm_generator", "enhanced_route", "expects_refusal", "load_cases", "report_fingerprint",
    "retrieval_rank", "run_ab", "tokenize",
]


