#!/usr/bin/env python3
"""Real A/B evaluation of clean rebuilt RAG index + supervised Graph-RAG.

Run BEFORE switching active (pass explicit --old-version and --new-version).
Both index arms use the exact production pgvector retrieval function
(``retrieve_with_backend``) via opt-in ``RAG_INDEX_VERSION_OVERRIDE``.
Query embeddings are memoized so both arms compare identical query vectors.

Graph comparison runs on live PostgreSQL with three arms sharing the SAME base
RAG hits:
  1) plain RAG (no graph)
  2) legacy fixed-2-hop expand (limit=5)
  3) supervised bounded expansion (limit=3, max_extra_hops=2)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from eval.run_graph_rag_ab_eval import _source_matches  # noqa: E402


def _kw_list(case: dict) -> list[str]:
    return [str(k) for k in (case.get("expected_doc_keywords") or []) if k and str(k).lower() != "none"]


def _kw_rank(hits: list[dict], kws: list[str], k: int) -> int:
    for rank, r in enumerate(hits[:k], start=1):
        hay = (str(r.get("title", "")) + " " + str(r.get("content", r.get("text", "")))).lower()
        if any(kw.lower() in hay for kw in kws):
            return rank
    return 0


def keyword_metrics(cases: list[dict], runs: list[list[dict]], k: int) -> dict:
    n = max(1, len(cases))
    hits = mrr = 0.0
    for c, r in zip(cases, runs):
        rank = _kw_rank(r, _kw_list(c), k)
        if rank:
            hits += 1
            mrr += 1.0 / rank
    return {f"keyword_hit_rate_at_{k}": round(hits / n, 4), "keyword_mrr": round(mrr / n, 4), "n": len(cases)}


def source_metrics(cases: list[dict], runs: list[list[dict]], k: int) -> dict:
    gc = [c for c in cases if c.get("golden_context_ids")]
    gr = [r for c, r in zip(cases, runs) if c.get("golden_context_ids")]
    if not gc:
        return {}
    n = len(gc)
    hit = mrr = 0.0
    for c, r in zip(gc, gr):
        for rank, h in enumerate(r[:k], start=1):
            if _source_matches(h, c["golden_context_ids"]):
                hit += 1
                mrr += 1.0 / rank
                break
    return {f"golden_source_hit_rate_at_{k}": round(hit / n, 4), "golden_source_mrr": round(mrr / n, 4), "n": n}


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def _tok_in(tok: str, blob: str) -> bool:
    t = re.escape(str(tok)).replace(r"\ ", r"\s*")
    if any(ch.isdigit() for ch in str(tok)):
        t = r"(?<![0-9])" + t + r"(?![0-9])"
    return re.search(t, blob, re.I) is not None


def _hit_text(h: dict) -> str:
    return " ".join(str(h.get(k) or "") for k in ("title", "content", "text"))


def phone_metrics(cases: list[dict[str, Any]], runs: list[list[dict]], k: int) -> dict[str, float]:
    model_hit = fact_ctx_hit = single_chunk_fact_hit = 0
    for case, hits in zip(cases, runs):
        top = hits[:k]
        full_blob = " ".join(_hit_text(h) for h in top)
        aliases = case["model_aliases"]
        has_model = any(_tok_in(a, full_blob) for a in aliases)
        has_fact = all(any(_tok_in(tok, full_blob) for tok in grp) for grp in case["expected_fact_groups"])
        if has_model:
            model_hit += 1
        if has_model and has_fact:
            fact_ctx_hit += 1
        for h in top:
            bt = _hit_text(h)
            if any(_tok_in(a, bt) for a in aliases) and all(any(_tok_in(tok, bt) for tok in grp) for grp in case["expected_fact_groups"]):
                single_chunk_fact_hit += 1
                break
    n = max(1, len(cases))
    return {
        "model_recall_at_k": round(model_hit / n, 4),
        "model_fact_context_hit_at_k": round(fact_ctx_hit / n, 4),
        "single_chunk_model_fact_hit_at_k": round(single_chunk_fact_hit / n, 4),
    }


def _count_graph_in_top(plain: list[dict], aug: list[dict], k: int) -> int:
    plain_ids = {str(h.get("id") or h.get("chunk_id") or "") for h in plain[:k]}
    added = 0
    for h in aug[:k]:
        hid = str(h.get("id") or h.get("chunk_id") or "")
        if h.get("graph_evidence") or hid not in plain_ids:
            added += 1
    return added


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-version", default="")
    ap.add_argument("--new-version", default="")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--max-graph-cases", type=int, default=80)
    args = ap.parse_args()

    import psycopg
    dsn = os.environ["DATABASE_URL"]
    with psycopg.connect(dsn) as conn:
        db_active = conn.execute("SELECT index_version FROM rag_index_versions WHERE status='active'").fetchone()[0]
    state_path = Path(os.getenv("TEMP", "/tmp")) / "clean-rag-build.json"
    build_info = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    old_version = args.old_version or db_active
    new_version = args.new_version or build_info.get("version") or ""
    if not old_version or not new_version:
        raise SystemExit("Both --old-version and --new-version are required")
    print(f"Comparing old={old_version} vs new={new_version} at k={args.k}", flush=True)

    from agent import rag_backend as rb
    from agent.graph_supervisor import retrieve_supervised_graph
    from agent.knowledge_graph import (
        PostgresKnowledgeGraph,
        extract_entities,
        merge_evidence,
    )

    # Warm pg store singleton, then memoize query embeddings for speed & fairness.
    _ = rb._get_pg_search_fn()
    store = rb._cache.get("pg_store")
    if store is not None and hasattr(store, "_query_embedding") and not getattr(store, "_qe_memo_wrapped", False):
        orig_qe = store._query_embedding
        qe_cache: dict[str, Any] = {}

        def cached_qe(text, _orig=orig_qe, _cache_d=qe_cache):
            if text not in _cache_d:
                _cache_d[text] = _orig(text)
            return _cache_d[text]

        store._query_embedding = cached_qe  # type: ignore[attr-defined]
        store._qe_memo_wrapped = True  # type: ignore[attr-defined]

    def run_rag_for_version(query: str, version: str, k: int) -> list[dict]:
        os.environ["RAG_INDEX_VERSION_OVERRIDE"] = version
        return list(rb.retrieve_with_backend(query, k, "pgvector"))

    all_eval_rows = [json.loads(l) for l in (ROOT / "eval/retrieval_eval.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    eval_cases = [c for c in all_eval_rows if _kw_list(c)]
    nonrag_cases = [c for c in all_eval_rows if not c.get("rag_expected")]
    phone_cases = [json.loads(l) for l in (ROOT / "eval/phone_catalog_retrieval_eval.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    print(f"retrieval_eval rows={len(all_eval_rows)}: knowledge_keyword_cases={len(eval_cases)}, non_rag_cases={len(nonrag_cases)}", flush=True)

    rag_results: dict[str, Any] = {}
    base_cache: dict[str, list[dict]] = {}
    nonrag_runs_by_ver: dict[str, list[list[dict]]] = {}
    for label, ver in (("old", old_version), ("new", new_version)):
        if "search_cache" in rb._cache and isinstance(rb._cache["search_cache"], dict):
            rb._cache["search_cache"].clear()
        runs_a: list[list[dict]] = []
        t_a = 0.0
        for i, c in enumerate(eval_cases):
            ts = time.perf_counter()
            hits = run_rag_for_version(c["query"], ver, args.k)
            t_a += (time.perf_counter() - ts) * 1000
            runs_a.append(hits)
            base_cache[c["query"]] = hits
            if (i + 1) % 20 == 0:
                print(f"  [{label}] knowledge cases {i+1}/{len(eval_cases)} avg_ms={t_a/(i+1):.0f}", flush=True)
        m_a = {**keyword_metrics(eval_cases, runs_a, args.k), **source_metrics(eval_cases, runs_a, args.k)}
        m_a["avg_latency_ms"] = round(t_a / max(1, len(eval_cases)), 1)

        runs_nonrag = [run_rag_for_version(c["query"], ver, args.k) for c in nonrag_cases]
        nonrag_runs_by_ver[label] = runs_nonrag
        nonrag_zero = sum(1 for r in runs_nonrag if not r) / max(1, len(nonrag_cases))

        runs_b: list[list[dict]] = []
        t_b = 0.0
        for c in phone_cases:
            ts = time.perf_counter()
            hits = run_rag_for_version(c["query"], ver, args.k)
            t_b += (time.perf_counter() - ts) * 1000
            runs_b.append(hits)
            base_cache[c["query"]] = hits
        phone_m = phone_metrics(phone_cases, runs_b, args.k)
        phone_m["avg_latency_ms"] = round(t_b / max(1, len(phone_cases)), 1)
        rag_results[label] = {"version": ver, "knowledge_keyword_cases": m_a,
                              "non_rag_zero_result_rate": round(nonrag_zero, 4), "non_rag_n": len(nonrag_cases),
                              "phone_models_31": phone_m}
        print(f"RAG arm {label} DONE: {m_a} | nonrag_zero={nonrag_zero:.3f} | phone={phone_m}", flush=True)

    os.environ.pop("RAG_INDEX_VERSION_OVERRIDE", None)
    # Keep new version for graph A/B base retriever
    os.environ["RAG_INDEX_VERSION_OVERRIDE"] = new_version

    # Graph 3-arm evaluation on queries that actually have KG seed entities.
    pg_kg = PostgresKnowledgeGraph()
    cand_cases: list[tuple[str, dict]] = []
    for c in phone_cases:
        cand_cases.append(("phone_models_31", c))
    for c in eval_cases:
        if extract_entities(c["query"]):
            cand_cases.append(("retrieval_eval_entity_subset", c))
    cand_cases = cand_cases[: max(len(phone_cases), args.max_graph_cases)]

    g_stats: dict[str, Any] = {
        "phone_models_31": {"plain_runs": [], "legacy_runs": [], "sup_runs": []},
        "retrieval_eval_entity_subset": {"cases": [], "plain_runs": [], "legacy_runs": [], "sup_runs": []},
    }
    legacy_chunks_in_top: list[int] = []
    sup_chunks_in_top: list[int] = []
    sup_extra_hops: list[int] = []
    sup_hops_used: list[int] = []
    stop_reasons: Counter[str] = Counter()
    legacy_ms_list: list[float] = []
    sup_ms_list: list[float] = []

    for idx, (group, case) in enumerate(cand_cases, start=1):
        q = case["query"]
        plain = base_cache.get(q) or run_rag_for_version(q, new_version, args.k)
        base_cache[q] = plain

        t1 = time.perf_counter()
        legacy_g = pg_kg.expand(q, tenant_id="public", max_hops=2, limit=5)
        legacy_aug = merge_evidence(plain, legacy_g, limit=args.k)
        legacy_ms_list.append((time.perf_counter() - t1) * 1000)

        t2 = time.perf_counter()
        sup_g, trace = retrieve_supervised_graph(q, tenant_id="public", limit=3, max_extra_hops=2)
        sup_aug = merge_evidence(plain, sup_g, limit=args.k)
        sup_ms_list.append((time.perf_counter() - t2) * 1000)

        legacy_chunks_in_top.append(_count_graph_in_top(plain, legacy_aug, args.k))
        sup_chunks_in_top.append(_count_graph_in_top(plain, sup_aug, args.k))
        sup_extra_hops.append(int(trace.get("extra_hops_used", 0)))
        sup_hops_used.append(int(trace.get("hops_used", 0)))
        stop_reasons[str(trace.get("stop_reason", ""))] += 1

        if group == "phone_models_31":
            g_stats[group]["plain_runs"].append(plain)
            g_stats[group]["legacy_runs"].append(legacy_aug)
            g_stats[group]["sup_runs"].append(sup_aug)
        else:
            # custom keyword/source metrics handle all subsets cleanly
            g_stats[group]["cases"].append(case)
            g_stats[group]["plain_runs"].append(plain)
            g_stats[group]["legacy_runs"].append(legacy_aug)
            g_stats[group]["sup_runs"].append(sup_aug)
        if idx % 15 == 0:
            print(f"  [graph] {idx}/{len(cand_cases)} processed", flush=True)

    pm = g_stats["phone_models_31"]
    sub = g_stats["retrieval_eval_entity_subset"]
    graph_report = {
        "base_index_version": new_version,
        "cases_total": len(cand_cases),
        "phone_models_31": {
            "plain": phone_metrics(phone_cases, pm["plain_runs"], args.k),
            "legacy_fixed_2hop": phone_metrics(phone_cases, pm["legacy_runs"], args.k),
            "supervised": phone_metrics(phone_cases, pm["sup_runs"], args.k),
        },
        "retrieval_eval_entity_subset": {
            "samples": len(sub["cases"]),
            "plain": {**keyword_metrics(sub["cases"], sub["plain_runs"], args.k), **source_metrics(sub["cases"], sub["plain_runs"], args.k)} if sub["cases"] else {},
            "legacy_fixed_2hop": {**keyword_metrics(sub["cases"], sub["legacy_runs"], args.k), **source_metrics(sub["cases"], sub["legacy_runs"], args.k)} if sub["cases"] else {},
            "supervised": {**keyword_metrics(sub["cases"], sub["sup_runs"], args.k), **source_metrics(sub["cases"], sub["sup_runs"], args.k)} if sub["cases"] else {},
        },
        "noise_and_cost": {
            "avg_graph_chunks_in_top5_legacy": round(sum(legacy_chunks_in_top) / max(1, len(legacy_chunks_in_top)), 3),
            "avg_graph_chunks_in_top5_supervised": round(sum(sup_chunks_in_top) / max(1, len(sup_chunks_in_top)), 3),
            "avg_extra_hops_supervised": round(sum(sup_extra_hops) / max(1, len(sup_extra_hops)), 3),
            "hop1_only_rate": round(sum(1 for x in sup_hops_used if x == 1) / max(1, len(sup_hops_used)), 4),
            "used_2_hops_rate": round(sum(1 for x in sup_hops_used if x == 2) / max(1, len(sup_hops_used)), 4),
            "used_3_hops_rate": round(sum(1 for x in sup_hops_used if x == 3) / max(1, len(sup_hops_used)), 4),
            "avg_graph_expand_latency_ms_legacy": round(sum(legacy_ms_list) / max(1, len(legacy_ms_list)), 1),
            "avg_graph_expand_latency_ms_supervised": round(sum(sup_ms_list) / max(1, len(sup_ms_list)), 1),
            "stop_reasons": dict(stop_reasons),
        },
    }

    os.environ.pop("RAG_INDEX_VERSION_OVERRIDE", None)
    out_dir = ROOT / "eval/reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_name = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = out_dir / f"clean-rag-supervisor-eval-{ts_name}.json"
    out_path.write_text(json.dumps({"rag_index_ab": rag_results, "graph_supervisor_ab": graph_report}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("EVAL_REPORT_PATH=" + str(out_path), flush=True)
    print("SUMMARY_JSON=" + json.dumps({"rag_index_ab": rag_results, "graph_summary": graph_report["retrieval_eval_entity_subset"], "graph_phone": graph_report["phone_models_31"], "noise_and_cost": graph_report["noise_and_cost"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
