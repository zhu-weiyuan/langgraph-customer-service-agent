"""Post-fix full real-pipeline verification on 120 retrieval + 24 non-RAG (clean sampling).

Runs production `agentic_rag` (fast mode) on modified code with RAG_STRICT=1.
Reports BOTH:
- retrieved initial Top-5 exact@5 (pure retrieval quality)
- delivered context exact-model-fact hit rate (what the LLM actually receives)
Uses memoized cross-encoder scores (misses call real SiliconFlow with retry and
verify provider == 'siliconflow'; unresolved_fallbacks must be 0).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv

CS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CS))
load_dotenv(CS / ".env", override=True)
os.environ["RAG_STRICT"] = "1"
os.environ["RAG_SEARCH_CACHE_TTL"] = "0"
os.environ["AGENTIC_RAG_MODE"] = "fast"

spec = importlib.util.spec_from_file_location("abl_postfix", CS / "scripts" / "eval_rag_component_ablation.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

PREFIX_BRANDS = re.compile(r"^(?:REDMI|Redmi|红米|Xiaomi|小米)\s*", re.IGNORECASE)
BAD_LEFT_WORD = re.compile(r"(?:note|turbo|poco|k)\s*$", re.IGNORECASE)


def strict_matches_model(item: dict, model: str) -> bool:
    scope = m.model_identity_scope(item)
    core = PREFIX_BRANDS.sub("", model.strip())
    parts = [re.escape(p) for p in core.split()]
    body = r"\s*".join(parts)
    pat = re.compile(rf"(?:(?:REDMI|Redmi|红米|Xiaomi|小米)\s*)?{body}", re.IGNORECASE)
    for hit in pat.finditer(scope):
        end = hit.end()
        if hit.start() > 0 and re.match(r"[A-Za-z0-9]", scope[hit.start() - 1]):
            continue
        has_brand = bool(PREFIX_BRANDS.match(hit.group(0)))
        if not has_brand and BAD_LEFT_WORD.search(scope[max(0, hit.start() - 10):hit.start()]):
            continue
        rest = scope[end:end + 14]
        if re.match(r"\s*(?:Pro|Max|Ultra|Fold|Flip|SE|至尊|特别|透明|焕新|钛金属|徕卡)", rest, re.IGNORECASE):
            continue
        if re.match(r"[A-Za-z0-9]", rest):
            continue
        return True
    return False


m.matches_model = strict_matches_model
m.PATTERN_CACHE.clear()

from agent import agentic_rag as ar  # noqa: E402
from agent import rag_backend as rb  # noqa: E402
from agent.remote_reranker import RemoteReranker  # noqa: E402

ret_cases = [json.loads(l) for l in (CS / "eval/rag_audit_retrieval_v1.jsonl").open(encoding="utf-8") if l.strip()]
nr_cases = [json.loads(l) for l in (CS / "eval/rag_audit_nonrag_v1.jsonl").open(encoding="utf-8") if l.strip()]

memo_rr = m.MemoRemoteReranker()
rb._get_pg_search_fn()
orig_remote_rr_rerank = RemoteReranker.rerank


def _memo_class_rerank(self, query, pool, top_n=10, *args, **kwargs):
    if top_n is None:
        top_n = len(pool)
    RemoteReranker.rerank = orig_remote_rr_rerank
    try:
        full_ranked = memo_rr.rerank(query, pool, top_n=len(pool), use_memo=True)
    finally:
        RemoteReranker.rerank = _memo_class_rerank
    return full_ranked[:top_n]


RemoteReranker.rerank = _memo_class_rerank

captured = {"first_top5": [], "ctx_arg_hits": []}
orig_retrieve_queries = ar._retrieve_queries
orig_build_ctx = ar._build_context_string


def _tracking_retrieve_queries(*args, **kwargs):
    ret = orig_retrieve_queries(*args, **kwargs)
    if not captured["first_top5"]:
        captured["first_top5"] = list(ret or [])
    return ret


def _tracking_build_ctx(hits):
    captured["ctx_arg_hits"] = list(hits or [])
    return orig_build_ctx(hits)


ar._retrieve_queries = _tracking_retrieve_queries
ar._build_context_string = _tracking_build_ctx

# Pre-fix saved prod_full Top-5 baseline recomputed under exact same matcher & metric fn
v1 = json.loads((CS / "eval/reports/rag_component_ablation_accuracy_latest.json").read_text(encoding="utf-8"))
v1_top5 = v1["arms"]["prod_full"]["prod_top5"]
base_rows = []
for c in ret_cases:
    hobj = v1_top5.get(c["id"])
    hits = hobj.get("hits", []) if isinstance(hobj, dict) else (hobj or [])
    met = m.eval_retrieval_case(c, hits)
    met["id"] = c["id"]
    met["stratum"] = c["stratum"]
    base_rows.append(met)
baseline_v1_same_matcher = m.summarize_retrieval(base_rows)
print("BASELINE V1 prod_full under same matcher: ex@1=", baseline_v1_same_matcher["exact_model_fact_hit_at1"],
      "ex@5=", baseline_v1_same_matcher["exact_model_fact_hit_at5"], flush=True)


def delivered_ctx_hit(case: dict, ctx: str) -> bool:
    if not ctx:
        return False
    ctx_item = {"title": "", "section": "", "source": "", "text": ctx, "graph_supplement": False}
    return bool(m.eval_retrieval_case(case, [ctx_item])["exact_model_fact_hit_at5"])


STAMP = time.strftime("%Y%m%d-%H%M%S")
OUT_PATH = CS / "eval" / "reports" / f"postfix_rag_verification_clean_{STAMP}.json"
report = {
    "started_at": STAMP,
    "strict_vector_mode": True,
    "baseline_v1_prod_full_same_matcher": baseline_v1_same_matcher,
    "arms": {},
}


def save_report():
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


save_report()

arms = [
    ("graph_off", {"GRAPH_RAG_ENABLED": "0", "GRAPH_SUPERVISOR_ENABLED": "1"}),
    ("graph_on_supervisor", {"GRAPH_RAG_ENABLED": "1", "GRAPH_SUPERVISOR_ENABLED": "1"}),
    ("graph_on_fixed2hop", {"GRAPH_RAG_ENABLED": "1", "GRAPH_SUPERVISOR_ENABLED": "0"}),
]

for arm_name, cfg in arms:
    t_arm = time.perf_counter()
    os.environ.update(cfg)
    memo_rr.stats["unresolved_fallbacks"] = 0
    memo_rr.stats["api_calls"] = 0

    ret_rows = []
    sufficient_flags = []
    delivered_hit_flags = []
    delivered_ctx_lens = []
    graph_supp_in_top5 = []
    graph_used_flags = []
    graph_hit_counts = []
    cold_turn_ms = []  # turns that had 0 API call skip not distinguished; store raw wall for reference

    for i, case in enumerate(ret_cases):
        captured["first_top5"] = []
        captured["ctx_arg_hits"] = []
        t0 = time.perf_counter()
        r = ar.agentic_rag(case["query"], history_messages=[])
        wall_ms = (time.perf_counter() - t0) * 1000.0
        init_hits = captured["first_top5"] or captured["ctx_arg_hits"]
        met = m.eval_retrieval_case(case, init_hits)
        met["id"] = case["id"]
        met["stratum"] = case["stratum"]
        ret_rows.append(met)
        sufficient_flags.append(bool(r.get("sufficient")))
        ctx = str(r.get("context") or "")
        delivered_ctx_lens.append(len(ctx))
        delivered_hit_flags.append(delivered_ctx_hit(case, ctx))
        graph_supp_in_top5.append(sum(1 for h in init_hits if h.get("graph_supplement")))
        graph_used_flags.append(bool(r.get("graph_used")))
        graph_hit_counts.append(int(r.get("graph_hits") or 0))
        cold_turn_ms.append(wall_ms)
        if (i + 1) % 40 == 0:
            print(f"[{arm_name}] {i+1}/120 done ({time.perf_counter()-t_arm:.1f}s)", flush=True)

    summ = m.summarize_retrieval(ret_rows)
    summ["sufficient_rate"] = round(sum(sufficient_flags) / len(sufficient_flags), 4)
    summ["delivered_ctx_exact_model_fact_rate"] = round(sum(delivered_hit_flags) / len(delivered_hit_flags), 4)
    summ["avg_delivered_context_chars"] = round(statistics.mean(delivered_ctx_lens), 1)
    summ["turns_with_graph_supplement_in_top5"] = sum(1 for c in graph_supp_in_top5 if c > 0)
    summ["total_graph_supplement_in_top5"] = sum(graph_supp_in_top5)
    summ["graph_used_rate"] = round(sum(1 for x in graph_used_flags if x) / len(graph_used_flags), 4)
    summ["avg_graph_hits_raw"] = round(statistics.mean(graph_hit_counts), 2)
    summ["rerank_api_calls"] = memo_rr.stats["api_calls"]
    summ["rerank_unresolved_fallbacks"] = memo_rr.stats["unresolved_fallbacks"]
    summ["note_on_wall"] = "memo/LRU cache shared across arms; wall not a clean cross-arm latency comparison"

    # Non-RAG 24 (fresh retrieval cache cleared; memo_rr still exact score cache)
    rb._cache["search_cache"].clear()
    nr_ar_by_kind = defaultdict(list)
    nr_rb_by_kind = defaultdict(list)
    nr_details = []
    for c in nr_cases:
        q = c["query"]
        kind = c.get("kind") or c.get("category")
        ra = ar.agentic_rag(q, history_messages=[])
        nr_ctx_nonempty = bool(str(ra.get("context") or "").strip())
        nr_ar_by_kind[kind].append(1 if nr_ctx_nonempty else 0)
        rb_hits = rb.retrieve(q, top_k=5)
        nr_rb_by_kind[kind].append(1 if rb_hits else 0)
        nr_details.append({
            "id": c.get("id"), "kind": kind, "query": q,
            "agentic_rag_ctx_nonempty": nr_ctx_nonempty,
            "rb_retrieve_nonempty": bool(rb_hits),
            "rb_hit_count": len(rb_hits or []),
        })
    nr_ar_summary = {k: round(sum(v) / len(v), 4) for k, v in nr_ar_by_kind.items()}
    nr_rb_summary = {k: round(sum(v) / len(v), 4) for k, v in nr_rb_by_kind.items()}

    report["arms"][arm_name] = {
        "initial_top5_retrieval_metrics": summ,
        "nonrag_agentic_rag_context_nonempty_rate_by_kind": nr_ar_summary,
        "nonrag_rb_retrieve_nonempty_rate_by_kind": nr_rb_summary,
        "nonrag_details": nr_details,
        "elapsed_s": round(time.perf_counter() - t_arm, 1),
    }
    save_report()
    try:
        memo_rr._save_memo_locked()
    except Exception as exc:
        print("warn: save memo failed", exc, flush=True)

    print(f"=== ARM {arm_name} DONE in {report['arms'][arm_name]['elapsed_s']}s ===", flush=True)
    print(f"  Top5 ex@1={summ['exact_model_fact_hit_at1']} ex@5={summ['exact_model_fact_hit_at5']} | sufficient={summ['sufficient_rate']} | delivered_ctx_exact={summ['delivered_ctx_exact_model_fact_rate']} | ctx_chars={summ['avg_delivered_context_chars']}", flush=True)
    print(f"  by_stratum Top5 ex@5={ {s: v['exact_model_fact_hit_at5'] for s, v in summ['by_stratum'].items()} }", flush=True)
    print(f"  graph_used_rate={summ['graph_used_rate']} turns_with_graph_in_top5={summ['turns_with_graph_supplement_in_top5']} graph_supp_total={summ['total_graph_supplement_in_top5']}", flush=True)
    print(f"  nonrag ar_ctx_nonempty={nr_ar_summary} rb_nonempty={nr_rb_summary}", flush=True)
    print(f"  memo_miss_api_calls={summ['rerank_api_calls']} unresolved_fallbacks={summ['rerank_unresolved_fallbacks']}", flush=True)

print("ALL ARMS COMPLETE ->", OUT_PATH, flush=True)
