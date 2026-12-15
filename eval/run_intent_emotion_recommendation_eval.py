"""Offline joint evaluator for intent, emotion, and curated recommendations.

The default mode deliberately avoids the LLM: it evaluates the deterministic
business/domain intent parser, keyword/heuristic sentiment path, and the
curated recommendation ranker.  ``--with-llm`` is reserved for a future live
legacy-intent run and is not enabled implicitly by CI.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.domain.intent_parser import parse_intent
from agent.recommendations import recommended_questions
from agent.sentiment import analyze, clear_cache

DATASET = Path(__file__).with_name("intent_emotion_recommendation_set.jsonl")
REPORT_DIR = Path(__file__).with_name("reports")


def _macro_f1(expected: list[str], actual: list[str]) -> float:
    labels = sorted(set(expected) | set(actual))
    if not labels:
        return 0.0
    scores = []
    for label in labels:
        tp = sum(e == label and a == label for e, a in zip(expected, actual))
        fp = sum(e != label and a == label for e, a in zip(expected, actual))
        fn = sum(e == label and a != label for e, a in zip(expected, actual))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        scores.append(2 * precision * recall / (precision + recall) if precision + recall else 0.0)
    return sum(scores) / len(scores)


def _mrr(expected: list[str], ranked: list[list[str]]) -> float:
    reciprocal = []
    for wanted, candidates in zip(expected, ranked):
        try:
            reciprocal.append(1.0 / (candidates.index(wanted) + 1))
        except ValueError:
            reciprocal.append(0.0)
    return sum(reciprocal) / len(reciprocal) if reciprocal else 0.0


def evaluate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    clear_cache()
    domain_expected: list[str] = []
    domain_actual: list[str] = []
    emotion_expected: list[str] = []
    emotion_actual: list[str] = []
    recommendation_expected: list[str] = []
    recommendation_ranked: list[list[str]] = []
    failures: list[dict[str, Any]] = []

    for row in rows:
        query = str(row.get("query", ""))
        parsed = parse_intent(query)
        # Offline baselines must never unexpectedly call a configured model.
        # Only ambiguous sentiment falls back to this neutral stub; explicit
        # keyword classifications still exercise the real deterministic path.
        with patch("agent.sentiment._call_llm_json", return_value={"emotion": "neutral", "intensity": 1}):
            sentiment = analyze(query, cache_key=f"eval:{row.get('id', '')}")
        # 与线上 generate_suggestions 一致：传 intent_detail + emotion
        actual_recommendations = recommended_questions(
            intent="consult",
            last_intent="consult",
            intent_detail=parsed.intent,
            emotion=str(sentiment.get("emotion", "neutral")),
            emotion_intensity=int(sentiment.get("intensity", 1)),
            limit=5,
        )
        ranked_ids = [item["id"] for item in actual_recommendations]
        expected_domain = row.get("expected_domain_intent", "consult")
        expected_emotion = row.get("expected_emotion", "neutral")
        expected_recommendation = (row.get("expected_recommendation_ids") or [""])[0]
        domain_expected.append(expected_domain)
        domain_actual.append(parsed.intent)
        emotion_expected.append(expected_emotion)
        emotion_actual.append(str(sentiment.get("emotion", "neutral")))
        recommendation_expected.append(expected_recommendation)
        recommendation_ranked.append(ranked_ids)
        checks = {
            "domain_intent": parsed.intent == expected_domain,
            "emotion": sentiment.get("emotion", "neutral") == expected_emotion,
            "recommendation": expected_recommendation in ranked_ids[:3],
        }
        if not all(checks.values()):
            failures.append({
                "id": row.get("id"), "query": query, "checks": checks,
                "expected": {"domain_intent": expected_domain, "emotion": expected_emotion,
                             "recommendation": expected_recommendation},
                "actual": {"domain_intent": parsed.intent, "emotion": sentiment.get("emotion"),
                           "recommendations": ranked_ids},
            })

    n = len(rows)
    hit3 = sum(wanted in ranked[:3] for wanted, ranked in zip(recommendation_expected, recommendation_ranked))
    return {
        "samples": n,
        "scope": "offline deterministic domain intent + sentiment + curated recommendations",
        "legacy_llm_intent": "not_run",
        "domain_intent_accuracy": round(sum(e == a for e, a in zip(domain_expected, domain_actual)) / n, 4) if n else 0.0,
        "domain_intent_macro_f1": round(_macro_f1(domain_expected, domain_actual), 4),
        "emotion_accuracy": round(sum(e == a for e, a in zip(emotion_expected, emotion_actual)) / n, 4) if n else 0.0,
        "emotion_macro_f1": round(_macro_f1(emotion_expected, emotion_actual), 4),
        "recommendation_hit_at_3": round(hit3 / n, 4) if n else 0.0,
        "recommendation_mrr": round(_mrr(recommendation_expected, recommendation_ranked), 4),
        "failures": failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.dataset.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    report = evaluate_rows(rows)
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    # 终端可能是 GBK；写文件后 print 失败不应阻断报告落盘
    try:
        print(rendered)
    except UnicodeEncodeError:
        print(f"[warn] terminal cannot render report; saved to {args.output}")
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
