"""静态审计 golden_set_generalization_v2.jsonl 与 knowledge/*.md。

本脚本只读取评测集和知识库，不调用 LLM、不访问数据库，也不修改生产代码。
用法：
    python eval/audit_dataset_gold.py
    python eval/audit_dataset_gold.py --all-issues
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "eval" / "golden_set_generalization_v2.jsonl"
KNOWLEDGE_DIR = ROOT / "knowledge"

REQUIRED_FIELDS = {
    "id",
    "layer",
    "split",
    "category",
    "question",
    "query",
    "golden_answer",
    "golden_context_ids",
    "metadata_filter",
    "key_points",
    "reference_points",
    "should_refuse",
    "rag_expected",
    "rag_policy",
    "intent",
    "expected_intent",
    "emotion",
    "expected_emotion",
}
ALLOWED_SPLITS = {
    "paraphrase",
    "colloquial",
    "typo_or_spacing",
    "implicit_entity",
    "compositional",
    "multi_turn",
    "boundary",
    "ood_rejection",
}
ALLOWED_POLICIES = {"retrieve", "skip", "reject"}
ALLOWED_INTENTS = {"consult", "ending", "complaint", "chat"}
ALLOWED_EMOTIONS = {"neutral", "happy", "angry", "anxious", "sad"}
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
WORD_RE = re.compile(r"[a-z0-9]+(?:[._/+\-][a-z0-9]+)*|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", re.I)
PUNCT_RE = re.compile(r"[\s\u3000\.,!?;:'\"`~@#$%^&*()\[\]{}<>|\\/，。！？；：‘’“”、《》【】（）「」『』…—–_+=-]+")

# 这些词只用于“证据覆盖率”的启发式计算，不参与生产检索。
STOPWORDS = {
    "的", "了", "吗", "呢", "啊", "呀", "吧", "哦", "嗯", "我", "你", "他", "她", "它",
    "我们", "你们", "这个", "那个", "哪个", "什么", "怎么", "如何", "怎样", "可以", "能否", "是否",
    "请问", "想问", "告诉", "一下", "帮", "帮我", "有关", "相关", "现在", "还是", "比较", "以及",
    "有没有", "为什么", "多少", "哪里", "一个", "一台", "一部", "手机", "问题",
    "请", "要", "需要", "能", "会", "有", "是", "在", "和", "与", "或", "都", "很", "太",
}


def compact(value: Any) -> str:
    """大小写不敏感地去掉空白和标点，保留中文、英文、数字。"""
    text = str(value or "").casefold()
    return PUNCT_RE.sub("", text)


def tokenize(text: Any) -> list[str]:
    """优先用 jieba 做中文词切分；缺失时退回连续中文串/英文数字串。"""
    raw = str(text or "").casefold()
    try:
        import jieba  # type: ignore

        # 评测审计只需稳定边界；不修改 jieba 的全局词典。
        return [t for t in jieba.lcut(raw, cut_all=False) if t.strip() and not PUNCT_RE.fullmatch(t)]
    except Exception:
        return [t for t in WORD_RE.findall(raw) if t.strip()]


def meaningful_tokens(text: Any) -> set[str]:
    result: set[str] = set()
    for token in tokenize(text):
        token = compact(token)
        if not token or token in STOPWORDS:
            continue
        # 对长中文词同时保留连续串；短单字不作为强证据。
        if len(token) == 1 and CJK_RE.fullmatch(token):
            continue
        result.add(token)
    return result


def load_rows(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"line {line_no}: invalid JSON: {exc.msg}")
            continue
        if not isinstance(value, dict):
            errors.append(f"line {line_no}: record is not an object")
            continue
        value["_line"] = line_no
        rows.append(value)
    return rows, errors


def load_docs(directory: Path) -> dict[str, str]:
    docs: dict[str, str] = {}
    for path in sorted(directory.glob("*.md")):
        docs[path.stem] = path.read_text(encoding="utf-8")
    return docs


def heading_names(text: str) -> set[str]:
    return {line.lstrip("#").strip() for line in text.splitlines() if re.match(r"^#{1,6}\s+", line)}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def source_ids(row: dict[str, Any]) -> list[str]:
    values = row.get("golden_context_ids")
    return [str(v).strip() for v in as_list(values) if str(v).strip()]


def add_issue(issues: list[dict[str, Any]], severity: str, code: str, row: dict[str, Any] | None, detail: str) -> None:
    issues.append({
        "severity": severity,
        "code": code,
        "id": row.get("id") if row else None,
        "line": row.get("_line") if row else None,
        "detail": detail,
    })


def evidence_ratio(needles: Iterable[str], haystack: str) -> tuple[float, list[str]]:
    hay_compact = compact(haystack)
    hay_tokens = meaningful_tokens(haystack)
    needles = {compact(x) for x in needles if compact(x)}
    if not needles:
        return 1.0, []
    missing: list[str] = []
    supported = 0
    for needle in needles:
        if needle in hay_compact or needle in hay_tokens:
            supported += 1
        else:
            # 对 jieba 边界差异进行轻量 token 子串兜底。
            parts = meaningful_tokens(needle)
            if parts and all(part in hay_compact or part in hay_tokens for part in parts):
                supported += 1
            else:
                missing.append(needle)
    return supported / len(needles), missing


def source_candidate_scores(row: dict[str, Any], docs: dict[str, str]) -> list[tuple[str, float]]:
    """给出仅供人工复核的词法候选，不把它当作模型检索结果。"""
    query = meaningful_tokens(row.get("query", ""))
    answer = meaningful_tokens(row.get("golden_answer", ""))
    points = set()
    for value in as_list(row.get("key_points")) + as_list(row.get("reference_points")):
        points |= meaningful_tokens(value)
    scored: list[tuple[str, float]] = []
    for source, text in docs.items():
        doc_tokens = meaningful_tokens(text)
        q_score = len(query & doc_tokens) / max(1, len(query))
        p_score = len(points & doc_tokens) / max(1, len(points))
        a_score = len(answer & doc_tokens) / max(1, len(answer))
        score = 0.25 * q_score + 0.55 * p_score + 0.20 * a_score
        scored.append((source, score))
    return sorted(scored, key=lambda item: (-item[1], item[0]))


def check_conversation(row: dict[str, Any], issues: list[dict[str, Any]]) -> None:
    conversation = row.get("conversation")
    if row.get("split") != "multi_turn":
        if conversation not in (None, []):
            add_issue(issues, "WARN", "NON_MULTITURN_CONVERSATION", row, "非 multi_turn 样本包含 conversation")
        return
    if not isinstance(conversation, list) or len(conversation) < 3:
        add_issue(issues, "ERROR", "MULTITURN_SHAPE", row, "multi_turn 必须至少包含 user/assistant/user 三条消息")
        return
    expected_role = "user"
    for index, message in enumerate(conversation):
        if not isinstance(message, dict) or message.get("role") != expected_role or not str(message.get("content", "")).strip():
            add_issue(issues, "ERROR", "MULTITURN_ROLE_ORDER", row, f"第 {index + 1} 条消息角色或内容不符合交替顺序")
            break
        expected_role = "assistant" if expected_role == "user" else "user"
    final_user = conversation[-1].get("content", "") if isinstance(conversation[-1], dict) else ""
    if compact(final_user) != compact(row.get("query", "")):
        add_issue(issues, "ERROR", "MULTITURN_QUERY_MISMATCH", row, "conversation 最后一条 user 与 query 不一致")
    prior_users = [m.get("content", "") for m in conversation[:-1] if isinstance(m, dict) and m.get("role") == "user"]
    if not prior_users:
        add_issue(issues, "WARN", "MULTITURN_NO_HISTORY", row, "multi_turn 没有可供改写的历史 user 消息")


def audit(rows: list[dict[str, Any]], docs: dict[str, str], parse_errors: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    doc_headings = {source: heading_names(text) for source, text in docs.items()}
    ids = [str(row.get("id", "")) for row in rows]
    queries = [compact(row.get("query", "")) for row in rows]
    for error in parse_errors:
        add_issue(issues, "ERROR", "JSON_PARSE", None, error)
    for value, count in Counter(ids).items():
        if value and count > 1:
            add_issue(issues, "ERROR", "DUPLICATE_ID", None, f"id={value!r} appears {count} times")
    for value, count in Counter(queries).items():
        if value and count > 1:
            add_issue(issues, "WARN", "DUPLICATE_QUERY", None, f"normalized query appears {count} times")

    for row in rows:
        _row_id = row.get("id", "<missing>")
        missing = REQUIRED_FIELDS - set(row)
        if missing:
            add_issue(issues, "ERROR", "MISSING_FIELDS", row, ", ".join(sorted(missing)))
        if not str(row.get("query", "")).strip():
            add_issue(issues, "ERROR", "EMPTY_QUERY", row, "query 为空")
        if not str(row.get("golden_answer", "")).strip():
            add_issue(issues, "ERROR", "EMPTY_GOLDEN_ANSWER", row, "golden_answer 为空")

        policy = row.get("rag_policy")
        if policy not in ALLOWED_POLICIES:
            add_issue(issues, "ERROR", "INVALID_RAG_POLICY", row, repr(policy))
        if row.get("split") not in ALLOWED_SPLITS:
            add_issue(issues, "WARN", "UNKNOWN_SPLIT", row, repr(row.get("split")))
        if row.get("intent") not in ALLOWED_INTENTS or row.get("expected_intent") not in ALLOWED_INTENTS:
            add_issue(issues, "ERROR", "INVALID_INTENT", row, f"intent={row.get('intent')!r}, expected={row.get('expected_intent')!r}")
        if row.get("emotion") not in ALLOWED_EMOTIONS or row.get("expected_emotion") not in ALLOWED_EMOTIONS:
            add_issue(issues, "ERROR", "INVALID_EMOTION", row, f"emotion={row.get('emotion')!r}, expected={row.get('expected_emotion')!r}")

        if row.get("intent") != row.get("expected_intent"):
            add_issue(issues, "ERROR", "INTENT_LABEL_DISAGREEMENT", row, "intent 与 expected_intent 不一致")
        if row.get("emotion") != row.get("expected_emotion"):
            add_issue(issues, "ERROR", "EMOTION_LABEL_DISAGREEMENT", row, "emotion 与 expected_emotion 不一致")
        if (policy == "retrieve") != bool(row.get("rag_expected")):
            add_issue(issues, "ERROR", "RAG_POLICY_DISAGREEMENT", row, "retrieve 与 rag_expected 不一致")
        if (policy == "reject") != bool(row.get("should_refuse")):
            add_issue(issues, "ERROR", "REFUSAL_POLICY_DISAGREEMENT", row, "reject 与 should_refuse 不一致")

        context = source_ids(row)
        golden_context = [str(v).strip() for v in as_list(row.get("golden_context")) if str(v).strip()]
        metadata_source = (row.get("metadata_filter") or {}).get("source") if isinstance(row.get("metadata_filter"), dict) else None
        expected_sources = [str(v).strip() for v in as_list(row.get("expected_sources")) if str(v).strip()]
        if context != golden_context and (context or golden_context):
            add_issue(issues, "ERROR", "CONTEXT_ID_MISMATCH", row, "golden_context 与 golden_context_ids 不一致")
        if metadata_source and context and metadata_source not in context:
            add_issue(issues, "ERROR", "METADATA_SOURCE_MISMATCH", row, f"metadata_filter.source={metadata_source!r} 不在 golden_context_ids")
        if expected_sources and set(expected_sources) != set(context):
            add_issue(issues, "WARN", "EXPECTED_SOURCES_INCOMPLETE", row, "expected_sources 与 golden_context_ids 不一致")

        if policy == "retrieve":
            if not context:
                add_issue(issues, "ERROR", "RETRIEVE_WITHOUT_GOLD", row, "retrieve 样本没有 golden_context_ids")
            unknown = sorted(set(context) - set(docs))
            if unknown:
                add_issue(issues, "ERROR", "UNKNOWN_GOLD_SOURCE", row, ", ".join(unknown))
            if not row.get("key_points") or not row.get("reference_points"):
                add_issue(issues, "ERROR", "MISSING_EVIDENCE_POINTS", row, "retrieve 样本缺 key_points/reference_points")
            if row.get("golden_sections"):
                for section in as_list(row.get("golden_sections")):
                    if not any(str(section).strip() in doc_headings.get(source, set()) for source in context):
                        add_issue(issues, "WARN", "UNKNOWN_GOLD_SECTION", row, repr(section))
            else:
                add_issue(issues, "INFO", "NO_SECTION_GOLD", row, "没有 golden_sections，当前只能做文件级审计")

            selected_text = "\n".join(docs.get(source, "") for source in context)
            points = as_list(row.get("key_points")) + as_list(row.get("reference_points"))
            point_ratio, missing_points = evidence_ratio(points, selected_text)
            if point_ratio < 0.50:
                add_issue(issues, "ERROR", "GOLD_POINTS_UNSUPPORTED", row, f"黄金文档只支持 {point_ratio:.0%} 的 points；缺失={missing_points[:8]}")
            elif missing_points:
                add_issue(issues, "WARN", "GOLD_POINTS_PARTIAL", row, f"黄金文档支持 {point_ratio:.0%} 的 points；缺失={missing_points[:8]}")

            answer_ratio, missing_answer = evidence_ratio(meaningful_tokens(row.get("golden_answer", "")), selected_text)
            if answer_ratio < 0.40:
                add_issue(issues, "WARN", "GOLD_ANSWER_WEAK_EVIDENCE", row, f"golden_answer 词法证据覆盖 {answer_ratio:.0%}；缺失={missing_answer[:8]}")

            candidates = source_candidate_scores(row, docs)
            top_source, top_score = candidates[0]
            gold_scores = [score for source, score in candidates if source in context]
            gold_score = max(gold_scores, default=0.0)
            if top_source not in context and top_score >= gold_score + 0.20 and top_score >= 0.25:
                add_issue(issues, "WARN", "CANDIDATE_DISAGREES_WITH_GOLD", row, f"词法候选 top={top_source}:{top_score:.2f}，gold={gold_score:.2f}；需人工复核")
        else:
            if context or row.get("key_points") or row.get("reference_points"):
                add_issue(issues, "WARN", "NON_RETRIEVE_HAS_GOLD", row, f"policy={policy!r} 但存在文件/证据标注")
            if policy == "reject" and not bool(row.get("should_refuse")):
                add_issue(issues, "ERROR", "REJECT_NOT_REFUSAL", row, "reject 样本 should_refuse 应为 true")

        if row.get("split") == "multi_turn" and policy == "skip":
            add_issue(issues, "INFO", "MULTITURN_SKIP", row, "多轮最后一句被标为 skip；需确认这是刻意评估闲聊/结束语，而非依赖历史实体的查询")
        check_conversation(row, issues)

    summary = {
        "dataset": str(DATASET),
        "knowledge_dir": str(KNOWLEDGE_DIR),
        "rows": len(rows),
        "knowledge_files": len(docs),
        "source_ids": sorted(docs),
        "by_split": dict(Counter(row.get("split") for row in rows)),
        "by_policy": dict(Counter(row.get("rag_policy") for row in rows)),
        "by_intent": dict(Counter(row.get("expected_intent") for row in rows)),
        "by_emotion": dict(Counter(row.get("expected_emotion") for row in rows)),
        "retrieve_rows": sum(row.get("rag_policy") == "retrieve" for row in rows),
        "rows_with_sections": sum(bool(row.get("golden_sections")) for row in rows),
        "rows_with_expected_sources": sum(bool(row.get("expected_sources")) for row in rows),
        "multi_turn_rows": sum(row.get("split") == "multi_turn" for row in rows),
        "issues": len(issues),
        "errors": sum(item["severity"] == "ERROR" for item in issues),
        "warnings": sum(item["severity"] == "WARN" for item in issues),
        "info": sum(item["severity"] == "INFO" for item in issues),
    }
    return issues, summary


def print_report(issues: list[dict[str, Any]], summary: dict[str, Any], all_issues: bool) -> None:
    print("DATASET GOLD AUDIT")
    print(f"rows={summary['rows']} knowledge_files={summary['knowledge_files']} retrieve={summary['retrieve_rows']} multi_turn={summary['multi_turn_rows']}")
    print(f"rows_with_sections={summary['rows_with_sections']} rows_with_expected_sources={summary['rows_with_expected_sources']}")
    print(f"splits={json.dumps(summary['by_split'], ensure_ascii=True, sort_keys=True)}")
    print(f"policies={json.dumps(summary['by_policy'], ensure_ascii=True, sort_keys=True)}")
    print(f"intents={json.dumps(summary['by_intent'], ensure_ascii=True, sort_keys=True)}")
    print(f"emotions={json.dumps(summary['by_emotion'], ensure_ascii=True, sort_keys=True)}")
    print(f"issues={summary['issues']} errors={summary['errors']} warnings={summary['warnings']} info={summary['info']}")
    print("\nISSUES")
    visible = issues if all_issues else [item for item in issues if item["severity"] != "INFO"]
    if not visible:
        print("none")
        return
    for item in visible:
        location = item["id"] or f"line {item['line']}"
        print(f"[{item['severity']}] {item['code']} {location}: {item['detail']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-issues", action="store_true", help="同时打印 INFO 级提示")
    args = parser.parse_args()
    if not DATASET.exists():
        print(f"dataset not found: {DATASET}", file=sys.stderr)
        return 2
    if not KNOWLEDGE_DIR.exists():
        print(f"knowledge dir not found: {KNOWLEDGE_DIR}", file=sys.stderr)
        return 2
    rows, parse_errors = load_rows(DATASET)
    docs = load_docs(KNOWLEDGE_DIR)
    issues, summary = audit(rows, docs, parse_errors)
    print_report(issues, summary, args.all_issues)
    # 静态审计发现问题时仍返回 0，便于人工审阅完整报告；脚本本身失败才返回非 0。
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
