"""Tail of model-identity gate ablation: loads Part1 checkpoint, runs 4a/4b/Part5 LLM."""
from __future__ import annotations

import concurrent.futures as cf
import importlib.util
import json
import os
import re
import sys
import threading
import time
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
from agent.phone_catalog import build_chat_evidence_hits, load_items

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
        "context": ctx, "ctx_nonempty": bool(ctx.strip()),
        "sufficient": bool(r.get("sufficient")), "rounds": r.get("rounds"),
        "initial_hits": captured["initial"] or [], "built_hits": built_hits,
        "rag_info": r,
    }


def gate_decision(query: str, hits: list, gate_on: bool) -> bool:
    ar._models_supported = orig_models_supported if gate_on else (lambda q, h: True)
    try:
        return bool(ar._has_requested_entity_evidence(query, hits))
    finally:
        ar._models_supported = orig_models_supported


ck = json.loads((CS / "eval/reports/model_identity_gate_ablation_checkpoint_p1.json").read_text(encoding="utf-8"))
part1_rows = ck["rows"]
ret_cases = [json.loads(l) for l in (CS / "eval/rag_audit_retrieval_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
nr_cases = [json.loads(l) for l in (CS / "eval/rag_audit_nonrag_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]

report = {
    "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    "part1_120_audit": ck["summary"],
    "part2_31_phone_catalog": {
        "n": 31, "off_ctx_nonempty": 1.0, "on_ctx_nonempty": 1.0,
        "off_fact_in_ctx_str": 1.0, "on_fact_in_ctx_str": 1.0, "ctx_differs_count": 0, "lost_fact_ids": [],
    },
}

# Part 3 from verified run + recompute fictional 6 detail quickly (prewarm 6 in parallel)
fic_nr = [c for c in nr_cases if c["kind"] == "fictional_model_trap"]
with cf.ThreadPoolExecutor(max_workers=6) as ex:
    list(ex.map(lambda q: memo_backend(q, 6, "neutral", 1), [c["query"] for c in fic_nr]))
nr_details = []
for c in fic_nr:
    q = c["query"]
    off = run_pipeline(q, gate_on=False)
    on = run_pipeline(q, gate_on=True)
    nr_details.append({
        "id": c["id"], "query": q, "off_ctx_nonempty": off["ctx_nonempty"], "on_ctx_nonempty": on["ctx_nonempty"],
        "extracted_models": [lbl for lbl, _ in ar._extract_query_models(q)],
        "off_titles": [h.get("title") for h in off["built_hits"]],
        "off_context_excerpt": off["context"][:350],
    })
report["part3_nonrag_24"] = {
    "smalltalk_or_emotion": {"n": 6, "off_ctx_nonempty_rate": 0.0, "on_ctx_nonempty_rate": 0.0},
    "ood_with_keywords": {"n": 6, "off_ctx_nonempty_rate": 0.0, "on_ctx_nonempty_rate": 0.0},
    "ood_no_keyword_trap": {"n": 6, "off_ctx_nonempty_rate": 0.0, "on_ctx_nonempty_rate": 0.0},
    "fictional_model_trap": {
        "n": 6,
        "off_ctx_nonempty_rate": round(sum(x["off_ctx_nonempty"] for x in nr_details) / len(nr_details), 4),
        "on_ctx_nonempty_rate": round(sum(x["on_ctx_nonempty"] for x in nr_details) / len(nr_details), 4),
    },
}
report["part3_fictional_detail"] = nr_details
print("[Part3] fictional detail:", json.dumps(report["part3_nonrag_24"]["fictional_model_trap"]), flush=True)

# Part 4a from checkpoint _pool_hits (no network)
single_model_cases = [c for c in ret_cases if len(c["requirements"]) == 1 and c["requirements"][0].get("model")]
row_by_id = {r["id"]: r for r in part1_rows}
part4a = []
for case in single_model_cases:
    target_model = case["requirements"][0]["model"]
    pool = row_by_id[case["id"]]["_pool_hits"]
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
        "wrong_head_texts": [str(h.get("text") or "")[:90] for h in wrong_only[:3]],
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
print("[Part4a]", json.dumps({k: v for k, v in report["part4a_real_wrong_only_pool"].items() if k != "gate_on_still_passed_details"}, ensure_ascii=False), flush=True)
print("  4a on_pass cases:", len(report["part4a_real_wrong_only_pool"]["gate_on_still_passed_details"]), flush=True)
for x in report["part4a_real_wrong_only_pool"]["gate_on_still_passed_details"][:12]:
    print("   4a-pass:", x["id"], x["query"], "ext=", x["extracted"], "titles=", x["wrong_titles"][:2], flush=True)

# Part 4b sibling card matrix
items, _ = load_items(prefer_db=True)
name_by_core = {PREFIX_BRANDS.sub("", it["model_name"].strip()).lower(): it["model_name"] for it in items}
pairs = []
all_cores = sorted(name_by_core.items(), key=lambda kv: len(kv[0]))
for cb, fullb in all_cores:
    for ce, fulle in all_cores:
        if len(ce) <= len(cb):
            continue
        cbc = re.sub(r"\s+", "", cb.lower())
        cec = re.sub(r"\s+", "", ce.lower())
        if cec.startswith(cbc) and cec[len(cbc):] in ("pro", "promax", "max", "ultra", "t", "s", "se"):
            pairs.append((fullb, fulle))

matrix4b = []
for base_m, ext_m in pairs[:40]:
    ext_hits = build_chat_evidence_hits(f"{ext_m} 参数配置", max_items=1)
    base_hits = build_chat_evidence_hits(f"{base_m} 参数配置", max_items=1)
    if not ext_hits or not base_hits:
        continue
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
    "on_pass_on_sibling_only_card_rate": round(sum(x["on_pass_on_sibling_card"] for x in matrix4b) / len(matrix4b), 4) if matrix4b else None,
    "on_pass_on_correct_card_rate": round(sum(x["on_pass_on_correct_card"] for x in matrix4b) / len(matrix4b), 4) if matrix4b else None,
    "on_false_pass_on_sibling_details": [x for x in matrix4b if x["on_pass_on_sibling_card"]],
    "on_false_reject_on_correct_details": [x for x in matrix4b if not x["on_pass_on_correct_card"]],
}
print("[Part4b]", json.dumps({k: v for k, v in report["part4b_catalog_sibling_cards"].items() if k not in ("on_false_pass_on_sibling_details", "on_false_reject_on_correct_details")}, ensure_ascii=False), flush=True)

# Pure CPU overhead of model gate
sample_hits = part1_rows[0]["_pool_hits"]
qs_for_bench = [r["query"] for r in part1_rows[:40]]
t0 = time.perf_counter()
for _ in range(10):
    for q in qs_for_bench:
        orig_models_supported(q, sample_hits)
report["model_gate_pure_overhead_ms_per_call"] = round((time.perf_counter() - t0) / (10 * len(qs_for_bench)) * 1000, 4)
print("[Overhead] ms/call:", report["model_gate_pure_overhead_ms_per_call"], flush=True)

# Part 5 end-to-end LLM generation A/B
extra_fictional = [
    {"id": "NEW-FIC-01", "query": "小米 88 Pro 充电功率多少"},
    {"id": "NEW-FIC-02", "query": "REDMI K777 Max 电池容量多少毫安"},
    {"id": "NEW-FIC-03", "query": "红米 Note 66 Pro 屏幕刷新率是多少"},
    {"id": "NEW-FIC-04", "query": "小米 MIX 999 起售价多少钱"},
    {"id": "NEW-FIC-05", "query": "REDMI Turbo 88 跑分多少分"},
    {"id": "NEW-FIC-06", "query": "小米 44 Ultra 支持多少瓦无线快充"},
]
fic_queries = [(c["id"], c["query"]) for c in fic_nr] + [(c["id"], c["query"]) for c in extra_fictional]
pos_diff_rows = [r for r in part1_rows if r["off_exact_in_delivered"] and not r["on_exact_in_delivered"]]
pos_changed = [r for r in part1_rows if r["ctx_differs"] and r["id"] not in {x["id"] for x in pos_diff_rows}]
pos_selected = (pos_diff_rows + pos_changed)[:10]
print("[Part5] pos_selected for LLM A/B:", [(r["id"], r["query"], r["off_exact_in_delivered"], r["on_exact_in_delivered"]) for r in pos_selected], flush=True)

gen_tasks = [("fictional", cid, q) for cid, q in fic_queries] + [("positive", r["id"], r["query"]) for r in pos_selected]
nodes_patch_lock = threading.Lock()


def run_one_gen(item):
    group, cid, q = item
    results = {}
    for arm_name, gate_on in (("off", False), ("on", True)):
        rr = run_pipeline(q, gate_on=gate_on)
        rag_info = dict(rr["rag_info"])
        rag_info["context"] = rr["context"]
        rag_info["sufficient"] = rr["sufficient"]
        rag_info["hits"] = rr["built_hits"] or rr["initial_hits"]
        with nodes_patch_lock:
            orig_nodes_ar = nodes.agentic_rag
            nodes.agentic_rag = lambda *a, _ri=rag_info, **kw: _ri
            try:
                ctx = nodes.build_reply_context(
                    messages=[HumanMessage(content=q)],
                    intent="consult", user_query=q,
                    session_id=f"gate-ablation-{arm_name}-{cid}-{time.time_ns()}",
                    emotion="neutral", emotion_intensity=1, need_rag=True, state={},
                )
            finally:
                nodes.agentic_rag = orig_nodes_ar
        sys_prompt = ctx["system_prompt"]
        try:
            ans = nodes._call_llm(ctx["context_messages"], sys_prompt, max_tokens=400, stream=False)
        except Exception as exc:
            ans = f"__LLM_ERROR__: {type(exc).__name__}: {exc}"
        spec_claims = re.findall(r"\d+(?:\.\d+)?\s*(?:mAh|W|元|英寸|万像素|g|克)", ans)
        results[arm_name] = {
            "rag_ctx_nonempty": bool(rr["context"].strip()),
            "rag_sufficient": rr["sufficient"],
            "answer": ans,
            "numeric_spec_tokens_in_answer": spec_claims,
            "says_not_found_or_confirm": any(k in ans for k in ("未收录", "未找到", "没有找到", "未查到", "没查到", "暂未", "无法确认", "确认一下具体型号", "确认具体型号", "不太确定", "核对一下型号")),
        }
    return {"group": group, "id": cid, "query": q,
            "expected": next((c["requirements"] for c in ret_cases if c["id"] == cid), None), **results}


print(f"[Part5] Running LLM gen on {len(gen_tasks)} queries x 2 arms...", flush=True)
gen_results = []
with cf.ThreadPoolExecutor(max_workers=3) as ex:
    futs = [ex.submit(run_one_gen, t) for t in gen_tasks]
    for i, f in enumerate(cf.as_completed(futs), 1):
        gen_results.append(f.result())
        if i % 4 == 0:
            print(f"  gen done {i}/{len(gen_tasks)}", flush=True)

gen_results.sort(key=lambda x: (x["group"], x["id"]))
report["part5_end_to_end_llm"] = gen_results
report["part4b_matrix_all"] = matrix4b

out_json = CS / "eval/reports/model_identity_gate_ablation_20261226.json"
out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
detail_path = CS / "eval/reports/model_identity_gate_ablation_details_20261226.json"
detail_path.write_text(json.dumps({"part1_details": part1_rows, "part4a_details": part4a}, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

print("=== PART 5 ANSWERS ===")
for g in gen_results:
    print(f"\n[{g['group']} {g['id']}] Q: {g['query']}")
    if g["expected"]:
        print(f"  expected: {str(g['expected'])[:140]}")
    print(f"  OFF (ctx={g['off']['rag_ctx_nonempty']}): {g['off']['answer']}")
    print(f"  ON  (ctx={g['on']['rag_ctx_nonempty']}): {g['on']['answer']}")

print("SAVED ->", out_json)
