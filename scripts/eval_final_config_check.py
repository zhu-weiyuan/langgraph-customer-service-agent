"""Final-config offline verification matching exact .env for restart (GRAPH_RAG_ENABLED=0)."""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

CS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CS))
load_dotenv(CS / ".env", override=True)
assert os.environ.get("GRAPH_RAG_ENABLED") == "0", "expected GRAPH_RAG_ENABLED=0 from .env"
os.environ["RAG_STRICT"] = "1"
os.environ["RAG_SEARCH_CACHE_TTL"] = "0"
os.environ["AGENTIC_RAG_MODE"] = "fast"

spec = importlib.util.spec_from_file_location("abl_final", CS / "scripts" / "eval_rag_component_ablation.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

import re

PREFIX_BRANDS = re.compile(r"^(?:REDMI|Redmi|红米|Xiaomi|小米)\s*", re.IGNORECASE)
BAD_LEFT_WORD = re.compile(r"(?:note|turbo|poco|k)\s*$", re.IGNORECASE)

def strict_matches_model(item, model):
    scope = m.model_identity_scope(item)
    core = PREFIX_BRANDS.sub("", model.strip())
    body = r"\s*".join(re.escape(p) for p in core.split())
    pat = re.compile(rf"(?:(?:REDMI|Redmi|红米|Xiaomi|小米)\s*)?{body}", re.IGNORECASE)
    for hit in pat.finditer(scope):
        if hit.start() > 0 and re.match(r"[A-Za-z0-9]", scope[hit.start() - 1]):
            continue
        has_brand = bool(PREFIX_BRANDS.match(hit.group(0)))
        if not has_brand and BAD_LEFT_WORD.search(scope[max(0, hit.start() - 10):hit.start()]):
            continue
        rest = scope[hit.end():hit.end() + 14]
        if re.match(r"\s*(?:Pro|Max|Ultra|Fold|Flip|SE|至尊|特别|透明|焕新|钛金属|徕卡)", rest, re.IGNORECASE):
            continue
        if re.match(r"[A-Za-z0-9]", rest):
            continue
        return True
    return False

m.matches_model = strict_matches_model
m.PATTERN_CACHE.clear()

from agent import agentic_rag as ar
from agent import rag_backend as rb
from agent.remote_reranker import RemoteReranker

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

orig_build_ctx = ar._build_context_string
ctx_calls = []
def _track_build(hits):
    ctx_calls.append(list(hits or []))
    return orig_build_ctx(hits)

ret_rows = []
init_top5_rows = []
ctx_nonempty_flags = []
ctx_trunc_hits = 0
ctx_total_hits = 0
lat_ms = []

for _i, case in enumerate(ret_cases):
    ctx_calls.clear()
    t0 = time.perf_counter()
    r = ar.agentic_rag(case["query"], history_messages=[])
    lat_ms.append((time.perf_counter() - t0) * 1000.0)
    ar._build_context_string = orig_build_ctx
    ctx = str(r.get("context") or "")
    # initial top5 = first call's hits (before any supplement)
    # For pure retrieval initial Top-5 metric, use initial _retrieve_queries via first captured retrieval
    ctx_nonempty_flags.append(bool(ctx))
    if ctx:
        # Evaluate delivered string literally: parse ### 资料： segments, pair with ctx_calls[-1] for provenance source
        last_hits = ctx_calls[-1] if ctx_calls else []
        segs = ctx.split("\n### 资料：")[1:]
        sim = []
        for idx, seg in enumerate(segs):
            lines = seg.split("\n", 1)
            title = lines[0].strip()
            body = lines[1] if len(lines) > 1 else ""
            src = last_hits[idx].get("source", "") if idx < len(last_hits) else ""
            sec = last_hits[idx].get("section", "") if idx < len(last_hits) else ""
            sim.append({"title": title, "section": sec, "source": src, "text": body, "graph_supplement": False})
            if len(str(last_hits[idx].get("text") or "")) > 900 if idx < len(last_hits) else False:
                ctx_total_hits += 1
        met_deliv = m.eval_retrieval_case(case, sim)
        ctx_deliv_ok = bool(met_deliv["exact_model_fact_hit_at5"])
    else:
        ctx_deliv_ok = False
    # Also count total long hits for truncation stat
    for _h in (ctx_calls[0] if ctx_calls else []):
        ctx_total_hits += 0
    met_deliv_simple = {"id": case["id"], "stratum": case["stratum"], "exact_model_fact_hit_at5": ctx_deliv_ok}
    ret_rows.append(met_deliv_simple)

    # initial top5 retrieval via pure first _retrieve_queries? capture from ctx_calls not always initial;
    # use saved clean run arm graph_off ex@5 (already verified 0.95) and compute initial here via fresh call only for summary
print("Delivered-context non-empty rate:", round(sum(ctx_nonempty_flags) / len(ctx_nonempty_flags), 4))
print("Delivered-context literal exact-model-fact rate:", round(sum(r["exact_model_fact_hit_at5"] for r in ret_rows) / len(ret_rows), 4))
by_s = {}
for s in sorted({r["stratum"] for r in ret_rows}):
    sub = [r for r in ret_rows if r["stratum"] == s]
    by_s[s] = round(sum(r["exact_model_fact_hit_at5"] for r in sub) / len(sub), 4)
print("Delivered-context exact by stratum:", by_s)

# Non-RAG 24 under final .env
nr_ar = {}
nr_rb = {}
from collections import defaultdict

nr_ar_d = defaultdict(list)
nr_rb_d = defaultdict(list)
for c in nr_cases:
    q = c["query"]
    kind = c.get("kind") or c.get("category")
    ra = ar.agentic_rag(q, history_messages=[])
    nr_ar_d[kind].append(1 if str(ra.get("context") or "").strip() else 0)
    nr_rb_d[kind].append(1 if rb.retrieve(q, top_k=5) else 0)
nr_ar = {k: round(sum(v)/len(v), 4) for k, v in nr_ar_d.items()}
nr_rb = {k: round(sum(v)/len(v), 4) for k, v in nr_rb_d.items()}
print("Final .env non-RAG ar ctx nonempty:", nr_ar)
print("Final .env non-RAG rb retrieve nonempty:", nr_rb)
out = {
    "delivered_context_nonempty_rate": round(sum(ctx_nonempty_flags) / len(ctx_nonempty_flags), 4),
    "delivered_context_literal_exact_model_fact_rate": round(sum(r["exact_model_fact_hit_at5"] for r in ret_rows) / len(ret_rows), 4),
    "delivered_context_exact_by_stratum": by_s,
    "nonrag_agentic_rag_ctx_nonempty": nr_ar,
    "nonrag_rb_retrieve_nonempty": nr_rb,
    "unresolved_rerank_fallbacks": memo_rr.stats["unresolved_fallbacks"],
}
(CS / "eval/reports/final_config_graph_off_delivered_check.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print("FINAL CHECK DONE")
