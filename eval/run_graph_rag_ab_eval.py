#!/usr/bin/env python3
"""Offline A/B evaluation for normal retrieval versus evidence-grounded Graph RAG.

Both arms use the same query and base retriever.  The Graph arm *only* adds
chunks returned by ``PostgresKnowledgeGraph.expand``; those chunks have a
foreign-key-backed ``kg_evidence -> rag_chunks`` trail.  Therefore the report
separates a real graph outage/skipped prerequisite from a genuine zero gain.

Usage:
    python eval/run_graph_rag_ab_eval.py
    python eval/run_graph_rag_ab_eval.py --dataset eval/rag_eval_layered.jsonl --k 5
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_cases(path: Path) -> list[dict[str, Any]]:
    cases = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        case = json.loads(raw)
        if not str(case.get("query") or "").strip():
            raise ValueError(f"{path}:{number} is missing query")
        if not case.get("golden_context_ids") and not case.get("expected_doc_keywords"):
            raise ValueError(f"{path}:{number} needs golden_context_ids or expected_doc_keywords")
        cases.append(case)
    return cases


def _source_matches(hit: Mapping[str, Any], golden_ids: Iterable[str]) -> bool:
    blob = " ".join(str(hit.get(key) or "") for key in ("source", "doc_id", "title")).lower()
    return any(str(item).lower().replace(".md", "") in blob for item in golden_ids)


def _keyword_matches(hit: Mapping[str, Any], keywords: Iterable[str]) -> bool:
    blob = " ".join(str(hit.get(key) or "") for key in ("title", "content", "text")).lower()
    return all(str(item).lower() in blob for item in keywords)


def relevance(case: Mapping[str, Any], hit: Mapping[str, Any]) -> bool:
    golden = case.get("golden_context_ids") or []
    if golden:
        return _source_matches(hit, golden)
    return _keyword_matches(hit, case.get("expected_doc_keywords") or [])


def relevance_total(case: Mapping[str, Any]) -> int:
    return max(1, len(case.get("golden_context_ids") or []))


def metric_rows(cases: list[dict[str, Any]], runs: list[list[dict[str, Any]]], k: int) -> dict[str, float]:
    recall_sum = mrr_sum = hit_sum = 0.0
    for case, hits in zip(cases, runs):
        flags = [relevance(case, hit) for hit in hits[:k]]
        hit_sum += 1.0 if any(flags) else 0.0
        recall_sum += min(1.0, sum(flags) / relevance_total(case))
        for index, flag in enumerate(flags, start=1):
            if flag:
                mrr_sum += 1.0 / index
                break
    count = len(cases)
    return {
        f"hit_rate_at_{k}": round(hit_sum / count, 4) if count else 0.0,
        f"recall_at_{k}": round(recall_sum / count, 4) if count else 0.0,
        "mrr": round(mrr_sum / count, 4) if count else 0.0,
    }


def run_ab(cases: list[dict[str, Any]], *, retrieve: Callable[[str, int], list[dict[str, Any]]],
           graph_expand: Callable[[str, int], list[dict[str, Any]]], k: int) -> dict[str, Any]:
    """Run the two arms with injected dependencies so metric semantics are unit-testable."""
    from agent.knowledge_graph import merge_evidence

    plain_runs: list[list[dict[str, Any]]] = []
    graph_runs: list[list[dict[str, Any]]] = []
    plain_ms = graph_ms = 0.0
    graph_new_hits = graph_traceable_hits = 0
    details = []

    for case in cases:
        query = str(case["query"])
        started = time.perf_counter()
        plain = list(retrieve(query, k))[:k]
        plain_ms += (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        graph_hits = list(graph_expand(query, k))
        augmented = merge_evidence(plain, graph_hits, limit=k)
        graph_ms += (time.perf_counter() - started) * 1000
        plain_runs.append(plain)
        graph_runs.append(augmented)
        plain_keys = {str(hit.get("id") or hit.get("chunk_id") or "") for hit in plain}
        extra = [hit for hit in augmented if str(hit.get("id") or hit.get("chunk_id") or "") not in plain_keys]
        graph_new_hits += len(extra)
        graph_traceable_hits += sum(1 for hit in graph_hits if hit.get("id") and hit.get("graph_evidence", {}).get("relation_id"))
        details.append({
            "id": case.get("id"), "query": query,
            "plain_count": len(plain), "graph_evidence_count": len(graph_hits),
            "augmented_count": len(augmented), "new_graph_chunks": len(extra),
        })

    total_graph_hits = sum(item["graph_evidence_count"] for item in details)
    return {
        "status": "ok",
        "samples": len(cases),
        "k": k,
        "plain": {**metric_rows(cases, plain_runs, k), "average_latency_ms": round(plain_ms / len(cases), 2) if cases else 0.0},
        "graph": {**metric_rows(cases, graph_runs, k), "average_latency_ms": round(graph_ms / len(cases), 2) if cases else 0.0},
        "graph_added_chunks": graph_new_hits,
        "graph_evidence_hits": total_graph_hits,
        "graph_citation_traceability": round(graph_traceable_hits / total_graph_hits, 4) if total_graph_hits else None,
        "details": details,
    }


def prerequisites() -> tuple[bool, str | None]:
    from agent.runtime_db import connection, is_postgres_available, table_exists
    if not is_postgres_available():
        return False, "postgres_dsn_not_configured"
    try:
        with connection(autocommit=True) as conn:
            missing = [name for name in ("rag_chunks", "kg_entities", "kg_relations", "kg_evidence") if not table_exists(conn, name)]
        return (not missing), (f"missing_tables:{','.join(missing)}" if missing else None)
    except Exception as exc:
        return False, f"database_unavailable:{type(exc).__name__}"


def run_live(cases: list[dict[str, Any]], k: int, tenant_id: str) -> dict[str, Any]:
    ready, reason = prerequisites()
    if not ready:
        return {"status": "unavailable", "reason": reason, "samples": len(cases)}
    from agent.knowledge_graph import PostgresKnowledgeGraph
    from agent.rag_backend import retrieve
    graph = PostgresKnowledgeGraph()
    return run_ab(
        cases,
        retrieve=lambda query, top_k: retrieve(query, top_k=top_k),
        graph_expand=lambda query, top_k: graph.expand(query, tenant_id=tenant_id, max_hops=2, limit=top_k),
        k=k,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Graph RAG A/B retrieval evaluation")
    parser.add_argument("--dataset", type=Path, default=ROOT / "eval" / "rag_eval_layered.jsonl")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--tenant-id", default="default")
    parser.add_argument("--output", type=Path, default=ROOT / "eval" / "reports" / "graph_rag_ab_latest.json")
    args = parser.parse_args(argv)
    if args.k < 1:
        parser.error("--k must be >= 1")
    cases = load_cases(args.dataset)
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "dataset": str(args.dataset),
        "tenant_id": args.tenant_id,
        **run_live(cases, args.k, args.tenant_id),
    }
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    print(payload)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(payload + "\n", encoding="utf-8")
    return 0 if report["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
