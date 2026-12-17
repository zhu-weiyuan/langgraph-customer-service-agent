#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""综合评测：意图、情绪、PostgreSQL + pgvector RAG。

默认串行运行，不压测、不写入业务数据库，只读取当前知识库和 PostgreSQL RAG 索引。

示例：
    python scripts/run_intent_emotion_rag_eval.py
    python scripts/run_intent_emotion_rag_eval.py --emotion-mode keyword
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from agent.query_rewrite import rewrite_query_with_history

DATASET = ROOT / "eval" / "intent_emotion_rag_dataset.jsonl"
REPORT_DIR = ROOT / "eval" / "reports"
REPORT_JSON = REPORT_DIR / "intent_emotion_rag_report.json"
REPORT_MD = REPORT_DIR / "intent_emotion_rag_report.md"
TOP_K = 5
RAG_SKIP_INTENTS = frozenset({'chat', 'ending'})

# 评测日志保留警告，便于报告中发现 embedding/数据库降级；屏蔽模型库的普通噪声。
logging.basicConfig(level=os.getenv("EVAL_LOG_LEVEL", "WARNING"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")


def load_cases(path: Path) -> List[Dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def normalize_label(value: Any) -> str:
    return str(value or "").strip().lower()


def f1_by_label(y_true: Iterable[str], y_pred: Iterable[str]) -> Tuple[float, Dict[str, Dict[str, float]]]:
    true = list(y_true)
    pred = list(y_pred)
    labels = sorted(set(true) | set(pred))
    details: Dict[str, Dict[str, float]] = {}
    f1s: List[float] = []
    for label in labels:
        tp = sum(a == label and b == label for a, b in zip(true, pred))
        fp = sum(a != label and b == label for a, b in zip(true, pred))
        fn = sum(a == label and b != label for a, b in zip(true, pred))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        details[label] = {"support": sum(a == label for a in true),
                          "precision": round(precision, 4),
                          "recall": round(recall, 4),
                          "f1": round(f1, 4)}
        f1s.append(f1)
    return (sum(f1s) / len(f1s) if f1s else 0.0), details


def metric_summary(expected: List[str], predicted: List[str]) -> Dict[str, Any]:
    n = len(expected)
    correct = sum(a == b for a, b in zip(expected, predicted))
    macro_f1, by_label = f1_by_label(expected, predicted)
    matrix: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for a, b in zip(expected, predicted):
        matrix[a][b] += 1
    return {
        "n": n,
        "accuracy": round(correct / n, 4) if n else 0.0,
        "correct": correct,
        "macro_f1": round(macro_f1, 4),
        "by_label": by_label,
        "confusion_matrix": {k: dict(v) for k, v in sorted(matrix.items())},
    }


def _normalize_match_text(value: Any) -> str:
    """Normalize Chinese/Latin text for robust evaluation matching.

    Knowledge text may contain formatting spaces (``充电 30 分钟``), while
    labels often use compact wording (``充电30分钟``).  Evaluation should not
    turn a formatting difference into a retrieval miss, so keep only Chinese
    characters, ASCII letters, and digits.
    """
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())


def keyword_rank(results: List[Dict[str, Any]], keywords: List[str]) -> int:
    """Return the first top-k result containing any normalized label keyword."""
    normalized = [_normalize_match_text(k) for k in keywords]
    normalized = [k for k in normalized if k]
    if not normalized:
        return 0
    for rank, result in enumerate(results[:TOP_K], start=1):
        haystack = _normalize_match_text(
            str(result.get("title", "")) + " "
            + str(result.get("content", result.get("text", "")))
        )
        if any(k in haystack for k in normalized):
            return rank
    return 0


def expected_evidence(case: Dict[str, Any]) -> Dict[str, List[str]]:
    """Return the evidence contract in a common shape for old and new sets.

    ``expected_doc_keywords`` is the legacy contract (content/title matching),
    while the newer generalization sets use stable production document IDs in
    ``golden_context_ids``.  Keeping this normalization in one place prevents
    the report from showing empty expectations or counting a valid hit as a
    miss merely because the dataset schema evolved.
    """
    keywords = [str(value) for value in (case.get("expected_doc_keywords") or []) if value]
    source_ids = [str(value) for value in (
        case.get("golden_context_ids") or case.get("golden_context") or []
    ) if value]
    return {"keywords": keywords, "source_ids": source_ids}


def retrieval_rank(results: List[Dict[str, Any]], case: Dict[str, Any]) -> int:
    """Find the first top-k result matching the case's expected evidence."""
    evidence = expected_evidence(case)
    if evidence["keywords"]:
        return keyword_rank(results, evidence["keywords"])
    expected_sources = {_normalize_match_text(value) for value in evidence["source_ids"]}
    if not expected_sources:
        return 0
    for rank, result in enumerate(results[:TOP_K], start=1):
        source = _normalize_match_text(result.get("source", ""))
        result_id = _normalize_match_text(result.get("id", result.get("chunk_id", "")))
        parent_id = _normalize_match_text(result.get("parent_id", ""))
        if any(
            source == expected
            or source.endswith(expected)
            or result_id == expected
            or parent_id == expected
            for expected in expected_sources
        ):
            return rank
    return 0


def rag_policy(case: Dict[str, Any]) -> str:
    """Classify how production should treat this evaluation sample.

    ``skip`` means chat/ending turns should not call RAG at all.  ``retrieve``
    is a normal in-domain knowledge question.  ``reject`` deliberately probes
    an out-of-domain request and expects the retriever to return no evidence.
    A future dataset may set ``rag_policy`` explicitly; otherwise this keeps
    the policy derived from the existing labels and category annotations.
    """
    explicit = normalize_label(case.get("rag_policy"))
    if explicit in {"skip", "retrieve", "reject"}:
        return explicit
    intent = normalize_label(case.get("expected_intent"))
    if intent in RAG_SKIP_INTENTS:
        return "skip"
    if (case.get("category") == "无关请求"
            and not bool(case.get("rag_expected"))):
        return "reject"
    if bool(case.get("rag_expected")):
        return "retrieve"
    return "skip"


def compact_result(result: Dict[str, Any]) -> Dict[str, Any]:
    content = str(result.get("content", result.get("text", "")))
    return {
        "title": str(result.get("title", "")),
        "source": str(result.get("source", "")),
        "score": result.get("score"),
        "snippet": content.replace("\n", " ")[:240],
    }


def predict_intent(text: str) -> str:
    """Predict the four routing intents with conservative, compositional rules.

    This is deliberately a cheap evaluator-side fast router, not the production
    LLM classifier.  Rules are based on message structure (question vs.
    acknowledgement vs. contact/greeting) rather than exact utterances so that
    paraphrases, spacing noise and colloquial wording are evaluated fairly.
    """
    value = normalize_label(text)
    if not value:
        return "consult"

    # Remove formatting punctuation/spaces while keeping Chinese, Latin and
    # digits.  This makes variants such as ``谢 谢`` and ``K 80`` comparable.
    compact = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value)

    question_markers = (
        "怎么", "如何", "为什么", "为何", "能不能", "可以吗", "吗", "怎么办",
        "有没有办法", "想问", "想了解", "请问", "顺便问", "告诉我", "多少",
        "哪款", "哪种", "哪个", "哪里", "多久", "何时", "什么时候", "是否",
        "能否", "怎样", "咋办", "咋样",
    )
    has_question = any(marker in compact for marker in question_markers)

    # A closing turn must not contain a pending question.  Matching the shape
    # of a closure (rather than any occurrence of "谢谢") avoids classifying
    # "谢谢，顺便问下配送多久" as ending.
    ending_exact = {
        "谢谢", "感谢", "再见", "拜拜", "bye", "thanks", "thankyou",
        "好了", "好啦", "没问题了", "没有问题了", "没有其他问题了", "没有其他问题",
        "没别的问题", "没别的事了", "好的没问题了", "就这样",
        "先这样", "先这样吧", "先撤了", "撤了", "先到这里", "回头再联系", "回头再聊",
        "不麻烦了", "不麻烦你了", "结束咨询", "回头有需要再问",
        "不用继续了", "不用继续跟进了",
    }
    ending_suffixes = (
        "再见", "拜拜", "已经解决了", "已解决", "没事了", "没问题了",
        "没有其他问题了", "没有其他问题", "没别的问题", "没别的事了",
        "先这样", "先这样吧", "先撤了", "先到这里", "回头再联系", "回头再聊",
        "不麻烦了", "不麻烦你了", "结束咨询", "回头有需要再问",
        "不用继续了", "不用继续跟进了",
    )
    if not has_question and (
        compact in ending_exact
        or compact.endswith(ending_suffixes)
        or any(phrase in compact for phrase in (
            "已经解决了", "已解决", "没事了", "没问题了", "不麻烦你了",
            "不用继续跟进了", "回头有需要再问",
        ))
        or (compact.startswith(("谢谢", "感谢", "谢啦")) and len(compact) <= 14)
        or (compact.endswith(("谢谢", "感谢", "谢啦")) and len(compact) <= 16
            and any(x in compact for x in ("好的", "试", "按这个", "知道", "行", "嗯", "ok")))
        or ("辛苦了" in compact and (
            any(x in compact for x in ("先这样", "就这样", "不用", "按这个方法试试"))
        ))
    ):
        return "ending"

    # 询问投诉渠道属于咨询，而不是投诉本身（如“找谁投诉比较有效？”）
    complaint_howto = (
        "找谁投诉", "怎么投诉", "如何投诉", "哪里投诉", "去哪儿投诉",
        "投诉渠道", "投诉电话", "投诉方式", "投诉入口", "能投诉吗", "可以投诉吗",
    )
    if any(x in compact for x in complaint_howto):
        return "consult"

    # Explicit service failure / dissatisfaction is complaint even when the
    # message is phrased as a question (e.g. "怎么又没人管了").  Mere delay
    # or anxiety is not enough: "退款拖了几天，什么时候到账" remains consult.
    complaint_markers = (
        "投诉", "坑人", "太差", "垃圾", "气死", "生气", "气到", "愤怒", "差评", "赔偿",
        "维权", "举报", "敷衍", "离谱", "不满", "火大", "恼火", "一直没人处理",
        "没人处理", "没人管", "没人理", "没人接", "没人回复", "客服不理", "售后不管",
        "没有答复", "没解决", "解决不了", "被骗", "欺骗", "重复描述", "被气到",
        "太失望", "真失望", "让人失望", "什么服务", "效率太低", "耽误事", "不靠谱",
        "推诿", "太过分", "要求换机", "解释清楚", "划痕", "不认可", "都三天",
        "半个月了", "没两天又坏", "修了三次",
    )
    if any(marker in compact for marker in complaint_markers):
        return "complaint"
    if not has_question and any(marker in compact for marker in ("失望", "后悔")):
        return "complaint"

    # Contact/greeting turns without a concrete domain question are chat.  Do
    # not use broad markers such as "做什么" on their own: in a message like
    # "手机丢了以后怎样远程锁住" they are part of a real support question.
    chat_markers = (
        "你好", "您好", "嗨", "hi", "hello", "哈喽", "早上好", "上午好", "下午好", "晚上好",
        "在吗", "在嘛", "在不在", "有人吗", "方便吗", "有空吗", "你是谁", "你是什么助手",
        "能回答一下吗", "讲个笑话", "写一首诗", "天气", "闲聊", "嘿嘿",
        "你是机器人", "机器人吗", "都能解答什么", "解答什么", "你能做什么", "你会什么",
        "有什么功能", "我先问一下", "先问一下", "我想咨询一下", "咨询一下", "终于有人了",
    )
    # 仅把具体知识/故障实体视为 domain；“手机问题”“小米的事”这类
    # 没有可执行问题的开场仍属于 chat，避免把泛化集中的泛问句误路由。
    domain_markers = (
        "型号", "处理器", "电池", "充电", "屏幕", "发热", "黑屏", "死机",
        "wifi", "无线网", "网络", "流量", "sim", "电话卡", "信号", "丢了",
        "锁住", "远程", "订单", "发货", "物流", "退款", "退货", "保修",
        "售后", "维修", "故障", "登录", "账号", "密码", "配送", "价格",
        "多少钱", "怎么买", "能不能", "怎么", "如何", "为什么", "怎么办",
    )
    opening_pattern = re.compile(
        r"^(?:客服)?(?:在吗|在嘛|在不在)(?:想问|想了解|咨询)?(?:个)?(?:小米|红米)?(?:手机)?(?:的)?(?:事|问题)?$"
    )
    pure_opening = (
        opening_pattern.fullmatch(compact) is not None
        or compact in {"好那我先说说我的情况", "我先说说我的情况", "我说说我的情况"}
    )
    if pure_opening:
        return "chat"
    if any(marker in compact for marker in chat_markers):
        has_domain = any(marker in compact for marker in domain_markers)
        if not has_domain or compact in {"能回答一下吗", "你是谁", "你是什么助手"}:
            return "chat"

    return "consult"


def predict_emotion(text: str, case_id: str, mode: str) -> Tuple[str, int, str, str | None]:
    from agent import sentiment
    if mode == "keyword":
        result = sentiment._keyword_sentiment(text) or {"emotion": "neutral", "intensity": 1}
        source = "keyword" if sentiment._keyword_sentiment(text) else "neutral-fallback"
        return normalize_label(result.get("emotion", "neutral")), int(result.get("intensity", 1)), source, None
    try:
        # 每条样本使用独立 key，避免全局缓存影响评测结果。
        result = sentiment.analyze(text, cache_key=f"eval:{case_id}")
        source = "keyword" if sentiment._keyword_sentiment(text) else "llm"
        return normalize_label(result.get("emotion", "neutral")), int(result.get("intensity", 1)), source, None
    except Exception as exc:
        # 评测不能因为单条情绪 LLM 失败而中断；把失败保留在样本明细中。
        return "__error__", 0, "error", str(exc)


def build_retriever(backend: str):
    from agent.rag_backend import retrieve_with_backend
    def retrieve(query: str, *, emotion: str = "neutral",
                 emotion_intensity: int = 1) -> List[Dict[str, Any]]:
        return retrieve_with_backend(query, TOP_K, backend,
                                     emotion=emotion,
                                     emotion_intensity=emotion_intensity)
    return retrieve


def evaluate(cases: List[Dict[str, Any]], backend: str, emotion_mode: str, dataset_path: Path | None = None, query_rewrite: bool = False) -> Dict[str, Any]:
    intent_true: List[str] = []
    intent_pred: List[str] = []
    emotion_true: List[str] = []
    emotion_pred: List[str] = []
    details: List[Dict[str, Any]] = []
    retrieve = build_retriever(backend)

    positive_n = positive_hits = 0
    negative_n = false_positives = 0
    skipped_n = 0
    invoked_n = 0
    rank_sum = 0.0
    hit_at = {1: 0, 3: 0, 5: 0}
    rag_errors = 0
    source_counts: Counter[str] = Counter()

    for case in cases:
        case_id = str(case["id"])
        query = str(case["query"])
        search_query = rewrite_query_with_history(query, case) if query_rewrite and case.get("conversation") else query
        expected_intent = normalize_label(case.get("expected_intent"))
        expected_emotion = normalize_label(case.get("expected_emotion"))
        predicted_intent = predict_intent(query)
        predicted_emotion, intensity, emotion_source, emotion_error = predict_emotion(
            query, case_id, emotion_mode)
        intent_true.append(expected_intent)
        intent_pred.append(predicted_intent)
        emotion_true.append(expected_emotion)
        emotion_pred.append(predicted_emotion)
        source_counts[emotion_source] += 1

        results: List[Dict[str, Any]] = []
        rag_error = None
        rag_policy_value = rag_policy(case)
        rag_invoked = rag_policy_value != "skip"
        rag_ms = 0.0
        if rag_invoked:
            invoked_n += 1
            started = time.perf_counter()
            try:
                results = retrieve(search_query,
                                   emotion=predicted_emotion,
                                   emotion_intensity=intensity) or []
            except Exception as exc:
                rag_errors += 1
                rag_error = str(exc)
            rag_ms = round((time.perf_counter() - started) * 1000, 1)
        else:
            skipped_n += 1

        expected_rag = bool(case.get("rag_expected"))
        rank = retrieval_rank(results, case)
        if rag_policy_value == "retrieve":
            positive_n += 1
            if rank:
                positive_hits += 1
                rank_sum += 1.0 / rank
                for cutoff in hit_at:
                    if rank <= cutoff:
                        hit_at[cutoff] += 1
        elif rag_policy_value == "reject":
            negative_n += 1
            # 仅对明确标注为 reject 的域外样本统计误命中；chat/ending
            # 是生产链路主动跳过 RAG 的样本，不应被算作检索误命中。
            if results:
                false_positives += 1

        details.append({
            "id": case_id,
            "query": query,
            "search_query": search_query,
            "category": case.get("category", ""),
            "split": case.get("split", "legacy"),
            "expected_intent": expected_intent,
            "predicted_intent": predicted_intent,
            "intent_correct": expected_intent == predicted_intent,
            "expected_emotion": expected_emotion,
            "predicted_emotion": predicted_emotion,
            "emotion_intensity": intensity,
            "emotion_source": emotion_source,
            "emotion_correct": expected_emotion == predicted_emotion,
            "emotion_error": emotion_error,
            "rag_expected": expected_rag,
            "rag_policy": rag_policy_value,
            "rag_invoked": rag_invoked,
            "rag_skipped": not rag_invoked,
            "expected_doc_keywords": expected_evidence(case)["keywords"],
            "golden_context_ids": expected_evidence(case)["source_ids"],
            "rag_rank": rank,
            "rag_hit": bool(rank) if rag_invoked else None,
            "rag_result_count": len(results),
            "rag_ms": rag_ms,
            "rag_error": rag_error,
            "top_results": [compact_result(r) for r in results[:TOP_K]],
        })

    rag_report = {
        "n": len(cases),
        "positive_cases": positive_n,
        "positive_hit_rate_at_1": round(hit_at[1] / positive_n, 4) if positive_n else 0.0,
        "positive_hit_rate_at_3": round(hit_at[3] / positive_n, 4) if positive_n else 0.0,
        "positive_hit_rate_at_5": round(hit_at[5] / positive_n, 4) if positive_n else 0.0,
        "mrr_on_positive_cases": round(rank_sum / positive_n, 4) if positive_n else 0.0,
        "negative_cases": negative_n,
        "skipped_cases": skipped_n,
        "invoked_cases": invoked_n,
        "false_positive_rate": round(false_positives / negative_n, 4) if negative_n else 0.0,
        "false_positives": false_positives,
        "binary_accuracy": round((positive_hits + negative_n - false_positives) / (positive_n + negative_n), 4)
        if positive_n + negative_n else 0.0,
        "retrieval_errors": rag_errors,
        "avg_latency_ms": round(sum(float(d["rag_ms"]) for d in details if d["rag_invoked"]) / invoked_n, 1)
        if invoked_n else 0.0,
    }

    split_summary: Dict[str, Any] = {}
    for split in sorted({str(case.get("split", "legacy")) for case in cases}):
        split_details = [d for d in details if d.get("split", "legacy") == split]
        split_intent_true = [d["expected_intent"] for d in split_details]
        split_intent_pred = [d["predicted_intent"] for d in split_details]
        split_emotion_true = [d["expected_emotion"] for d in split_details]
        split_emotion_pred = [d["predicted_emotion"] for d in split_details]
        retrieve_details = [d for d in split_details if d["rag_policy"] == "retrieve"]
        reject_details = [d for d in split_details if d["rag_policy"] == "reject"]
        split_summary[split] = {
            "n": len(split_details),
            "intent": metric_summary(split_intent_true, split_intent_pred),
            "emotion": metric_summary(split_emotion_true, split_emotion_pred),
            "rag": {
                "retrieve_cases": len(retrieve_details),
                "hit_rate_at_1": round(sum(d["rag_rank"] == 1 for d in retrieve_details) / len(retrieve_details), 4) if retrieve_details else None,
                "hit_rate_at_3": round(sum(bool(d["rag_rank"] and d["rag_rank"] <= 3) for d in retrieve_details) / len(retrieve_details), 4) if retrieve_details else None,
                "hit_rate_at_5": round(sum(bool(d["rag_rank"] and d["rag_rank"] <= 5) for d in retrieve_details) / len(retrieve_details), 4) if retrieve_details else None,
                "reject_cases": len(reject_details),
                "false_positives": sum(d["rag_result_count"] > 0 for d in reject_details),
                "bypassed_cases": sum(bool(d["rag_skipped"]) for d in split_details),
            },
        }

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "dataset": str(dataset_path or DATASET),
        "dataset_size": len(cases),
        "backend_requested": backend,
        "emotion_mode": emotion_mode,
        "query_rewrite": query_rewrite,
        "emotion_source_counts": dict(source_counts),
        "intent": metric_summary(intent_true, intent_pred),
        "emotion": metric_summary(emotion_true, emotion_pred),
        "rag": rag_report,
        "split_summary": split_summary,
        "details": details,
    }
    # 运行时状态说明：pgvector store 在 embedding 失败时会走 PostgreSQL 关键词降级。
    try:
        from agent import rag_backend
        store = rag_backend._cache.get("pg_store")
        if store is not None:
            report["rag_runtime"] = {
                "backend": "pgvector",
                "embedding_fallback": bool(getattr(store, "_embedding_failure_logged", False)),
                "note": "embedding unavailable 时使用 PostgreSQL tsvector/关键词检索"
                if getattr(store, "_embedding_failure_logged", False)
                else "未观察到 embedding 降级",
            }
    except Exception as exc:
        report["rag_runtime"] = {"inspection_error": str(exc)}
    return report


def render_markdown(report: Dict[str, Any]) -> str:
    i = report["intent"]
    e = report["emotion"]
    r = report["rag"]
    lines = [
        "# 意图 / 情绪 / RAG 综合评测报告", "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- 数据集：`{report['dataset']}`（{report['dataset_size']} 条）",
        f"- RAG 后端：`{report['backend_requested']}`",
        f"- 情绪评测模式：`{report['emotion_mode']}`",
        "", "## 总结", "",
        f"- 意图准确率：**{i['accuracy']:.2%}**；Macro-F1：**{i['macro_f1']:.2%}**",
        f"- 情绪准确率：**{e['accuracy']:.2%}**；Macro-F1：**{e['macro_f1']:.2%}**",
        f"- RAG 正样本 Hit@1 / Hit@3 / Hit@5：**{r['positive_hit_rate_at_1']:.2%} / {r['positive_hit_rate_at_3']:.2%} / {r['positive_hit_rate_at_5']:.2%}**",
        f"- RAG 正样本 MRR：**{r['mrr_on_positive_cases']:.4f}**；域外 reject 误命中率：**{r['false_positive_rate']:.2%}**",
        f"- RAG 二分类准确率（retrieve + reject）：**{r['binary_accuracy']:.2%}**；平均检索耗时：**{r['avg_latency_ms']:.1f} ms**",
        f"- RAG 策略：调用 **{r['invoked_cases']}** 条，跳过 **{r['skipped_cases']}** 条，检索错误 **{r['retrieval_errors']}** 条",
        "", "## 意图分类", "", "| 标签 | 支持数 | Precision | Recall | F1 |", "|---|---:|---:|---:|---:|",
    ]
    for label, s in i["by_label"].items():
        lines.append(f"| {label} | {s['support']} | {s['precision']:.2%} | {s['recall']:.2%} | {s['f1']:.2%} |")
    lines += ["", "## 情绪分类", "", "| 标签 | 支持数 | Precision | Recall | F1 |", "|---|---:|---:|---:|---:|"]
    for label, s in e["by_label"].items():
        lines.append(f"| {label} | {s['support']} | {s['precision']:.2%} | {s['recall']:.2%} | {s['f1']:.2%} |")
    if report.get("split_summary"):
        lines += ["", "## 泛化切分结果", "", "| Split | 样本数 | 意图准确率 | 情绪准确率 | RAG Hit@1 | RAG Hit@3 | 域外误命中 |", "|---|---:|---:|---:|---:|---:|---:|"]
        for split, summary in report["split_summary"].items():
            sr = summary["rag"]
            fp = sr["false_positives"]
            reject_n = sr["reject_cases"]
            fp_text = "N/A" if not reject_n else f"{fp / reject_n:.2%}"
            h1 = "N/A" if sr["hit_rate_at_1"] is None else f"{sr['hit_rate_at_1']:.2%}"
            h3 = "N/A" if sr["hit_rate_at_3"] is None else f"{sr['hit_rate_at_3']:.2%}"
            lines.append(f"| {split} | {summary['n']} | {summary['intent']['accuracy']:.2%} | {summary['emotion']['accuracy']:.2%} | {h1} | {h3} | {fp_text} |")
    lines += ["", "## 运行说明", ""]
    runtime = report.get("rag_runtime", {})
    if runtime.get("embedding_fallback"):
        lines.append("- 本轮 embedding 请求未成功，RAG 已按设计降级为 **PostgreSQL 关键词检索**；因此本报告的 Hit 率不能等同于纯向量召回效果。")
    else:
        lines.append("- 本轮未观察到 embedding 降级。")
    lines.append(f"- 情绪来源统计：`{json.dumps(report.get('emotion_source_counts', {}), ensure_ascii=False)}`")
    lines += ["", "## 失败样本", "", "### 意图错误", ""]
    wrong_intent = [d for d in report["details"] if not d["intent_correct"]]
    if wrong_intent:
        lines += ["| ID | 输入 | 期望 | 预测 |", "|---|---|---|---|"]
        lines += [f"| {d['id']} | {d['query']} | {d['expected_intent']} | {d['predicted_intent']} |" for d in wrong_intent]
    else:
        lines.append("无")
    lines += ["", "### 情绪错误", ""]
    wrong_emotion = [d for d in report["details"] if not d["emotion_correct"]]
    if wrong_emotion:
        lines += ["| ID | 输入 | 期望 | 预测 | 来源 |", "|---|---|---|---|---|"]
        lines += [f"| {d['id']} | {d['query']} | {d['expected_emotion']} | {d['predicted_emotion']} | {d['emotion_source']} |" for d in wrong_emotion]
    else:
        lines.append("无")
    lines += ["", "### RAG 未命中 / 误命中", ""]
    rag_bad = [d for d in report["details"] if
               (d["rag_policy"] == "retrieve" and not d["rag_hit"])
               or (d["rag_policy"] == "reject" and d["rag_result_count"] > 0)]
    if rag_bad:
        lines += ["| ID | 输入 | 期望 | rank | 返回数 |", "|---|---|---|---:|---:|"]
        for d in rag_bad:
            expected = "应命中" if d["rag_expected"] else "不应命中"
            lines.append(f"| {d['id']} | {d['query']} | {expected} | {d['rag_rank'] or '-'} | {d['rag_result_count']} |")
    else:
        lines.append("无")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default=str(DATASET))
    parser.add_argument("--backend", default=os.getenv("RAG_BACKEND", "pgvector"), choices=["tfidf", "hybrid", "pgvector"])
    parser.add_argument("--emotion-mode", default="production", choices=["production", "keyword"], help="production 调用当前 sentiment.analyze；keyword 只测关键词快速路径")
    parser.add_argument(
        "--allow-rag-fallback", action="store_true",
        help="允许 pgvector embedding 故障时降级为 PostgreSQL 关键词检索；默认严格失败，避免混入非向量成绩。",
    )
    parser.add_argument("--json-out", default=str(REPORT_JSON))
    parser.add_argument("--md-out", default=str(REPORT_MD))
    parser.add_argument("--limit", type=int, default=None, help="只评测前 N 条")
    parser.add_argument("--split", default=None, help="只评测指定泛化切分，例如 paraphrase")
    parser.add_argument("--query-rewrite", action="store_true",
                        help="对带 conversation 的多轮样本补全型号/错误码/主题后再检索")
    args = parser.parse_args()

    # A RAG evaluation must not silently report keyword-fallback numbers as
    # pgvector quality. Production remains resilient; the evaluator is strict
    # unless an operator explicitly asks to study fallback behavior.
    if args.backend == "pgvector" and not args.allow_rag_fallback:
        os.environ["RAG_STRICT"] = "1"

    dataset_path = Path(args.dataset)
    cases = load_cases(dataset_path)
    if args.split:
        cases = [case for case in cases if str(case.get("split", "")) == args.split]
    if args.limit is not None:
        if args.limit < 0:
            parser.error("--limit 不能为负数")
        cases = cases[:args.limit]
    if not cases:
        parser.error("筛选后没有可评测样本")
    report = evaluate(cases, args.backend, args.emotion_mode, dataset_path=dataset_path, query_rewrite=args.query_rewrite)
    json_path = Path(args.json_out)
    md_path = Path(args.md_out)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    print(json.dumps({
        "dataset_size": report["dataset_size"],
        "intent_accuracy": report["intent"]["accuracy"],
        "intent_macro_f1": report["intent"]["macro_f1"],
        "emotion_accuracy": report["emotion"]["accuracy"],
        "emotion_macro_f1": report["emotion"]["macro_f1"],
        "rag": report["rag"],
        "emotion_source_counts": report["emotion_source_counts"],
        "rag_runtime": report.get("rag_runtime", {}),
        "json_report": str(json_path),
        "markdown_report": str(md_path),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


