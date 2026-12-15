#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validate the generalization evaluation set without touching runtime data."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "eval" / "golden_set_generalization_v1.jsonl"
CORE_DATASET = ROOT / "eval" / "golden_set_v2.jsonl"
VALID_SPLITS = {
    "paraphrase", "colloquial", "typo_or_spacing", "implicit_entity",
    "compositional", "multi_turn", "ood_rejection", "boundary",
}
VALID_POLICIES = {"retrieve", "skip", "reject"}
VALID_ROLES = {"system", "user", "assistant"}
OLD_DOMAIN_TERMS = ("智能音箱", "smartlink", "x-100", "音箱")


def normalize_text(value: Any) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig") as fh:
        for line_no, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"第 {line_no} 行 JSON 无法解析: {exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"第 {line_no} 行必须是 JSON 对象")
            value["_line"] = line_no
            rows.append(value)
    return rows


def validate(rows: Iterable[Dict[str, Any]], core_rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    rows = list(rows)
    core_rows = list(core_rows)
    errors: List[str] = []
    warnings: List[str] = []
    required = {
        "id", "layer", "split", "category", "difficulty", "question", "query",
        "golden_answer", "golden_context", "golden_context_ids", "metadata_filter",
        "key_points", "reference_points", "should_refuse", "rag_expected", "rag_policy",
        "expected_intent", "expected_emotion",
    }
    ids = set()
    queries = set()
    core_queries = {normalize_text(row.get("query")) for row in core_rows}
    split_counts: Counter[str] = Counter()
    policy_counts: Counter[str] = Counter()

    for row in rows:
        line = row.get("_line", "?")
        rid = row.get("id")
        if not rid:
            errors.append(f"第 {line} 行缺少 id")
        elif rid in ids:
            errors.append(f"第 {line} 行 ID 重复: {rid}")
        else:
            ids.add(rid)
        missing = sorted(required - row.keys())
        if missing:
            errors.append(f"{rid or line} 缺少字段: {', '.join(missing)}")
        split = row.get("split")
        policy = row.get("rag_policy")
        split_counts[str(split)] += 1
        policy_counts[str(policy)] += 1
        if split not in VALID_SPLITS:
            errors.append(f"{rid} split 无效: {split!r}")
        if policy not in VALID_POLICIES:
            errors.append(f"{rid} rag_policy 无效: {policy!r}")
        if row.get("layer") != "generation":
            errors.append(f"{rid} layer 必须为 generation")
        if row.get("query") != row.get("question"):
            warnings.append(f"{rid} question 与 query 不一致")
        nq = normalize_text(row.get("query"))
        if not nq:
            errors.append(f"{rid} query 为空")
        elif nq in queries:
            errors.append(f"{rid} 与泛化集其他样本 query 重复")
        else:
            queries.add(nq)
        if nq in core_queries:
            errors.append(f"{rid} 与核心集 query 重复: {row.get('query')}")

        ids_for_context = row.get("golden_context_ids")
        contexts = row.get("golden_context")
        if not isinstance(ids_for_context, list) or not all(isinstance(v, str) and v for v in ids_for_context):
            errors.append(f"{rid} golden_context_ids 必须是非空字符串列表或空列表")
        if not isinstance(contexts, list):
            errors.append(f"{rid} golden_context 必须是列表")
        if not isinstance(row.get("key_points"), list) or not isinstance(row.get("reference_points"), list):
            errors.append(f"{rid} key_points/reference_points 必须是列表")
        if not isinstance(row.get("metadata_filter"), dict):
            errors.append(f"{rid} metadata_filter 必须是对象")
        if not isinstance(row.get("should_refuse"), bool) or not isinstance(row.get("rag_expected"), bool):
            errors.append(f"{rid} should_refuse/rag_expected 必须是布尔值")

        is_chat_or_ending = str(row.get("expected_intent", "")).lower() in {"chat", "ending"}
        if policy == "retrieve":
            if row.get("should_refuse"):
                errors.append(f"{rid} 拒答样本不能使用 retrieve")
            if not ids_for_context or not row.get("key_points"):
                errors.append(f"{rid} retrieve 样本必须有 golden_context_ids 和 key_points")
            if row.get("rag_expected") is not True:
                errors.append(f"{rid} retrieve 样本 rag_expected 必须为 true")
        elif policy == "reject":
            if row.get("should_refuse") is not True or row.get("rag_expected") is not False:
                errors.append(f"{rid} reject 样本必须 should_refuse=true 且 rag_expected=false")
            if ids_for_context or contexts or row.get("key_points") or row.get("reference_points"):
                errors.append(f"{rid} reject 样本不应带 golden context/key points")
        elif policy == "skip":
            if row.get("rag_expected") is not False:
                errors.append(f"{rid} skip 样本 rag_expected 必须为 false")
            if ids_for_context or contexts or row.get("key_points") or row.get("reference_points"):
                errors.append(f"{rid} skip 样本不应带 golden context/key points")
            if not (is_chat_or_ending or row.get("expected_intent") == "complaint"):
                warnings.append(f"{rid} 是非闲聊/结束/投诉样本但跳过 RAG，请确认标注")

        if split == "ood_rejection" and policy != "reject":
            errors.append(f"{rid} ood_rejection 必须使用 reject")
        if split == "multi_turn":
            conversation = row.get("conversation")
            if not isinstance(conversation, list) or not conversation:
                errors.append(f"{rid} multi_turn 必须有 conversation")
            else:
                for turn in conversation:
                    if not isinstance(turn, dict) or turn.get("role") not in VALID_ROLES or not isinstance(turn.get("content"), str) or not turn.get("content", "").strip():
                        errors.append(f"{rid} conversation 存在非法轮次")
        elif row.get("conversation") is not None and not isinstance(row.get("conversation"), list):
            errors.append(f"{rid} conversation 必须是列表")

        payload = json.dumps(row, ensure_ascii=False).lower()
        if any(term in payload for term in OLD_DOMAIN_TERMS) and policy not in {"reject"}:
            errors.append(f"{rid} 正常样本混入旧知识库领域词")

    for split in sorted(VALID_SPLITS):
        if not split_counts[split]:
            errors.append(f"split 缺失: {split}")

    return {
        "valid": not errors,
        "total": len(rows),
        "split_counts": dict(sorted(split_counts.items())),
        "policy_counts": dict(sorted(policy_counts.items())),
        "errors": errors,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="校验泛化 RAG/生成评测集")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--core-dataset", default=str(CORE_DATASET))
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    try:
        result = validate(load_jsonl(Path(args.dataset)), load_jsonl(Path(args.core_dataset)))
    except (OSError, ValueError) as exc:
        result = {"valid": False, "total": 0, "errors": [str(exc)], "warnings": []}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"泛化评测集: {result['total']} 条")
        print(f"split: {result.get('split_counts', {})}")
        print(f"策略: {result.get('policy_counts', {})}")
        for message in result.get("warnings", []):
            print(f"WARN: {message}")
        for message in result.get("errors", []):
            print(f"ERROR: {message}")
        print("结果: " + ("通过" if result["valid"] else "失败"))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
