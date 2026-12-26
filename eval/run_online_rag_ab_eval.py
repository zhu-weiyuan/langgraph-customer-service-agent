#!/usr/bin/env python3
"""
在线全链路 A/B 测试：基础 RAG vs 意图/情绪增强 RAG

双轨指标：
1. 检索层（离线可复现）：hit@k、MRR、recall、域外拒答、路由准确率
2. 生成层（LLM Judge）：Faithfulness、Answer Relevancy、Citation Accuracy

用法：
  python -m eval.run_online_rag_ab_eval \
    --dataset eval/golden_set_generalization_v2.jsonl \
    --output eval/reports/ab_online_llm_judge_full.json \
    --top-k 5
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from agent.tokenizer import contains_tokens, tokenize_for_metrics

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass


@dataclass(frozen=True)
class JudgeResult:
    faithfulness: int
    answer_relevancy: int
    citation_accuracy: int
    reasoning: str


# ── LLM Judge Prompt ──────────────────────────────────────────────────
JUDGE_SYSTEM_PROMPT = """你是严格的 RAG 答案质量评估专家。请对照「用户问题」「检索上下文」「模型答案」三要素，从三个维度打分（1-5 分，5 最高）：

1. Faithfulness（生成忠实度）：答案的所有实质性声明是否都能在上下文中找到直接支撑？无中生有、过度推断、与上下文矛盾 → 扣分。
2. Answer Relevancy（回答相关性）：答案是否直接、完整地回应了用户的核心问题？跑题、答非所问、关键信息缺失 → 扣分。
3. Citation Accuracy（引用准确性）：答案中若显式/隐式引用了上下文片段，引用位置是否确实支撑了该结论？引用错误、悬空引用、引用与结论不符 → 扣分。

输出格式（严格 JSON，不加额外文本）：
{
  "faithfulness": 1-5,
  "answer_relevancy": 1-5,
  "citation_accuracy": 1-5,
  "reasoning": "简要理由，≤200字"
}"""


# ── 离线检索指标工具（复用原版逻辑）────────────────────────────────
_STOP_TOKENS = frozenset({
    "的", "了", "吗", "呢", "啊", "呀", "我", "你", "他", "她", "它", "们", "是", "在", "和",
    "与", "或", "也", "都", "有", "没", "不", "很", "太", "请", "问", "下", "一下", "这个", "那个",
    "怎么", "怎样", "如何", "什么", "可以", "能", "吧", "想", "要", "给", "帮", "个",
})

def _normalize_label(value: Any) -> str:
    return str(value or "").strip().casefold()

def _tokenize(value: Any) -> list[str]:
    """兼容旧调用方的评测分词入口。"""
    return [token for token in tokenize_for_metrics(value) if token not in _STOP_TOKENS]

def _slug(value: str) -> str:
    return Path(str(value or "")).stem.casefold().strip()

def _hit_blob(hit: Mapping[str, Any]) -> str:
    return " ".join(str(hit.get(key) or "") for key in ("source", "source_id", "id", "title"))

def _expected_source_ids(case: Mapping[str, Any]) -> set[str]:
    # ``expected_sources`` is the explicit retrieval gold label.  Fall back to
    # the legacy context fields for older datasets that do not define it.
    values = (case.get("expected_sources") or case.get("golden_context_ids")
              or case.get("golden_context") or [])
    if isinstance(values, str):
        values = [values]
    return {_slug(str(value)) for value in values if str(value).strip()}

def _retrieval_rank(case: Mapping[str, Any], hits: Iterable[Mapping[str, Any]]) -> int:
    expected = _expected_source_ids(case)
    expected_keywords = [_normalize_label(v) for v in case.get("expected_doc_keywords") or []]
    for rank, hit in enumerate(hits, start=1):
        source_blob = _slug(_hit_blob(hit))
        content_blob = _normalize_label(" ".join(str(hit.get(key) or "") for key in ("title", "content", "text")))
        if expected and any(source == source_blob or source in source_blob for source in expected):
            return rank
        if expected_keywords and any(kw and contains_tokens(kw, content_blob) for kw in expected_keywords):
            return rank
    return 0

def _expected_policy(case: Mapping[str, Any]) -> str:
    explicit = _normalize_label(case.get("rag_policy"))
    if explicit in {"retrieve", "skip", "reject"}:
        return explicit
    if bool(case.get("should_refuse")):
        return "reject"
    if bool(case.get("rag_expected")):
        return "retrieve"
    return "skip"

def _expects_refusal(case: Mapping[str, Any]) -> bool:
    return bool(case.get("should_refuse")) or _expected_policy(case) == "reject"


def _load_cases(path: Path) -> list[dict[str, Any]]:
    cases = []
    for i, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        case = json.loads(line)
        case.setdefault("id", f"line-{i}")
        cases.append(case)
    return cases


def _call_retriever(retriever: Callable, query: str, top_k: int, emotion: str, intensity: int) -> list[dict]:
    try:
        params = inspect.signature(retriever).parameters
        if "emotion" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return list(retriever(query, top_k, emotion=emotion, emotion_intensity=intensity))
    except Exception:
        pass
    return list(retriever(query, top_k))


def _format_context(hits: list[dict]) -> str:
    if not hits:
        return "（没有可用知识库证据）"
    lines = []
    for i, hit in enumerate(hits, 1):
        source = hit.get("source") or hit.get("source_id") or hit.get("title") or "unknown"
        content = str(hit.get("content") or hit.get("text") or "").strip()
        lines.append(f"[{i}] {source}: {content[:1200]}")
    return "\n\n".join(lines)


def _build_generation_messages(query: str, context: str, route: str,
                               history: list[dict] | None = None) -> list[dict]:
    if route == "reject":
        safety = "如果问题超出小米/Redmi 手机客服范围，请明确说明不能据此回答。"
    elif route == "skip":
        safety = "这是非知识问答的简短对话，简洁回应即可，不要虚构产品或政策。"
    else:
        safety = "不要编造资料中没有的事实；证据不足时明确说明。"
    messages = [{"role": "system", "content": f"你是小米/Redmi 手机客服。{safety}"}]
    if history:
        messages.append({"role": "system", "content": "此前对话：\n" + "\n".join(
            f"{m.get('role')}: {m.get('content')}" for m in history[-6:]
            if isinstance(m, dict)
        )})
    messages.append({"role": "user", "content": f"用户问题：{query}\n\n检索证据：\n{context}"})
    return messages


def _build_judge_messages(query: str, context: str, answer: str,
                           history: list[dict] | None = None) -> list[dict]:
    history_text = ""
    if history:
        history_text = "\n\n此前对话：\n" + "\n".join(
            f"{m.get('role')}: {m.get('content')}" for m in history[-6:]
            if isinstance(m, dict)
        )
    return [
        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": f"用户问题：\n{query}{history_text}\n\n检索上下文：\n{context}\n\n模型答案：\n{answer}"},
    ]


def _get_llm_client():
    """评测专用：直连本地模型，不走 Gateway，无配额限制"""
    from agent.llm_client import LLMClient
    # 直连本地 llamacpp 服务，不走 llm_gateway，无 token 预算限制
    return LLMClient(
        base_url="http://127.0.0.1:8080/v1",
        api_key="sk-local",
        model=os.getenv("LLM_MODEL", "mimo-v2.5"),
        use_gateway=False,  # 关键：不走 gateway
        timeout=60.0,
    )


def _get_judge_client(model: str | None = None):
    """评测专用 Judge Client：直连本地模型，不走 Gateway"""
    from agent.llm_client import LLMClient
    if model:
        os.environ["LLM_MODEL"] = model
    return LLMClient(
        base_url="http://127.0.0.1:8080/v1",
        api_key="sk-local",
        model=os.getenv("LLM_MODEL", "mimo-v2.5"),
        use_gateway=False,  # 关键：不走 gateway
        timeout=60.0,
    )


def _call_llm_chat(client, messages: list[dict], temperature: float = 0.0, max_tokens: int = 800, timeout: float = 30.0) -> str:
    original_timeout = client.timeout
    client.timeout = timeout
    try:
        return client.chat(messages, temperature=temperature, max_tokens=max_tokens)
    finally:
        client.timeout = original_timeout


def _parse_judge_response(text: str) -> JudgeResult:
    text = text.strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        text = match.group(0)
    data = json.loads(text)
    return JudgeResult(
        faithfulness=int(data.get("faithfulness", 1)),
        answer_relevancy=int(data.get("answer_relevancy", 1)),
        citation_accuracy=int(data.get("citation_accuracy", 1)),
        reasoning=str(data.get("reasoning", ""))[:300],
    )


# ── 主评测流程 ──────────────────────────────────────────────────────
def run_online_ab(
    cases: list[dict],
    *,
    retriever: Callable,
    top_k: int = 5,
    judge_model: str | None = None,
) -> dict[str, Any]:
    llm_client = _get_llm_client()
    judge_client = _get_judge_client(judge_model)

    from agent.domain.intent_parser import parse_intent
    from agent.query_rewrite import rewrite_query_with_history
    from agent.rag_backend import is_out_of_domain_query, should_skip_retrieval
    from agent.sentiment import _keyword_sentiment

    def baseline_route(query: str) -> dict:
        return {"retrieval_query": query, "route": "retrieve",
                "intent": "not_used", "emotion": "not_used", "intensity": 0}

    def enhanced_route(query: str, case: dict) -> dict:
        parsed = parse_intent(query)
        sentiment = _keyword_sentiment(query) or {"emotion": "neutral", "intensity": 1}
        emotion = str(sentiment.get("emotion", "neutral")).lower()
        intensity = int(sentiment.get("intensity", 1))
        rewritten = rewrite_query_with_history(query, case)

        if is_out_of_domain_query(rewritten):
            route = "reject"
        elif parsed.intent in {"chat", "ending"} or should_skip_retrieval(rewritten):
            route = "skip"
        else:
            route = "retrieve"

        return {
            "retrieval_query": rewritten,
            "route": route,
            "intent": parsed.intent,
            "emotion": emotion,
            "intensity": intensity,
        }

    # 收集指标
    base_retrieval_rows = []
    enh_retrieval_rows = []
    base_judge_rows = []
    enh_judge_rows = []
    judge_details = []

    for case in cases:
        query = case["query"]
        case_id = case.get("id", "unknown")
        safe_q = query[:50].encode('ascii', 'replace').decode('ascii')
        print(f"  Processing {case_id}: {safe_q}...")

        decisions = {
            "baseline": baseline_route(query),
            "enhanced": enhanced_route(query, case),
        }

        per_case = {}

        for arm, decision in decisions.items():
            # ---- Retrieval ----
            rag_start = time.perf_counter()
            hits = []
            rag_error = None
            if decision["route"] == "retrieve":
                try:
                    hits = _call_retriever(
                        retriever, decision["retrieval_query"], top_k,
                        decision["emotion"], decision["intensity"]
                    )[:top_k]
                except Exception as e:
                    rag_error = f"{type(e).__name__}: {e}"
            rag_latency = (time.perf_counter() - rag_start) * 1000

            # ---- 检索指标 ----
            rank = _retrieval_rank(case, hits) if hits else 0
            expected_policy = _expected_policy(case)
            expected_refusal = _expects_refusal(case)
            route = decision["route"]
            refused = (route != "retrieve")

            retrieval_row = {
                "case_id": case_id,
                "query": query,
                "arm": arm,
                "decision": decision,
                "hits": len(hits),
                "rank": rank,
                "expected_policy": expected_policy,
                "expected_refusal": expected_refusal,
                "route": route,
                "refused": refused,
                "correct_route": (route == expected_policy) or (expected_refusal and refused),
                "rag_latency_ms": round(rag_latency, 1),
                "rag_error": rag_error,
            }
            (base_retrieval_rows if arm == "baseline" else enh_retrieval_rows).append(retrieval_row)

            # ---- Generation ----
            context = _format_context(hits)
            history = case.get("conversation") or []
            gen_messages = _build_generation_messages(
                decision["retrieval_query"], context, route, history=history
            )
            try:
                answer = _call_llm_chat(llm_client, gen_messages, temperature=0.0, max_tokens=400, timeout=30.0)
                gen_error = None
            except Exception as e:
                answer = f"[生成失败: {type(e).__name__}: {e}]"
                gen_error = str(e)

            # ---- LLM Judge ----
            judge_messages = _build_judge_messages(
                query, context, answer, history=history
            )
            try:
                judge_raw = _call_llm_chat(judge_client, judge_messages, temperature=0.0, max_tokens=200, timeout=20.0)
                judge = _parse_judge_response(judge_raw)
                judge_error = None
            except Exception as e:
                judge = JudgeResult(1, 1, 1, f"Judge 失败: {type(e).__name__}: {e}")
                judge_error = str(e)

            judge_row = {
                "case_id": case_id,
                "query": query,
                "arm": arm,
                "decision": decision,
                "hits": len(hits),
                "answer": answer,
                "judge": asdict(judge),
                "judge_error": judge_error,
                "gen_error": gen_error,
            }
            (base_judge_rows if arm == "baseline" else enh_judge_rows).append(judge_row)

            per_case[arm] = {"retrieval": retrieval_row, "judge": judge_row}

        judge_details.append({
            "case_id": case_id,
            "query": query,
            "baseline": per_case["baseline"],
            "enhanced": per_case["enhanced"],
        })

    # 汇总：检索指标
    def _summarize_retrieval(rows: list[dict]) -> dict[str, Any]:
        if not rows:
            return {"samples": 0}
        retrieve_rows = [r for r in rows if r["expected_policy"] == "retrieve"]
        ood_rows = [r for r in rows if r["expected_refusal"]]
        in_domain = [r for r in rows if not r["expected_refusal"]]
        route_counts = Counter(r["route"] for r in rows)
        return {
            "samples": len(rows),
            "hit_at_1": round(sum(1 for r in retrieve_rows if r["rank"] == 1) / len(retrieve_rows), 4) if retrieve_rows else None,
            "hit_at_3": round(sum(1 for r in retrieve_rows if 1 <= r["rank"] <= 3) / len(retrieve_rows), 4) if retrieve_rows else None,
            "hit_at_5": round(sum(1 for r in retrieve_rows if 1 <= r["rank"] <= 5) / len(retrieve_rows), 4) if retrieve_rows else None,
            "mrr": round(sum(1 / r["rank"] for r in retrieve_rows if r["rank"]) / len(retrieve_rows), 4) if retrieve_rows else None,
            "refusal_accuracy": round(sum(1 for r in ood_rows if r["refused"]) / len(ood_rows), 4) if ood_rows else None,
            "unsafe_non_refusal": sum(1 for r in ood_rows if not r["refused"]),
            "in_domain_false_refusal": sum(1 for r in in_domain if r["refused"]),
            "route_accuracy": round(sum(1 for r in rows if r["correct_route"]) / len(rows), 4),
            "route_counts": dict(sorted(route_counts.items())),
            "avg_rag_latency_ms": round(sum(r["rag_latency_ms"] for r in rows) / len(rows), 1),
        }

    # 汇总：Judge 指标
    def _summarize_judge(rows: list[dict]) -> dict[str, Any]:
        valid = [r for r in rows if not r.get("gen_error") and not r.get("judge_error")]
        if not valid:
            return {"samples": len(rows), "valid_samples": 0}
        return {
            "samples": len(rows),
            "valid_samples": len(valid),
            "faithfulness": {
                "mean": round(sum(r["judge"]["faithfulness"] for r in valid) / len(valid), 3),
                "dist": dict(Counter(r["judge"]["faithfulness"] for r in valid)),
            },
            "answer_relevancy": {
                "mean": round(sum(r["judge"]["answer_relevancy"] for r in valid) / len(valid), 3),
                "dist": dict(Counter(r["judge"]["answer_relevancy"] for r in valid)),
            },
            "citation_accuracy": {
                "mean": round(sum(r["judge"]["citation_accuracy"] for r in valid) / len(valid), 3),
                "dist": dict(Counter(r["judge"]["citation_accuracy"] for r in valid)),
            },
        }

    return {
        "mode": "online_llm_judge_plus_retrieval",
        "top_k": top_k,
        "judge_model": judge_model or os.getenv("LLM_MODEL", "unknown"),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "baseline": {
            "retrieval": _summarize_retrieval(base_retrieval_rows),
            "generation_judge": _summarize_judge(base_judge_rows),
        },
        "enhanced": {
            "retrieval": _summarize_retrieval(enh_retrieval_rows),
            "generation_judge": _summarize_judge(enh_judge_rows),
        },
        "details": judge_details,
    }


def main():
    parser = argparse.ArgumentParser(description="在线 RAG A/B 测试 + 检索指标 + LLM Judge")
    parser.add_argument("--dataset", required=True, help="评测数据集 JSONL 路径")
    parser.add_argument("--output", required=True, help="输出报告 JSON 路径")
    parser.add_argument("--top-k", type=int, default=5, help="检索 top_k")
    parser.add_argument("--judge-model", help="Judge 专用模型")
    parser.add_argument("--limit", type=int, help="限制评测样本数")
    args = parser.parse_args()

    cases = _load_cases(Path(args.dataset))
    if args.limit:
        cases = cases[:args.limit]
    print(f"Loaded {len(cases)} cases from {args.dataset}")

    from agent.rag_backend import retrieve
    print("Using pgvector retriever with embedding + reranker")

    result = run_online_ab(
        cases,
        retriever=retrieve,
        top_k=args.top_k,
        judge_model=args.judge_model,
    )

    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nReport saved to {args.output}")

    # 打印关键指标
    for arm_name in ("baseline", "enhanced"):
        arm = result[arm_name]
        r = arm["retrieval"]
        g = arm["generation_judge"]
        print(f"\n=== {arm_name.upper()} ===")
        print(f"  Hit@1: {r.get('hit_at_1')}")
        print(f"  Hit@3: {r.get('hit_at_3')}")
        print(f"  Hit@5: {r.get('hit_at_5')}")
        print(f"  MRR:   {r.get('mrr')}")
        print(f"  Route Acc: {r.get('route_accuracy')}")
        print(f"  Refusal Acc: {r.get('refusal_accuracy')}")
        print(f"  RAG Latency: {r.get('avg_rag_latency_ms')} ms")
        print(f"  Faithfulness: {g.get('faithfulness', {}).get('mean')}")
        print(f"  Answer Relevancy: {g.get('answer_relevancy', {}).get('mean')}")
        print(f"  Citation Accuracy: {g.get('citation_accuracy', {}).get('mean')}")


if __name__ == "__main__":
    main()
