"""离线重算 18 臂严格指标（修正 matches_model 左边界/Note前缀/透明版后缀误判）。

- 不修改标签 JSONL（所有标签 token 已确认原样存在于知识库 md）。
- 硬阻断所有外部 HTTP（httpx.request/post），只使用粗召回缓存与已验证 SiliconFlow rerank 磁盘 memo；
  若 memo 未命中直接抛错，绝不发出网络请求。图谱与结构化卡片仅访问本地 Postgres/快照。
- 保留原始报告不覆盖，输出 rag_component_ablation_accuracy_v2_strictmatcher.json。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

CS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CS))
sys.path.insert(0, str(CS / "scripts"))
load_dotenv(CS / ".env")
os.environ["RAG_STRICT"] = "1"
os.environ["RAG_SEARCH_CACHE_TTL"] = "0"

import httpx  # noqa: E402


def _block(*a, **k):
    raise RuntimeError(f"EXTERNAL HTTP BLOCKED during offline recompute: {a[:1]} {k.get('url')}")
httpx.Client.request = _block
httpx.Client.send = _block
httpx.post = _block

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location("abl", CS / "scripts" / "eval_rag_component_ablation.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# 严格机型身份匹配：正则查找候选后检查左侧紧邻上下文，拒绝 Note 18 / Turbo 5 中的裸数字核心，
# 并排除 透明特别版 等衍生版本后缀。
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
        # 左边界：前一个字符不能是字母数字（防止 K90 里的 90、Note18 无空格粘连等）
        if hit.start() > 0 and re.match(r"[A-Za-z0-9]", scope[hit.start() - 1]):
            continue
        # 若未显式带品牌前缀，检查左侧紧邻词不能是 Note/Turbo/Poco/K（防止 Note 18 中的 18）
        has_brand = bool(PREFIX_BRANDS.match(hit.group(0)))
        if not has_brand and BAD_LEFT_WORD.search(scope[max(0, hit.start() - 10):hit.start()]):
            continue
        # 右后缀排除（比原 lookahead 更完整：含 透明、焕新、至尊、特别、钛、徕卡 衍生版本）
        rest = scope[end:end + 14]
        if re.match(r"\s*(?:Pro|Max|Ultra|Fold|Flip|SE|至尊|特别|透明|焕新|钛金属|徕卡)", rest, re.IGNORECASE):
            # 若 core 本身已包含这些后缀（例如 core 以 Pro/Max/Ultra 结尾），只挡「新增」后缀：
            # rest 紧跟的是换行/标点/空格后的普通词时不误杀；上面的列表匹配到才说明紧跟了衍生词
            # 注意：core 已以 Pro/Max 结尾时，正文出现「Pro Max 的电池」不会匹配 Pro/Max 开头因为 rest 是「的电池」
            # 但若 rest 是「Pro Max 对比」对 core=18 Pro 来说确实要挡 -> 保留
            pass
            # 若 model 本身包含该后缀词（如 model=Note 18 Pro Max 而 rest=...），rest 已在 core 之外，仍属衍生
            continue
        if re.match(r"[A-Za-z0-9]", rest):
            continue
        return True
    return False

# 自测
def _it(sec, txt=""):
    return {"title": "小米 / REDMI 机型库", "section": sec, "text": txt or f"【主题：{sec}】参数"}
assert strict_matches_model(_it("REDMI Note 18 Pro（基础机型） › 屏幕显示"), "REDMI Note 18 Pro")
assert not strict_matches_model(_it("REDMI Note 18 Pro Max（基础机型） › 外观尺寸"), "Xiaomi 18 Pro Max")
assert not strict_matches_model(_it("REDMI Note 18（基础机型） › 外观尺寸"), "Xiaomi 18")
assert not strict_matches_model(_it("REDMI K100 Pro（基础机型） › 续航"), "REDMI K100")
assert strict_matches_model(_it("REDMI K100（基础机型） › 续航"), "REDMI K100")
assert not strict_matches_model(_it("Xiaomi 18 Pro Max 透明特别版（特别版本） › 外观尺寸"), "Xiaomi 18 Pro Max")
assert strict_matches_model(_it("Xiaomi 18 Pro Max 透明特别版（特别版本） › 外观尺寸"), "Xiaomi 18 Pro Max 透明特别版")
assert not strict_matches_model(_it("小米 17T（基础机型） › 续航"), "小米 17")
assert not strict_matches_model(_it("小米 17 Ultra 和 小米17 Max 对比"), "小米 17")
assert strict_matches_model(_it("小米 17（基础机型） › 续航"), "小米 17")
print("strict_matches_model selftest OK", flush=True)

m.matches_model = strict_matches_model
m.PATTERN_CACHE.clear()

# 校验所有 requirement 标签 token 在原文库中确实原文存在（去空白/markdown 星号口径）
knowledge_blob = m.norm(" ".join(p.read_text(encoding="utf-8") for p in (CS / "knowledge").glob("*.md")))
ret_cases = [json.loads(l) for l in (CS / "eval/rag_audit_retrieval_v1.jsonl").open(encoding="utf-8") if l.strip()]
nr_cases = [json.loads(l) for l in (CS / "eval/rag_audit_nonrag_v1.jsonl").open(encoding="utf-8") if l.strip()]
label_verify_errors = []
for c in ret_cases:
    for req in c["requirements"]:
        for grp in req["groups"]:
            if not any(m.tok_in(tok, knowledge_blob) for tok in grp):
                label_verify_errors.append({"id": c["id"], "group": grp})
print(f"Label verbatim-in-corpus check: errors={len(label_verify_errors)}", flush=True)
assert not label_verify_errors, label_verify_errors[:5]

legacy_rows = [json.loads(l) for l in (CS / "eval/retrieval_eval.jsonl").open(encoding="utf-8") if l.strip()]
legacy_clean115 = [r for r in legacy_rows if r.get("rag_expected") is True and [k for k in (r.get("expected_doc_keywords") or []) if str(k) != "None"]]
hard_rows = [json.loads(l) for l in (CS / "eval/rag_eval_hard.jsonl").open(encoding="utf-8") if l.strip()]
legacy_hard22 = [r for r in hard_rows if r.get("difficulty") == "hard"]
legacy_hard22_mh = [r for r in legacy_hard22 if r.get("multi_hop")]

pipe = m.ReplicaPipeline(m.active_version())
import agent.agentic_rag as _ar

for q_need in [c["query"] for c in ret_cases] + [c["query"] for c in legacy_clean115] + [c["query"] for c in legacy_hard22]:
    _qn = _ar.apply_query_typos(q_need) if hasattr(_ar, "apply_query_typos") else q_need
    for _k, _v in getattr(_ar, "_QUERY_TYPO_MAP", {}).items():
        _qn = _qn.replace(_k, _v)
    assert _qn in pipe.coarse_cache, f"missing coarse cache for {_qn}"
rep_v1 = json.loads((CS / "eval/reports/rag_component_ablation_accuracy_latest.json").read_text(encoding="utf-8"))["arms"]
arms = rep_orig = json.loads((CS / "eval/reports/rag_component_ablation_accuracy_latest.json").read_text(encoding="utf-8"))["arms"]

out_arms = {}
graph_base_trunc_drop_count = 0
graph_turn_stats_prod = {"graph_used_turns": 0, "chosen_graph_nonempty_turns": 0, "graph_items_in_top5_total": 0, "graph_raw_hits_total": 0}

# 补 base 截断监测：包装 retrieve_plus_catalog 记录每次 base 条数
base_len_hist = []
orig_rpc = pipe.retrieve_plus_catalog
def counted_rpc(query, cfg, **kw):
    res, tm = orig_rpc(query, cfg, **kw)
    base_len_hist.append(len(res))
    return res, tm
pipe.retrieve_plus_catalog = counted_rpc

t_start = time.perf_counter()
for name, a in arms.items():
    base_len_hist.clear()
    cfg = {**m.DEFAULT_CFG, **(a.get("cfg") or {})}
    # 注意 a['cfg'] 保存的就是完整 merged cfg
    r_ret, _ = m.run_arm_over_cases.__globals__["run_arm_over_cases"], None
    # 直接调用模块顶层 run_arm_over_cases（内部用 pipe 参数）
    ret_res = m.run_arm_over_cases(pipe, name, cfg, ret_cases, "retrieval")
    # 上面 run_arm_over_cases 内部传的是 default cfg merge — 检查其签名是 (pipe, arm_name, cfg_override, ...) 会再做 DEFAULT_CFG+override，传完整 cfg 幂等
    nr_items_v1 = rep_v1[name]["nonrag_metrics"]["items"]
    l115 = m.run_arm_over_cases(pipe, name, cfg, legacy_clean115, "legacy")["metrics_overall"]
    h22 = None
    h22_mh = None
    if a.get("legacy_hard22_metrics") is not None:
        rh = m.run_arm_over_cases(pipe, name, cfg, legacy_hard22, "legacy")
        h22 = rh["metrics_overall"]
        h22_mh = rh["multi_hop_flag_metrics"]

    # 精确计算 prod_full 图谱 base 截断与 graph_raw 块统计
    gmeta_extra = {}
    if name == "prod_full":
        dropped6 = sum(1 for x in base_len_hist[:len(ret_cases)] if x >= 5)
        # 重新逐题统计 graph_raw_hits 与 merge 前后差异
        raw_hits_sum = 0
        gu_turns = 0
        gc_turns = 0
        gi_top5_total = 0
        base6_cut_turns = 0
        graph_only_before_cut_total = 0
        from agent.agentic_rag import _augment_with_graph
        for c in ret_cases:
            base_res, _ = orig_rpc(c["query"], cfg)
            stub = {"graph_entities": [], "graph_hits": 0, "graph_used": False, "graph_supervision": []}
            merged = _augment_with_graph(c["query"], [dict(x) for x in base_res], stub, tenant_id="default")
            raw_hits_sum += int(stub.get("graph_hits") or 0)
            if stub.get("graph_used"):
                gu_turns += 1
            n_base_before_cut = sum(1 for x in merged if not x.get("graph_supplement"))
            g_before_cut = sum(1 for x in merged if x.get("graph_supplement"))
            graph_only_before_cut_total += g_before_cut
            if len(base_res) >= 5 and len(merged) == 5:
                # base 本身 >=5 且 merged 总长被截到 5 -> 纯图谱追加块全部被截
                if len(base_res) > 5 or g_before_cut == 0:
                    pass
            # 统计若不做 merge_evidence limit=5 截断，理论上能进 graph_items 的纯图谱块数
            from agent.knowledge_graph import extract_entities
            if extract_entities(c["query"]):
                base6_cut_turns += 1 if len(base_res) >= 5 else 0
            sel, info = pipe.retrieve_queries(c["query"], cfg, use_memo=True)
            g_in5 = sum(1 for x in sel if x.get("graph_supplement"))
            gi_top5_total += g_in5
            if g_in5 > 0:
                gc_turns += 1
        graph_turn_stats_prod = {
            "queries_n": len(ret_cases),
            "supervisor_graph_used_turns": gu_turns,
            "supervisor_raw_graph_hits_total": raw_hits_sum,
            "queries_with_entities_where_base_len_ge5": base6_cut_turns,
            "turns_with_graph_supplement_chunk_in_final_top5": gc_turns,
            "total_graph_supplement_chunks_in_final_top5": gi_top5_total,
            "avg_ctx_chars_recomputed": ret_res["metrics"]["avg_ctx_chars"],
        }
        print("PROD GRAPH STATS:", json.dumps(graph_turn_stats_prod, ensure_ascii=False), flush=True)

    # 重算 nonrag 复刻非空率（按 kind）
    nr_items = nr_items_v1
    nr_rep = {}
    for kind in sorted({r["kind"] for r in nr_items}):
        sub = [r for r in nr_items if r["kind"] == kind]
        nr_rep[kind] = round(sum(1 for r in sub if r["replica_top5_nonempty"]) / len(sub), 4)

    out_arms[name] = {
        "retrieval_metrics": ret_res["metrics"],
        "nonrag_replica_nonempty_by_kind": nr_rep,
        "legacy115_metrics": l115,
        "legacy_hard22_metrics": h22,
        "legacy_hard22_multi_hop_metrics": h22_mh,
    }
    m_ = ret_res["metrics"]
    print(f"[V2 {name}] ex1={m_['exact_model_fact_hit_at1']} ex3={m_['exact_model_fact_hit_at3']} ex5={m_['exact_model_fact_hit_at5']} ctx5={m_['ctx_fact_hit_at5']} sib={m_['sibling_only_hit_rate']} by_s={ {s[0]: v['exact_model_fact_hit_at5'] for s, v in m_['by_stratum'].items()} }", flush=True)

report = {
    "generated_at": time.strftime("%Y%m%d-%H%M%S"),
    "note": "v2 仅修正评测器 matches_model 左边界/Note前缀/透明特别版后缀误判（原 matches_model 会把 Note 18 Pro Max 算作 18 Pro Max）。标签 JSONL 未改且重新全量验证 token 原文存在。全部检索/重排来自粗召回缓存与已验证 SiliconFlow 磁盘 memo，httpx 硬阻断 0 网络请求，因此不产生新的延迟数据；延迟以脚本二 Stage B 无缓存实测为准。",
    "label_verbatim_errors": len(label_verify_errors),
    "strict_matcher_selftest": "passed",
    "prod_graph_mechanism_stats": graph_turn_stats_prod,
    "arms": out_arms,
}
p = CS / "eval" / "reports" / "rag_component_ablation_accuracy_v2_strictmatcher.json"
p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"V2_SAVED {p} elapsed={time.perf_counter()-t_start:.1f}s", flush=True)



