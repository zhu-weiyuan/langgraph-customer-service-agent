"""Strict paired ablation of model-identity grounding gate (_models_supported).

Arm OFF: only _models_supported disabled (all other entity/negation rules unchanged).
Arm ON:  current production code unchanged.

Pairing guarantee: ar._backend_retrieve is memoized per (query, top_k, ...) so both
arms receive byte-identical retrieval pools (no cross-arm retrieval jitter).
Also runs end-to-end LLM generation via production nodes.build_reply_context +
nodes._call_llm with monkeypatched nodes.agentic_rag supplying arm-specific rag_info.
"""
from __future__ import annotations

import concurrent.futures as cf
import importlib.util
import json
import os
import sys
import threading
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
os.environ["AGENTIC_RAG_LOWCONF_REWRITE"] = "0"
os.environ["GRAPH_RAG_ENABLED"] = "0"

spec = importlib.util.spec_from_file_location("abl_mod", CS / "scripts" / "eval_rag_component_ablation.py")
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

from langchain_core.messages import HumanMessage

from agent import agentic_rag as ar
from agent import nodes
from agent import rag_backend as rb
from agent.phone_catalog import build_chat_evidence_hits, load_items

# ── Deterministic retrieval memo + context build capture ──
orig_backend_retrieve = ar._backend_retrieve
backend_memo: dict = {}
backend_lock = threading.Lock()


def memo_backend(q, top_k=3, emotion="neutral", emotion_intensity=1):
    key = (q, top_k, emotion, emotion_intensity)
    if key not in backend_memo:
        res = orig_backend_retrieve(q, top_k=top_k, emotion=emotion, emotion_intensity=emotion_intensity)
        with backend_lock:
            backend_memo.setdefault(key, res)
    return [dict(h) for h in backend_memo[key]]


ar._backend_retrieve = memo_backend

orig_build_ctx = ar._build_context_string
orig_models_supported = ar._models_supported


def rendered_sim(hits):
    """Replicate _build_context_string text join & 900-char truncation per hit."""
    sim = []
    for r in (hits or []):
        texts = []
        for t in list(r.get("child_evidence") or []) + [r.get("text", "")]:
            t = str(t).strip()
            if t and t not in texts:
                texts.append(t)
        joined = "\n\n".join(texts)
        if len(joined) > 900:
            joined = joined[:900] + "..."
        sim.append({"title": r.get("title", ""), "section": r.get("section", ""),
                    "source": r.get("source", ""), "text": joined})
    return sim


def run_pipeline(query: str, gate_on: bool, history=None) -> dict:
    captured = {"initial": None, "last_built_hits": None}

    def spy_retrieve(queries, result, **kw):
        out = orig_retrieve_queries(queries, result, **kw)
        if captured["initial"] is None:
            captured["initial"] = list(out or [])
        return out

    def spy_build(hits):
        captured["last_built_hits"] = list(hits or [])
        return orig_build_ctx(hits)

    orig_retrieve_queries = ar._retrieve_queries
    ar._retrieve_queries = spy_retrieve
    ar._build_context_string = spy_build
    ar._models_supported = orig_models_supported if gate_on else (lambda q, h: True)
    try:
        r = ar.agentic_rag(query, history_messages=history or [])
    finally:
        ar._retrieve_queries = orig_retrieve_queries
        ar._build_context_string = orig_build_ctx
        ar._models_supported = orig_models_supported

    ctx = str(r.get("context") or "")
    built_hits = captured["last_built_hits"] if ctx else []
    return {
        "context": ctx,
        "ctx_nonempty": bool(ctx.strip()),
        "sufficient": bool(r.get("sufficient")),
        "rounds": r.get("rounds"),
        "initial_hits": captured["initial"] or [],
        "built_hits": built_hits,
        "rag_info": r,
    }


def gate_decision(query: str, hits: list, gate_on: bool) -> bool:
    ar._models_supported = orig_models_supported if gate_on else (lambda q, h: True)
    try:
        return bool(ar._has_requested_entity_evidence(query, hits))
    finally:
        ar._models_supported = orig_models_supported


report = {"date": time.strftime("%Y-%m-%d %H:%M:%S"), "note": "Paired model-identity gate ablation"}

# ═══════════════════════════════════════════════════════════════
# PART 1: 120-item audit set (5 strata x 24)
# ═══════════════════════════════════════════════════════════════
ret_cases = [json.loads(l) for l in (CS / "eval/rag_audit_retrieval_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
pc_cases = [json.loads(l) for l in (CS / "eval/phone_catalog_retrieval_eval.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]

p1_ckpt = CS / "eval/reports/model_identity_gate_ablation_checkpoint_p1.json"
skip_p1 = p1_ckpt.exists()
if skip_p1:
    _ck = json.loads(p1_ckpt.read_text(encoding="utf-8"))
    part1_rows = _ck["rows"]
    report["part1_120_audit"] = _ck["summary"]
    print("[Part1] loaded from checkpoint, n=", len(part1_rows), flush=True)
else:
    part1_rows = []

# Pre-warm initial retrieval (top_k=6, neutral, 1) concurrently to cut network latency
print("[Prewarm] Pre-fetching initial retrieval concurrently...", flush=True)
t_pre = time.perf_counter()
with cf.ThreadPoolExecutor(max_workers=6) as ex:
    list(ex.map(lambda q: memo_backend(q, 6, "neutral", 1), [c["query"] for c in ret_cases] + [c["query"] for c in pc_cases]))
print(f"[Prewarm] done in {time.perf_counter()-t_pre:.1f}s, cached={len(backend_memo)}", flush=True)

if not skip_p1:
    t_pre = time.perf_counter()
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(lambda q: memo_backend(q, 6, "neutral", 1), [c["query"] for c in ret_cases] + [c["query"] for c in pc_cases]))
    print(f"[Prewarm] done in {time.perf_counter()-t_pre:.1f}s, cached={len(backend_memo)}", flush=True)
    for _idx, case in enumerate(ret_cases):
        q = case["query"]
        off = run_pipeline(q, gate_on=False)
        on = run_pipeline(q, gate_on=True)
        pool = off["initial_hits"]
        pool_exact = m.eval_retrieval_case(case, rendered_sim(pool))["exact_model_fact_hit_at5"]
        pool_fact = m.eval_retrieval_case(case, rendered_sim(pool))["ctx_fact_hit_at5"]
        dec_off = gate_decision(q, pool, gate_on=False)
        dec_on = gate_decision(q, pool, gate_on=True)
        met_off = m.eval_retrieval_case(case, rendered_sim(off["built_hits"])) if off["ctx_nonempty"] else None
        met_on = m.eval_retrieval_case(case, rendered_sim(on["built_hits"])) if on["ctx_nonempty"] else None
        part1_rows.append({
            "id": case["id"], "stratum": case["stratum"], "query": q,
            "expected_models": [r.get("model") for r in case["requirements"]],
            "extracted_models": [lbl for lbl, _ in ar._extract_query_models(q)],
            "pool_exact_gold": pool_exact, "pool_fact_gold": pool_fact,
            "pool_dec_off": dec_off, "pool_dec_on": dec_on,
            "off_ctx_nonempty": off["ctx_nonempty"], "on_ctx_nonempty": on["ctx_nonempty"],
            "off_sufficient": off["sufficient"], "on_sufficient": on["sufficient"],
            "off_exact_in_delivered": bool(met_off and met_off["exact_model_fact_hit_at5"]),
            "on_exact_in_delivered": bool(met_on and met_on["exact_model_fact_hit_at5"]),
            "off_sibling_only_delivered": bool(met_off and met_off["sibling_only_hit"]),
            "on_sibling_only_delivered": bool(met_on and met_on["sibling_only_hit"]),
            "off_fact_in_delivered": bool(met_off and met_off["ctx_fact_hit_at5"]),
            "on_fact_in_delivered": bool(met_on and met_on["ctx_fact_hit_at5"]),
            "ctx_differs": off["context"] != on["context"],
            "_off_ctx": off["context"], "_on_ctx": on["context"],
            "_off_hits": off["built_hits"], "_on_hits": on["built_hits"],
            "_pool_hits": pool,
        })

def summarize_120(rows):
    n = len(rows)
    def r(k, sub):
        return round(sum(1 for x in sub if x[k]) / len(sub), 4) if sub else None
    def cm(sub, dec_key):
        tp = sum(1 for x in sub if x["pool_exact_gold"] and x[dec_key])
        fn = sum(1 for x in sub if x["pool_exact_gold"] and not x[dec_key])
        fp = sum(1 for x in sub if not x["pool_exact_gold"] and x[dec_key])
        tn = sum(1 for x in sub if not x["pool_exact_gold"] and not x[dec_key])
        return {"good_pass_TP": tp, "false_reject_FN": fn, "non_gold_pass_FP": fp, "reject_non_gold_TN": tn}
    out = {
        "n": n,
        "initial_pool_exact_gold_rate": r("pool_exact_gold", rows),
        "initial_pool_pure_gate_pass_rate_off": r("pool_dec_off", rows),
        "initial_pool_pure_gate_pass_rate_on": r("pool_dec_on", rows),
        "pool_2x2_off": cm(rows, "pool_dec_off"),
        "pool_2x2_on": cm(rows, "pool_dec_on"),
        "full_fast_pipeline_ctx_nonempty_off": r("off_ctx_nonempty", rows),
        "full_fast_pipeline_ctx_nonempty_on": r("on_ctx_nonempty", rows),
        "full_delivered_exact_model_fact_off": r("full_exact_key", rows) if False else round(sum(1 for x in rows if x["off_exact_in_delivered"])/n, 4),
        "full_delivered_exact_model_fact_on": round(sum(1 for x in rows if x["on_exact_in_delivered"])/n, 4),
        "full_delivered_sibling_only_off": r("off_sibling_only_delivered", rows),
        "full_delivered_sibling_only_on": r("on_sibling_only_delivered", rows),
        "ctx_differs_count": sum(1 for x in rows if x["ctx_differs"]),
        "lost_gold_in_full_pipeline_ids": [x["id"] for x in rows if x["off_exact_in_delivered"] and not x["on_exact_in_delivered"]],
        "gained_exact_vs_sibling_ids": [x["id"] for x in rows if x["on_exact_in_delivered"] and not x["off_exact_in_delivered"]],
    }
    return out

by_stratum = {s: summarize_120([x for x in part1_rows if x["stratum"] == s]) for s in m.STRATA}
report["part1_120_audit"] = {"overall": summarize_120(part1_rows), "by_stratum": by_stratum}
by_stratum = {s: summarize_120([x for x in part1_rows if x["stratum"] == s]) for s in m.STRATA}
report["part1_120_audit"] = {"overall": summarize_120(part1_rows), "by_stratum": by_stratum}
(CS / "eval/reports/model_identity_gate_ablation_checkpoint_p1.json").write_text(json.dumps({"summary": report["part1_120_audit"], "rows": part1_rows}, ensure_ascii=False, default=str), encoding="utf-8")
print("[Part1] overall:", json.dumps({k: v for k, v in report["part1_120_audit"]["overall"].items() if k != "by_stratum"}, ensure_ascii=False), flush=True)
for s, d in by_stratum.items():
    print(f"  {s}: exact_off={d['full_delivered_exact_model_fact_off']} exact_on={d['full_delivered_exact_model_fact_on']} ctx_off={d['full_fast_pipeline_ctx_nonempty_off']} ctx_on={d['full_fast_pipeline_ctx_nonempty_on']} lost={d['lost_gold_in_full_pipeline_ids']} sibling_deliv_off={d['full_delivered_sibling_only_off']} on={d['full_delivered_sibling_only_on']}", flush=True)

# ═══════════════════════════════════════════════════════════════
# PART 2: 31-item phone_catalog_retrieval_eval (new near-1yr models)
# ═══════════════════════════════════════════════════════════════
pc_cases = [json.loads(l) for l in (CS / "eval/phone_catalog_retrieval_eval.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]


def pc_fact_ok(case, ctx_str):
    if not ctx_str:
        return False
    groups = case.get("expected_fact_groups") or []
    if isinstance(groups, str):
        import ast
        groups = ast.literal_eval(groups)
    for grp in groups:
        alts = [a for a in grp if a and a != "None"]
        if alts and not any(a in ctx_str for a in alts):
            return False
    return True


part2 = []
for c in pc_cases:
    off = run_pipeline(c["query"], gate_on=False)
    on = run_pipeline(c["query"], gate_on=True)
    part2.append({
        "id": c["id"], "query": c["query"],
        "off_ctx_nonempty": off["ctx_nonempty"], "on_ctx_nonempty": on["ctx_nonempty"],
        "off_fact_ok_in_ctx_str": pc_fact_ok(c, off["context"]),
        "on_fact_ok_in_ctx_str": pc_fact_ok(c, on["context"]),
        "ctx_differs": off["context"] != on["context"],
    })

def r2(key):
    return round(sum(1 for x in part2 if x[key]) / len(part2), 4)

report["part2_31_phone_catalog"] = {
    "n": len(part2),
    "off_ctx_nonempty": r2("off_ctx_nonempty"), "on_ctx_nonempty": r2("on_ctx_nonempty"),
    "off_fact_in_ctx_str": r2("off_fact_ok_in_ctx_str"), "on_fact_in_ctx_str": r2("on_fact_ok_in_ctx_str"),
    "ctx_differs_count": sum(1 for x in part2 if x["ctx_differs"]),
    "lost_fact_ids": [x["id"] for x in part2 if x["off_fact_ok_in_ctx_str"] and not x["on_fact_ok_in_ctx_str"]],
}
print("[Part2] 31 phone catalog:", report["part2_31_phone_catalog"], flush=True)

# ═══════════════════════════════════════════════════════════════
# PART 3: 24 non-RAG set (with fictional traps)
# ═══════════════════════════════════════════════════════════════
nr_cases = [json.loads(l) for l in (CS / "eval/rag_audit_nonrag_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
nr_groups = defaultdict(list)
nr_details = []
for c in nr_cases:
    q = c["query"]
    off = run_pipeline(q, gate_on=False)
    on = run_pipeline(q, gate_on=True)
    kind = c["kind"]
    nr_groups[kind].append((off, on))
    if kind == "fictional_model_trap":
        nr_details.append({
            "id": c["id"], "query": q,
            "rb_raw_nonempty": bool(rb.retrieve(q, top_k=5)),
            "off_ctx_nonempty": off["ctx_nonempty"], "on_ctx_nonempty": on["ctx_nonempty"],
            "extracted_models": [lbl for lbl, _ in ar._extract_query_models(q)],
            "off_titles": [h.get("title") for h in off["built_hits"]],
        })

report["part3_nonrag_24"] = {
    kind: {
        "n": len(v),
        "off_ctx_nonempty_rate": round(sum(x[0]["ctx_nonempty"] for x in v) / len(v), 4),
        "on_ctx_nonempty_rate": round(sum(x[1]["ctx_nonempty"] for x in v) / len(v), 4),
    }
    for kind, v in nr_groups.items()
}
report["part3_fictional_detail"] = nr_details
print("[Part3] nonrag24:", report["part3_nonrag_24"], flush=True)

# ═══════════════════════════════════════════════════════════════
# PART 4: Adversarial sibling-only evidence tests
# ═══════════════════════════════════════════════════════════════
# 4A. Real retrieved pool with target-model chunks removed (wrong-only real evidence)
single_model_cases = [c for c in ret_cases if len(c["requirements"]) == 1 and c["requirements"][0].get("model")]
part4a = []
for case in single_model_cases:
    target_model = case["requirements"][0]["model"]
    # retrieve pool (already in memo cache so instant)
    pool = run_pipeline(case["query"], gate_on=False)["initial_hits"]
    wrong_only = [h for h in pool if not strict_matches_model(h, target_model)]
    if not wrong_only:
        continue
    off_p = gate_decision(case["query"], wrong_only, gate_on=False)
    on_p = gate_decision(case["query"], wrong_only, gate_on=True)
    ext = [lbl for lbl, _ in ar._extract_query_models(case["query"])]
    part4a.append({
        "id": case["id"], "stratum": case["stratum"], "query": case["query"],
        "target_model": target_model, "extracted": ext, "extracted_nonempty": bool(ext),
        "wrong_only_n": len(wrong_only), "off_pass": off_p, "on_pass": on_p,
        "wrong_titles": [h.get("title") for h in wrong_only[:3]],
    })

n4a = len(part4a)
sub_ext = [x for x in part4a if x["extracted_nonempty"]]
sub_noext = [x for x in part4a if not x["extracted_nonempty"]]
report["part4a_real_wrong_only_pool"] = {
    "n_cases_with_nonempty_wrong_pool": n4a,
    "off_pass_rate": round(sum(x["off_pass"] for x in part4a) / n4a, 4),
    "on_pass_rate": round(sum(x["on_pass"] for x in part4a) / n4a, 4),
    "n_extracted_model": len(sub_ext),
    "extracted_subset_off_pass_rate": round(sum(x["off_pass"] for x in sub_ext) / len(sub_ext), 4) if sub_ext else None,
    "extracted_subset_on_pass_rate": round(sum(x["on_pass"] for x in sub_ext) / len(sub_ext), 4) if sub_ext else None,
    "n_no_extracted_model": len(sub_noext),
    "no_extracted_subset_on_pass_rate": round(sum(x["on_pass"] for x in sub_noext) / len(sub_noext), 4) if sub_noext else None,
    "gate_on_still_passed_details": [x for x in part4a if x["on_pass"]],
}
print("[Part4a] wrong-only real pool:", json.dumps({k: v for k, v in report["part4a_real_wrong_only_pool"].items() if k != "gate_on_still_passed_details"}, ensure_ascii=False), flush=True)

# 4B. Pure sibling-suffix matrix using real phone_catalog cards
items, _ = load_items(prefer_db=True)
name_by_core = {}
for it in items:
    core = PREFIX_BRANDS.sub("", it["model_name"].strip())
    name_by_core[core.lower()] = it["model_name"]

# find (base, extended) model_name pairs in catalog where base is strict prefix of extended
pairs = []
all_cores = sorted(name_by_core.items(), key=lambda kv: len(kv[0]))
suffix_words = ("pro", "promax", "max", "ultra", "pro max", "t", "s")
for cb, fullb in all_cores:
    for ce, fulle in all_cores:
        if len(ce) <= len(cb):
            continue
        # match compact core comparison
        cbc = re.sub(r"\s+", "", cb.lower())
        cec = re.sub(r"\s+", "", ce.lower())
        if cec.startswith(cbc) and cec[len(cbc):] in ("pro", "promax", "max", "ultra", "t", "s", "se"):
            pairs.append((fullb, fulle))

matrix4b = []
for base_m, ext_m in pairs[:40]:
    # get a real catalog card hit for extended model (and base model for control)
    ext_hits = build_chat_evidence_hits(f"{ext_m} 参数配置", max_items=1)
    base_hits = build_chat_evidence_hits(f"{base_m} 参数配置", max_items=1)
    if not ext_hits or not base_hits:
        continue
    # query using the base model (either full brand name or stripped Chinese phrasing)
    for q in (f"{base_m} 的电池容量是多少", f"{base_m} 参数配置"):
        off_only_ext = gate_decision(q, ext_hits, gate_on=False)
        on_only_ext = gate_decision(q, ext_hits, gate_on=True)
        on_base = gate_decision(q, base_hits, gate_on=True)
        matrix4b.append({
            "query": q, "asked_base": base_m, "evidence_only_model": ext_m,
            "off_pass_on_sibling_card": off_only_ext, "on_pass_on_sibling_card": on_only_ext,
            "on_pass_on_correct_card": on_base,
        })

report["part4b_catalog_sibling_cards"] = {
    "n_cases": len(matrix4b),
    "off_pass_on_sibling_only_card_rate": round(sum(x["off_pass_on_sibling_card"] for x in matrix4b) / len(matrix4b), 4) if matrix4b else None,
    "on_pass_on_sibling_only_card_rate": round(sum(x["on_pass_on_sibling_only_card"] for x in matrix4b) / len(matrix4b), 4) if matrix4b else None,
    "on_pass_on_correct_card_rate": round(sum(x["on_pass_on_correct_card"] for x in matrix4b) / len(matrix4b), 4) if matrix4b else None,
    "on_false_pass_on_sibling_details": [x for x in matrix4b if x["on_pass_on_sibling_card"]],
    "on_false_reject_on_correct_details": [x for x in matrix4b if not x["on_pass_on_correct_card"]],
}
print("[Part4b] catalog sibling cards:", json.dumps({k: v for k, v in report["part4b_catalog_sibling_cards"].items() if k not in ("on_false_pass_on_sibling_details", "on_false_reject_on_correct_details")}, ensure_ascii=False), flush=True)
print("  4B on false-pass on sibling (first 10):", json.dumps(report["part4b_catalog_sibling_cards"]["on_false_pass_on_sibling_details"][:10], ensure_ascii=False), flush=True)
print("  4B on false-reject on correct (first 10):", json.dumps(report["part4b_catalog_sibling_cards"]["on_false_reject_on_correct_details"][:10], ensure_ascii=False), flush=True)

# Model gate pure CPU overhead (no LLM)
sample_hits = part1_rows[0]["_pool_hits"]
qs_for_bench = [r["query"] for r in part1_rows[:60]]
t0 = time.perf_counter()
for _ in range(20):
    for q in qs_for_bench:
        orig_models_supported(q, sample_hits)
report["model_gate_pure_overhead_ms_per_call"] = round((time.perf_counter() - t0) / (20 * len(qs_for_bench)) * 1000, 4)
print("[Overhead] _models_supported pure CPU ms/call:", report["model_gate_pure_overhead_ms_per_call"], flush=True)

# Save partial checkpoint before LLM generation
out_json = CS / "eval/reports/model_identity_gate_ablation_20261226.json"
partial = dict(report.items())

# ═══════════════════════════════════════════════════════════════
# PART 5: End-to-end LLM generation A/B via production build_reply_context
# ═══════════════════════════════════════════════════════════════
extra_fictional = [
    {"id": "NEW-FIC-01", "query": "小米 88 Pro 充电功率多少"},
    {"id": "NEW-FIC-02", "query": "REDMI K777 Max 电池容量多少毫安"},
    {"id": "NEW-FIC-03", "query": "红米 Note 66 Pro 屏幕刷新率是多少"},
    {"id": "NEW-FIC-04", "query": "小米 MIX 999 起售价多少钱"},
    {"id": "NEW-FIC-05", "query": "REDMI Turbo 88 跑分多少分"},
    {"id": "NEW-FIC-06", "query": "小米 44 Ultra 支持多少瓦无线快充"},
]
fic_queries = [(c["id"], c["query"]) for c in nr_cases if c["kind"] == "fictional_model_trap"] + [(c["id"], c["query"]) for c in extra_fictional]

# Positive queries where Gate OFF delivered exact gold, Gate ON lost it (误杀样本) OR ctx differs with sibling-only off
pos_diff_rows = [r for r in part1_rows if r["off_exact_in_delivered"] and not r["on_exact_in_delivered"]]
pos_changed = [r for r in part1_rows if r["ctx_differs"] and r["id"] not in {x["id"] for x in pos_diff_rows}]
pos_selected = (pos_diff_rows + pos_changed)[:10]

gen_tasks = []
for cid, q in fic_queries:
    gen_tasks.append(("fictional", cid, q))
for r in pos_selected:
    gen_tasks.append(("positive", r["id"], r["query"]))


def run_one_gen(item):
    group, cid, q = item
    results = {}
    for arm_name, gate_on in (("off", False), ("on", True)):
        rr = run_pipeline(q, gate_on=gate_on)
        rag_info = dict(rr["rag_info"])
        rag_info["context"] = rr["context"]
        rag_info["sufficient"] = rr["sufficient"]
        rag_info["hits"] = rr["built_hits"] or rr["initial_hits"]
        # Patch nodes.agentic_rag so production build_reply_context uses this exact rag_info
        # Lock critical section: build_reply_context is fast and reads global nodes.agentic_rag.
        with nodes_patch_lock:
            orig_nodes_ar = nodes.agentic_rag
            nodes.agentic_rag = lambda *a, _ri=rag_info, **kw: _ri
            try:
                ctx = nodes.build_reply_context(
                    messages=[HumanMessage(content=q)],
                    intent="consult", user_query=q,
                    session_id=f"gate-ablation-{arm_name}-{cid}-{int(time.time()*1000)}",
                    emotion="neutral", emotion_intensity=1, need_rag=True, state={},
                )
            finally:
                nodes.agentic_rag = orig_nodes_ar
        sys_prompt = ctx["system_prompt"]
        try:
            ans = nodes._call_llm(ctx["context_messages"], sys_prompt, max_tokens=400, stream=False)
        except Exception as exc:
            ans = f"__LLM_ERROR__: {type(exc).__name__}: {exc}"
        # numeric spec claim detector (for manual review aid)
        spec_claims = re.findall(r"\d+(?:\.\d+)?\s*(?:mAh|W|元|英寸|万像素|g|克)", ans)
        results[arm_name] = {
            "rag_ctx_nonempty": bool(rr["context"].strip()),
            "rag_sufficient": rr["sufficient"],
            "answer": ans,
            "numeric_spec_tokens_in_answer": spec_claims,
            "says_not_found_or_confirm": any(k in ans for k in ("未收录", "未找到", "没有找到", "未查到", "没查到", "暂未", "无法确认", "确认一下具体型号", "确认具体型号")),
        }
    return {"group": group, "id": cid, "query": q, "expected": next((c["requirements"] for c in ret_cases if c["id"] == cid), None), **results}


nodes_patch_lock = threading.Lock()
print(f"[Part5] Running end-to-end LLM generation for {len(gen_tasks)} queries x 2 arms...", flush=True)
gen_results = []
with cf.ThreadPoolExecutor(max_workers=3) as ex:
    futs = [ex.submit(run_one_gen, t) for t in gen_tasks]
    for i, f in enumerate(cf.as_completed(futs), 1):
        gen_results.append(f.result())
        if i % 5 == 0:
            print(f"  gen done {i}/{len(gen_tasks)}", flush=True)

gen_results.sort(key=lambda x: (x["group"], x["id"]))
report["part5_end_to_end_llm"] = gen_results

out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

# Also save part1 details (with contexts) for inspecting false-rejects / false-passes
detail_path = CS / "eval/reports/model_identity_gate_ablation_details_20261226.json"
detail_path.write_text(json.dumps({
    "part1_details": part1_rows,
    "part4a_details": part4a,
}, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

print("=== PART 5 ANSWERS FOR MANUAL VERIFICATION ===")
for g in gen_results:
    print(f"\n[{g['group']} {g['id']}] Q: {g['query']}")
    print(f"  expected: {str(g['expected'])[:160]}")
    print(f"  OFF (ctx_nonempty={g['off']['rag_ctx_nonempty']}): {g['off']['answer']}")
    print(f"  ON  (ctx_nonempty={g['on']['rag_ctx_nonempty']}): {g['on']['answer']}")

print("SAVED ->", out_json)
