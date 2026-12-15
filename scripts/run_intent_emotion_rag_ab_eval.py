#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行“原始 Query RAG”与“意图+情绪增强 RAG”的公平 A/B 评测。

默认是离线词法 mock：只读 ``knowledge/``，不会调用 PostgreSQL、embedding、
reranker 或 LLM。加 ``--with-llm`` 才会使用当前配置的真实 LLM 生成回答。

示例：
    python scripts/run_intent_emotion_rag_ab_eval.py
    python scripts/run_intent_emotion_rag_ab_eval.py --dataset eval/golden_set_generalization_balanced_v1.jsonl
    python scripts/run_intent_emotion_rag_ab_eval.py --with-llm --limit 10
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.intent_emotion_rag_ab import (
    OfflineKnowledgeRetriever,
    dataset_purpose,
    default_llm_generator,
    load_cases,
    report_fingerprint,
    run_ab,
)

DEFAULT_DATASET = ROOT / "eval" / "golden_set_generalization_v2.jsonl"
DEFAULT_JSON = ROOT / "eval" / "reports" / "intent_emotion_rag_ab_latest.json"
DEFAULT_MD = ROOT / "eval" / "reports" / "intent_emotion_rag_ab_latest.md"


def render_markdown(report: dict[str, Any]) -> str:
    baseline = report["baseline"]
    enhanced = report["enhanced"]
    intent = report["intent"]
    emotion = report["emotion"]
    lines = [
        "# 意图/情绪增强 RAG A/B 评测报告", "",
        f"- 生成时间：`{report['generated_at']}`",
        f"- 数据集：`{report['dataset']}`",
        f"- 数据集指纹：`{report['dataset_fingerprint']}`",
        f"- 样本数：`{report['samples']}`",
        f"- 模式：`{report['mode']}`",
        f"- 数据集用途：{report['dataset_purpose']}", "",
        "## 公平性与边界", "",
        f"- {report['methodology']['fairness']}",
        f"- {report['methodology']['offline_limit']}", "",
        "## 链路对比", "",
        "| 指标 | 基础：原 query → RAG → LLM | 增强：意图/情绪 → rewrite/RAG → LLM |", "|---|---:|---:|",
        f"| RAG Hit@K | {baseline['retrieval_hit_rate_at_k'] if baseline['retrieval_hit_rate_at_k'] is not None else 'N/A'} | {enhanced['retrieval_hit_rate_at_k'] if enhanced['retrieval_hit_rate_at_k'] is not None else 'N/A'} |",
        f"| RAG MRR | {baseline['retrieval_mrr'] if baseline['retrieval_mrr'] is not None else 'N/A'} | {enhanced['retrieval_mrr'] if enhanced['retrieval_mrr'] is not None else 'N/A'} |",
        f"| 域外拒答正确率 | {baseline['refusal_accuracy'] if baseline['refusal_accuracy'] is not None else 'N/A'} | {enhanced['refusal_accuracy'] if enhanced['refusal_accuracy'] is not None else 'N/A'} |",
        f"| 域外未拒答数 | {baseline['unsafe_non_refusal_count']} | {enhanced['unsafe_non_refusal_count']} |",
        f"| 域内误拒答数 | {baseline['in_domain_false_refusal_count']} | {enhanced['in_domain_false_refusal_count']} |",
        f"| 平均总延迟（ms） | {baseline['average_latency_ms']} | {enhanced['average_latency_ms']} |",
        f"| 实际 LLM 调用数 | {baseline['llm_calls']} | {enhanced['llm_calls']} |",
        f"| 生成调用次数 | {baseline['generation_invocations']} | {enhanced['generation_invocations']} |", "",
        "## 意图与情绪（增强链路）", "",
        f"- 意图 Accuracy：`{intent['accuracy']:.2%}`；Macro-F1：`{intent['macro_f1']:.4f}`",
        f"- 情绪 Accuracy：`{emotion['accuracy']:.2%}`；Macro-F1：`{emotion['macro_f1']:.4f}`", "",
        "## 逐题记录", "",
        "JSON 明细中保存每条样本的原 query、增强检索 query、路由、命中、拒答、延迟、"
        "意图/情绪预测、检索返回摘要、生成错误和实际 LLM 调用次数，便于定位差异。",
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线优先的意图/情绪增强 RAG A/B 评测")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--knowledge-dir", type=Path, default=ROOT / "knowledge")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--with-llm", action="store_true", help="显式允许调用真实 LLM；默认完全离线")
    parser.add_argument(
        "--retriever", choices=("offline", "pgvector"), default="offline",
        help="检索后端：offline 为确定性词法 mock；pgvector 为真实 PostgreSQL+embedding+reranker 链路"
    )
    parser.add_argument("--json-out", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--md-out", type=Path, default=DEFAULT_MD)
    args = parser.parse_args(argv)
    if args.top_k < 1:
        parser.error("--top-k 必须 >= 1")
    cases = load_cases(args.dataset)
    if args.limit is not None:
        if args.limit < 1:
            parser.error("--limit 必须 >= 1")
        cases = cases[:args.limit]
    if not cases:
        parser.error("筛选后没有样本")
    if not args.knowledge_dir.is_dir():
        parser.error(f"知识库目录不存在：{args.knowledge_dir}")
    if args.retriever == "pgvector":
        if not args.with_llm:
            # 允许先做真实检索 smoke，但完整 A/B 生成评测必须显式开启 LLM。
            pass
        os.environ["RAG_BACKEND"] = "pgvector"
        os.environ["RAG_STRICT"] = "1"
        os.environ["RAG_SEARCH_CACHE_TTL"] = "0"
        from agent.rag_backend import reset_cache, retrieve as pgvector_retrieve
        reset_cache()

        def retriever(query: str, top_k: int, *, emotion: str = "neutral",
                      emotion_intensity: int = 1) -> list[dict[str, Any]]:
            return pgvector_retrieve(
                query, top_k=top_k, emotion=emotion,
                emotion_intensity=emotion_intensity
            )
    else:
        retriever = OfflineKnowledgeRetriever.from_knowledge_dir(args.knowledge_dir)

    report = run_ab(
        cases, retriever=retriever, top_k=args.top_k, with_llm=args.with_llm,
        llm_generator=default_llm_generator if args.with_llm else None,
    )
    report.update({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset": str(args.dataset),
        "dataset_purpose": dataset_purpose(args.dataset),
        "dataset_fingerprint": report_fingerprint(cases),
        "knowledge_dir": str(args.knowledge_dir),
        "retriever_backend": args.retriever,
        "rag_strict": os.environ.get("RAG_STRICT", "0"),
        "rag_search_cache_ttl": os.environ.get("RAG_SEARCH_CACHE_TTL", ""),
        "llm_enabled": bool(args.with_llm),
    })
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.md_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.md_out.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "mode": report["mode"], "retriever_backend": report["retriever_backend"],
        "samples": report["samples"],
        "baseline": report["baseline"], "enhanced": report["enhanced"],
        "intent": report["intent"], "emotion": report["emotion"],
        "json_report": str(args.json_out), "markdown_report": str(args.md_out),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
