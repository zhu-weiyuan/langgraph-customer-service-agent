import json
from pathlib import Path

from scripts.ingest_knowledge import knowledge_files
from scripts.validate_golden_set import GoldenSetValidator

ROOT = Path(__file__).resolve().parents[1]

def load_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]

def test_core_golden_set_is_current_mobile_corpus():
    core = load_jsonl(ROOT / "eval" / "golden_set_v2.jsonl")
    assert len(core) == 130
    assert all(row.get("id", "").startswith("mobile-") for row in core)
    assert not any(
        any(term in json.dumps(row, ensure_ascii=False).lower()
            for term in ("智能音箱", "smartlink", "x-100", "音箱"))
        for row in core
    )
    assert sum(bool(row.get("should_refuse")) for row in core) == 6


def test_all_current_eval_sets_are_mobile_and_have_unique_ids():
    for name in ("intent_emotion_rag_dataset.jsonl", "retrieval_eval.jsonl", "rag_eval_hard.jsonl"):
        rows = load_jsonl(ROOT / "eval" / name)
        assert rows
        ids = [row["id"] for row in rows]
        assert len(ids) == len(set(ids))
        payload = json.dumps(rows, ensure_ascii=False).lower()
        assert "智能音箱" not in payload
        assert "smartlink" not in payload


def test_knowledge_manifest_excludes_repository_readme():
    files = knowledge_files(ROOT / "knowledge")
    assert all(path.name != "README.md" for path in files)
    assert files

def test_validator_json_output_is_machine_readable(capsys):
    validator = GoldenSetValidator()
    result = validator.validate_v2(ROOT / "eval" / "golden_set_v2.jsonl")
    assert result.error_count == 0
    payload = json.dumps([result.to_dict()], ensure_ascii=False)
    assert json.loads(payload)[0]["total_samples"] == 130


def test_composite_dataset_does_not_require_rag_for_chat_or_endings():
    rows = load_jsonl(ROOT / "eval" / "intent_emotion_rag_dataset.jsonl")
    for row in rows:
        if row.get("expected_intent") in {"chat", "ending"} or row.get("category") == "无关请求":
            assert row.get("rag_expected") is False, row["id"]
            assert row.get("expected_doc_keywords") == [], row["id"]


def test_support_question_not_mislabeled_as_complaint():
    rows = {row["id"]: row for row in load_jsonl(ROOT / "eval" / "intent_emotion_rag_dataset.jsonl")}
    assert rows["mobile-088"]["expected_intent"] == "consult"
from scripts.run_intent_emotion_rag_eval import keyword_rank, rag_policy


def test_eval_keyword_matching_ignores_formatting_spaces_and_punctuation():
    results = [{"title": "开机故障", "content": "请先充电 30 分钟，再长按电源键。"}]
    assert keyword_rank(results, ["充电30分钟"]) == 1


def test_eval_rag_policy_skips_chat_and_endings_but_rejects_out_of_domain_consult():
    assert rag_policy({"expected_intent": "chat", "rag_expected": False}) == "skip"
    assert rag_policy({"expected_intent": "ending", "rag_expected": False}) == "skip"
    assert rag_policy({"expected_intent": "consult", "category": "无关请求", "rag_expected": False}) == "reject"
    assert rag_policy({"expected_intent": "consult", "rag_expected": True}) == "retrieve"


def test_complaint_case_matches_production_no_rag_route():
    rows = {row["id"]: row for row in load_jsonl(ROOT / "eval" / "intent_emotion_rag_dataset.jsonl")}
    case = rows["mobile-072"]
    assert case["expected_intent"] == "complaint"
    assert case["rag_expected"] is False
    assert case["expected_doc_keywords"] == []
    assert rag_policy(case) == "skip"

from scripts.validate_generalization_set import validate as validate_generalization


def test_generalization_set_schema_and_split_coverage():
    rows = load_jsonl(ROOT / "eval" / "golden_set_generalization_v1.jsonl")
    result = validate_generalization(rows, load_jsonl(ROOT / "eval" / "golden_set_v2.jsonl"))
    assert result["valid"], result["errors"]
    assert result["total"] == 66
    assert set(result["split_counts"]) == {
        "paraphrase", "colloquial", "typo_or_spacing", "implicit_entity",
        "compositional", "multi_turn", "ood_rejection", "boundary",
    }
    assert result["policy_counts"] == {"reject": 8, "retrieve": 56, "skip": 2}


def test_generalization_set_multiturn_and_ood_contracts():
    rows = load_jsonl(ROOT / "eval" / "golden_set_generalization_v1.jsonl")
    for row in rows:
        if row["split"] == "multi_turn":
            assert row["conversation"]
        if row["split"] == "ood_rejection":
            assert row["rag_policy"] == "reject"
            assert row["should_refuse"] is True
            assert row["rag_expected"] is False


def test_generalization_set_has_no_normalized_query_overlap_with_core():
    rows = load_jsonl(ROOT / "eval" / "golden_set_generalization_v1.jsonl")
    core = load_jsonl(ROOT / "eval" / "golden_set_v2.jsonl")
    def normalize(value):
        return "".join(ch for ch in str(value or "").lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    core_queries = {normalize(row["query"]) for row in core}
    assert not [row["id"] for row in rows if normalize(row["query"]) in core_queries]
from scripts.run_intent_emotion_rag_eval import (
    expected_evidence,
    predict_intent,
    retrieval_rank,
)


def test_generalization_evidence_ids_are_used_and_reportable():
    case = {"golden_context_ids": ["troubleshooting"], "golden_context": ["troubleshooting"]}
    results = [{"source": "troubleshooting", "id": "troubleshooting:p0:c0", "content": "开机"}]
    assert expected_evidence(case) == {"keywords": [], "source_ids": ["troubleshooting"]}
    assert retrieval_rank(results, case) == 1


def test_fast_intent_generalization_boundaries():
    assert predict_intent("客服在不在") == "chat"
    assert predict_intent("能回答一下吗") == "chat"
    assert predict_intent("好的谢谢，先这样") == "ending"
    assert predict_intent("手机为什么发热，我有点失望") == "consult"
    assert predict_intent("客服一直敷衍，太离谱了") == "complaint"


def test_fast_intent_handles_generalization_boundaries_v2():
    rows = load_jsonl(ROOT / "eval" / "golden_set_generalization_v2.jsonl")
    mismatches = [
        (row["id"], predict_intent(row["query"]), row["expected_intent"])
        for row in rows
        if predict_intent(row["query"]) != row["expected_intent"]
    ]
    assert mismatches == [], mismatches


def test_fast_intent_does_not_turn_real_questions_into_chat_or_ending():
    assert predict_intent("手机丢了以后怎样远程锁住它？") == "consult"
    assert predict_intent("谢谢，已经查到物流了，顺便问下配送一般多久？") == "consult"
    assert predict_intent("退款拖了好几天，我很着急，什么时候能到账？") == "consult"
    assert predict_intent("怎么又没人管了，太失望了。") == "complaint"
    assert predict_intent("别再让我重复描述了，真的被气到了。") == "complaint"
