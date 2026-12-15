from eval.run_real_eval import RealEvaluator


def _evaluator():
    evaluator = object.__new__(RealEvaluator)
    evaluator.repeat = 1
    evaluator._conversation_ids = set()
    return evaluator


def _row(rag_policy, *, relevance=1.0, precision=0.0):
    return {
        "id": f"{rag_policy}-{relevance}-{precision}",
        "rag_policy": rag_policy,
        "retrieval_attempted": rag_policy == "retrieve",
        "should_refuse": False,
        "weight": 1.0,
        "hit_rate_at_k": 1.0 if rag_policy == "retrieve" else None,
        "mrr": 1.0 if rag_policy == "retrieve" else None,
        "generation": {
            "context_recall": 1.0 if rag_policy == "retrieve" else 0.0,
            "context_precision": precision,
            "faithfulness": 1.0 if rag_policy == "retrieve" else 0.0,
            "answer_relevancy": relevance,
            "answer_correctness": relevance,
            "citation_accuracy": 1.0 if rag_policy == "retrieve" else 0.0,
            "citation_valid": True,
            "context_recall_parse_ok": True,
            "context_precision_parse_ok": True,
            "faithfulness_parse_ok": True,
            "answer_relevancy_parse_ok": True,
            "answer_correctness_parse_ok": True,
            "citation_parse_ok": True,
        },
    }


def test_generation_context_budget_is_separate_from_retrieval_k():
    evaluator = object.__new__(RealEvaluator)
    evaluator.k = 5
    evaluator.generation_k = 3
    hits = [{"source": str(i), "id": f"chunk-{i}"} for i in range(1, 6)]
    selected = evaluator.select_generation_contexts(hits)
    assert [item["source"] for item in selected] == ["1", "2", "3"]
    assert len(hits) == 5


def test_generation_context_budget_zero_means_all_retrieved():
    evaluator = object.__new__(RealEvaluator)
    evaluator.k = 5
    evaluator.generation_k = 5
    hits = [{"source": str(i)} for i in range(1, 6)]
    assert evaluator.select_generation_contexts(hits) == hits


def test_context_metrics_exclude_generation_cases_that_skip_rag():
    evaluator = _evaluator()
    agg = evaluator._aggregate([_row("retrieve", relevance=0.8, precision=0.5),
                                _row("skip", relevance=1.0, precision=0.0)],
                               {"k": 5, "generation_k": 3})
    assert agg["metrics"]["context_precision"] == 0.5
    assert agg["metrics"]["faithfulness"] == 1.0
    assert agg["metrics"]["answer_relevancy"] == 0.9
    assert agg["counts"]["generation_with_retrieval_context"] == 1
    assert agg["counts"]["generation_without_retrieval_context"] == 1
