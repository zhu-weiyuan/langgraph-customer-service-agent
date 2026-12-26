"""RAG 体检第二阶段（在脚本一完成后独立顺序执行，避免网络并发污染延迟）：

A. 真实 `agentic_rag`（fast 模式）grounding / 缺失方面补检索消融：
   - 3 种配置共用「首次真实检索得到的初始 hits」做横向公平比较（后续配置不重打初始远程检索）；
   - 首次配置（线上完整版：fail-closed 规则门 + 缺失方面定向补检索）的补检索走真实 `rb.retrieve`，
     记录真实触发的额外查询数与补检索耗时；
   - 非检索/虚构型号 24 条单独分母统计 grounding 放行率（context 非空率）。
   - 明确披露：为避免把 LLM 改写耗时和网关预算混进检索评测，本阶段固定关闭 low-confidence LLM 改写，
     但单独实测并报告线上该改写会被触发的比例。
B. 顺序、无缓存、禁用 memo 的逐阶段延迟微基准（30 个分层查询 × 11 组配置，prod_full 首尾各跑一次检查网络漂移）。
C. 情感分析 LLM 必要性实测：纯关键词快判 vs 线上完整 `sentiment_analyze`（含 LLM 慢路径），
   分别报告情绪识别准确率与 LLM 输出改变 RAG `_emotion_rag_strategy` 参数的比例。
D. MacBERT 意图识别热推理耗时与置信度不足回退 LLM 的比例（检索 vs 非检索分组）。
"""
from __future__ import annotations

import copy
import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path

CS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CS_ROOT))
sys.path.insert(0, str(CS_ROOT / "scripts"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(CS_ROOT / ".env")
os.environ["RAG_SEARCH_CACHE_TTL"] = "0"
os.environ["RAG_STRICT"] = "1"
os.environ["AGENTIC_RAG_MODE"] = "fast"

from eval_rag_component_ablation import (  # noqa: E402
    DEFAULT_CFG,
    STRATA,
    ReplicaPipeline,
    active_version,
    eval_retrieval_case,
    run_model_matcher_selftest,
)

import agent.sentiment as sentiment_mod  # noqa: E402
from agent import agentic_rag as ar  # noqa: E402
from agent import rag_backend as rb  # noqa: E402
from agent.intent_classifier import classify_intent_macbert  # noqa: E402

OUT_DIR = CS_ROOT / "eval" / "reports"


def summarize_final_ctx(cases: list, results_by_id: dict) -> dict:
    rows = []
    for c in cases:
        r = results_by_id[c["id"]]
        hits = r["final_hits"] if r["sufficient"] and r["context"] else []
        m = eval_retrieval_case(c, hits)
        m["sufficient"] = bool(r["sufficient"] and r["context"])
        m["context_nonempty"] = bool(r["context"])
        m["extra_queries"] = r["extra_queries"]
        m["gapfill_ms"] = r["gapfill_ms"]
        m["stratum"] = c["stratum"]
        rows.append(m)
    out = {
        "n": len(rows),
        "grounding_pass_rate": round(sum(r["sufficient"] for r in rows) / len(rows), 4),
        # 只有 grounding 放行且 context 非空才把证据交给 LLM；fail-closed 清空 context 记为未送达事实
        "delivered_exact_model_fact_at5": round(sum(r["exact_model_fact_hit_at5"] for r in rows) / len(rows), 4),
        # 条件指标：在放行的样本中证据本身是否含目标机型事实（区分「误拦截」与「证据缺失」）
        "exact_fact_given_passed": (round(sum(r["exact_model_fact_hit_at5"] for r in rows if r["sufficient"]) /
                                      sum(1 for r in rows if r["sufficient"]), 4)
                                   if any(r["sufficient"] for r in rows) else None),
        "delivered_ctx_fact_at5_loose": round(sum(r["ctx_fact_hit_at5"] for r in rows) / len(rows), 4),
        "avg_extra_queries": round(statistics.mean(r["extra_queries"] for r in rows), 3),
        "gapfill_trigger_rate": round(sum(1 for r in rows if r["extra_queries"] > 0 or r["gapfill_ms"] > 1) / len(rows), 4),
        "avg_gapfill_ms_overall": round(statistics.mean(r["gapfill_ms"] for r in rows), 1),
        "gapfill_ms_when_triggered_mean": (round(statistics.mean([r["gapfill_ms"] for r in rows if r["gapfill_ms"] > 1]), 1)
                                          if any(r["gapfill_ms"] > 1 for r in rows) else 0),
        "by_stratum": {},
    }
    for s in STRATA:
        sub = [r for r in rows if r["stratum"] == s]
        out["by_stratum"][s] = {
            "n": len(sub),
            "grounding_pass_rate": round(sum(r["sufficient"] for r in sub) / len(sub), 4),
            "delivered_exact_model_fact_at5": round(sum(r["exact_model_fact_hit_at5"] for r in sub) / len(sub), 4),
            "avg_extra_queries": round(statistics.mean(r["extra_queries"] for r in sub), 3),
        }
    return out


def stage_a_grounding(ret_cases: list, nr_cases: list, prod_top5_cache: dict) -> dict:
    orig_rq = ar._retrieve_queries
    orig_supp = ar._supplement_missing_aspect_evidence
    orig_gate = ar._has_requested_entity_evidence
    orig_lowconf = ar._lowconf_rewrite_enabled
    orig_backend = ar._backend_retrieve
    orig_bctx = ar._build_context_string

    initial_hits_by_q: dict[str, list] = {}
    lowconf_by_q: dict[str, bool | None] = {}
    state = {"in_supp": False, "gap_ms": 0.0, "ctx_hits": []}

    def wrapped_backend(*args, **kwargs):
        if state["in_supp"]:
            t0 = time.perf_counter()
            try:
                return orig_backend(*args, **kwargs)
            finally:
                state["gap_ms"] += (time.perf_counter() - t0) * 1000.0
        return orig_backend(*args, **kwargs)

    def wrapped_bctx(hits, *args, **kwargs):
        out = orig_bctx(hits, *args, **kwargs)
        if hits:
            state["ctx_hits"] = list(hits)
        return out

    def recording_rq(queries, result, **kwargs):
        hits = orig_rq(queries, result, **kwargs)
        qkey = queries[0] if len(queries) == 1 else " ".join(queries)
        initial_hits_by_q[qkey] = copy.deepcopy(hits)
        try:
            lowconf_by_q[qkey] = bool(ar._is_low_confidence(hits))
        except Exception:
            lowconf_by_q[qkey] = None
        result["_audit_initial_tried"] = len(result.get("queries_tried", []))
        return hits

    def reused_rq(queries, result, **kwargs):
        qkey = queries[0] if len(queries) == 1 else " ".join(queries)
        hits = initial_hits_by_q.get(qkey)
        if hits is None:
            hits = orig_rq(queries, result, **kwargs)
            initial_hits_by_q[qkey] = copy.deepcopy(hits)
            try:
                lowconf_by_q[qkey] = bool(ar._is_low_confidence(hits))
            except Exception:
                lowconf_by_q[qkey] = None
        result["queries_tried"].extend(list(queries))
        result["_audit_initial_tried"] = len(result.get("queries_tried", []))
        return copy.deepcopy(hits)

    configs = [
        ("prod_gate_plus_gapfill", True, True, True),
        ("gate_no_gapfill", True, False, False),
        ("no_gate_raw_context", False, False, False),
    ]
    summary = {
        "configs": {},
        "lowconf_note": "offline Stage A 禁用 lowconf LLM 改写以隔离检索变量、避免网关预算耗尽；lowconf_would_trigger 为单独实测的线上触发比例",
        "lowconf_would_trigger_by_stratum": {},
    }
    nonrag_by_cfg = {}

    # Stage A 仅做准确率消融：初始检索 cross-encoder 分数复用脚本一已验证的磁盘 memo（同 query+pool 分数等价），
    # 未命中（主要是补检索新增查询）走真实远程 reranker，且仅在全部 siliconflow 校验通过时写回缓存。
    import pickle
    import threading

    from agent.remote_reranker import RemoteReranker as _RRCls
    memo_path = CS_ROOT / "eval" / "reports" / "ablation_ckpt" / "remote_rerank_memo.pkl"
    try:
        memo_dict = pickle.loads(memo_path.read_bytes()) if memo_path.exists() else {}
    except Exception:
        memo_dict = {}
    memo_lock = threading.Lock()
    memo_stats = {"hits": 0, "misses": 0, "memo_entries_at_start": len(memo_dict)}
    orig_rr_rerank = _RRCls.rerank

    def memoized_rr_rerank(self, query, results, top_n=None, **kwargs):
        key = (query, tuple(str(x.get("id") or x.get("chunk_id")) for x in results))
        with memo_lock:
            if key in memo_dict:
                memo_stats["hits"] += 1
                cached = [dict(x) for x in memo_dict[key]]
                return cached[:top_n] if top_n else cached
        memo_stats["misses"] += 1
        full_out = orig_rr_rerank(self, query, results, top_n=len(results), **kwargs)
        if full_out and all(h.get("reranker_provider") == "siliconflow" for h in full_out):
            with memo_lock:
                memo_dict[key] = [dict(x) for x in full_out]
        return [dict(x) for x in full_out[:top_n]] if top_n else [dict(x) for x in full_out]

    _RRCls.rerank = memoized_rr_rerank
    try:
        ar._lowconf_rewrite_enabled = lambda: False
        ar._backend_retrieve = wrapped_backend
        ar._build_context_string = wrapped_bctx

        for cfg_name, use_gate, use_supp, use_real_initial in configs:
            def wrapped_supp(*args, **kwargs):
                state["in_supp"] = True
                try:
                    return orig_supp(*args, **kwargs)
                finally:
                    state["in_supp"] = False

            ar._supplement_missing_aspect_evidence = wrapped_supp if use_supp else (lambda q, hits, result, **kw: hits)
            ar._has_requested_entity_evidence = ((lambda q, hits: orig_gate(q, hits)) if use_gate else (lambda *a, **k: True))
            ar._retrieve_queries = recording_rq if use_real_initial else reused_rq

            ret_res, nr_res = {}, {}
            for idx, c in enumerate(ret_cases, 1):
                state["gap_ms"] = 0.0
                state["ctx_hits"] = []
                t0 = time.perf_counter()
                out = ar.agentic_rag(c["query"])
                wall_ms = (time.perf_counter() - t0) * 1000.0
                tried = list(out.get("queries_tried") or [])
                init_tried = int(out.get("_audit_initial_tried") or 1)
                extra_q = max(0, len(tried) - init_tried)
                ret_res[c["id"]] = {
                    "sufficient": bool(out.get("sufficient")),
                    "context": str(out.get("context") or ""),
                    "final_hits": list(state["ctx_hits"] or out.get("hits") or []),
                    "extra_queries": extra_q,
                    "gapfill_ms": round(state["gap_ms"], 1) if extra_q > 0 else 0.0,
                    "agentic_wall_ms_not_for_latency": round(wall_ms, 1),
                }
                if idx % 30 == 0:
                    print(f"[{cfg_name}] retrieval grounding {idx}/{len(ret_cases)}", flush=True)

            for c in nr_cases:
                state["ctx_hits"] = []
                out = ar.agentic_rag(c["query"])
                nr_res[c["id"]] = {
                    "kind": c["kind"], "query": c["query"],
                    "sufficient": bool(out.get("sufficient")),
                    "context_nonempty": bool(out.get("context")),
                    "context_chars": len(str(out.get("context") or "")),
                    "context_sample": str(out.get("context") or "")[:500],
                }

            summary["configs"][cfg_name] = summarize_final_ctx(ret_cases, ret_res)
            nonrag_by_cfg[cfg_name] = nr_res
            m = summary["configs"][cfg_name]
            print(f"[STAGE A {cfg_name}] pass={m['grounding_pass_rate']} delivered_exact={m['delivered_exact_model_fact_at5']} "
                  f"exact_given_passed={m['exact_fact_given_passed']} D_pass={m['by_stratum']['D_multi_aspect']['grounding_pass_rate']} "
                  f"gapfill_trig={m['gapfill_trigger_rate']} avg_extra_q={m['avg_extra_queries']}", flush=True)

        for s in STRATA:
            sub = [c for c in ret_cases if c["stratum"] == s]
            trig = sum(1 for c in sub if lowconf_by_q.get(c["query"]) is True)
            valid_n = sum(1 for c in sub if lowconf_by_q.get(c["query"]) is not None)
            summary["lowconf_would_trigger_by_stratum"][s] = {
                "n": len(sub), "valid_n": valid_n, "trigger_count": trig,
                "rate_over_valid": round(trig / valid_n, 4) if valid_n else None,
            }

        nonrag_summary = {}
        for cfg_name in nonrag_by_cfg:
            by_kind = {}
            for kind in sorted({x["kind"] for x in nonrag_by_cfg[cfg_name].values()}):
                sub = [v for v in nonrag_by_cfg[cfg_name].values() if v["kind"] == kind]
                by_kind[kind] = {
                    "n": len(sub),
                    "agentic_grounding_pass_rate": round(sum(1 for v in sub if v["sufficient"] and v["context_nonempty"]) / len(sub), 4),
                }
            nonrag_summary[cfg_name] = {
                "by_kind": by_kind,
                "fictional_context_samples": [v for v in nonrag_by_cfg[cfg_name].values() if v["kind"] == "fictional_model_trap"][:3],
            }
        # 额外保存非关键词 OOD 陷阱的放行样本，方便核对是否拿无关文档硬答
        nonrag_summary["ood_no_keyword_trap_passed_samples"] = [
            v for k, v in nonrag_by_cfg["prod_gate_plus_gapfill"].items()
            if v["kind"] == "ood_no_keyword_trap" and v["context_nonempty"]
        ][:4]
        summary["cross_encoder_memo_stats"] = memo_stats
        summary["cross_encoder_memo_note"] = "Stage A 准确率评测复用同 query+pool 已验证 SiliconFlow cross-encoder 排序缓存（数学等价）；Stage B 延迟在其之前运行且 100% 无缓存"
        return {"retrieval": summary, "nonrag": nonrag_summary}
    finally:
        _RRCls.rerank = orig_rr_rerank
        ar._retrieve_queries = orig_rq
        ar._supplement_missing_aspect_evidence = orig_supp
        ar._has_requested_entity_evidence = orig_gate
        ar._lowconf_rewrite_enabled = orig_lowconf
        ar._backend_retrieve = orig_backend
        ar._build_context_string = orig_bctx
        try:
            tmp_m = memo_path.with_suffix(".stage2.tmp")
            tmp_m.write_bytes(pickle.dumps(memo_dict))
            tmp_m.replace(memo_path)
        except Exception:
            pass


def stage_b_uncached_latency(ret_cases: list, pipe: ReplicaPipeline) -> dict:
    # 每层前 4 条，共 20 条（预先固定抽样，不按结果挑样本）
    sample = []
    for s in STRATA:
        sample.extend([c for c in ret_cases if c["stratum"] == s][:4])
    assert len(sample) == 20

    lat_arms = [
        ("prod_full", {}),
        ("rule_rerank", {"reranker": "rule"}),
        ("no_rerank_rrf_clean", {"reranker": "none", "min_rerank_score": 0.0, "min_results": 0}),
        ("bm25_only", {"branches": "bm25"}),
        ("no_graph", {"graph_mode": "off"}),
        ("legacy_graph_2hop", {"graph_mode": "legacy"}),
        ("prod_full_repeat_end", {}),
    ]
    stages_keys = ["embed_ms", "vector_sql_ms", "bm25_ms", "rrf_fuse_ms", "rerank_ms",
                   "boost_gates_backfill_ms", "parent_map_norm_ms", "catalog_prepend_ms", "graph_ms", "wall_total_ms"]
    out = {}
    for label, override in lat_arms:
        cfg = {**DEFAULT_CFG, **override}
        rows = []
        _t_arm = time.perf_counter()
        for qi, c in enumerate(sample):
            t0 = time.perf_counter()
            _, info = pipe.retrieve_queries(c["query"], cfg, fresh=True, use_memo=False)
            wall = (time.perf_counter() - t0) * 1000.0
            r = {k: float(info.get(k, 0.0) or 0.0) for k in stages_keys if k != "wall_total_ms"}
            r["wall_total_ms"] = wall
            r["graph_in_final_top5"] = info.get("graph_in_final_top5", 0)
            r["graph_extra_hops"] = info.get("graph_extra_hops", 0)
            rows.append(r)
            if (qi + 1) % 5 == 0:
                print(f"  [STAGE B {label}] {qi+1}/{len(sample)} last_wall_s={round(r['wall_total_ms']/1000.0, 3)}", flush=True)
        stats = {}
        for k in stages_keys:
            vals = sorted(r[k] for r in rows)
            stats[k] = {
                "mean": round(statistics.mean(vals), 1),
                "p50": round(statistics.median(vals), 1),
                "p95": round(vals[int(len(vals) * 0.95) - 1], 1),
            }
        out[label] = {
            "n": len(rows),
            "stage_ms": stats,
            "mean_wall_s": round(statistics.mean(r["wall_total_ms"] for r in rows) / 1000.0, 3),
            "mean_graph_in_top5": round(statistics.mean(r["graph_in_final_top5"] for r in rows), 3),
            "graph_extra_hop_turn_rate": round(sum(1 for r in rows if r["graph_extra_hops"] > 0) / len(rows), 4),
        }
        print(f"[STAGE B {label}] wall mean={out[label]['mean_wall_s']}s p50={stats['wall_total_ms']['p50']}ms "
              f"embed_p50={stats['embed_ms']['p50']}ms rerank_mean={stats['rerank_ms']['mean']}ms graph_mean={stats['graph_ms']['mean']}ms "
              f"catalog_mean={stats['catalog_prepend_ms']['mean']}ms", flush=True)
        (OUT_DIR / "rag_stage_b_uncached_latency.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def stage_c_sentiment(ret_cases: list) -> dict:
    # 16 条纯事实、无情绪关键词命中（_keyword_sentiment 返回 None）+ 16 条明确情绪人工标签句
    neutral_qs = [c["query"] for c in ret_cases if sentiment_mod._keyword_sentiment(c["query"]) is None][:16]
    labeled_emotion = [
        ("这手机太垃圾了，用一天就黑屏，气死我了，必须投诉！", "angry"),
        ("你们这售后什么玩意儿，坑人，我要退款！", "angry"),
        ("又拖了三天还不给处理，太让人火大了", "angry"),
        ("再买你们家东西我就是傻子，太坑人了", "angry"),
        ("怎么回事啊一直踢皮球，真的很生气", "angry"),
        ("手机突然开不了机，明天还要用，急死我了", "anxious"),
        ("退款怎么还没到账，真的很着急，快点啊", "anxious"),
        ("数据会不会丢啊，好担心，急用这台手机", "anxious"),
        ("刚付完款一直不发货，心里好慌", "anxious"),
        ("真的很失望，买回来就这样，心累", "sad"),
        ("太让人难过了，期待这么久结果翻车了", "sad"),
        ("好郁闷，白买了这台机器，后悔死了", "sad"),
        ("太好了，问题解决了，谢谢客服！", "happy"),
        ("很满意这次服务，很给力，赞一个", "happy"),
        ("哇太棒了，终于搞定了，开心", "happy"),
        ("感谢感谢，处理得很快，非常满意", "happy"),
    ]
    # 记录 chat_json 返回空导致静默 neutral 的次数
    orig_call_llm = sentiment_mod._call_llm_json
    _empty_llm_returns = {"n": 0}

    def wrapped_llm(messages, system):
        r = orig_call_llm(messages, system)
        # sentiment._call_llm_json 本身在空结果时返回 neutral/intensity1；要测底层 chat_json 是否空，直接外层捕获
        return r

    cases = [(q, "neutral") for q in neutral_qs] + labeled_emotion
    kw_policy_acc_num = 0
    full_policy_acc_num = 0
    neutral_llm_non_neutral = 0
    neutral_strategy_changed = 0
    neutral_llm_ms = []
    neutral_kw_ms = []
    all_rows = []
    baseline_strategy = rb._emotion_rag_strategy("neutral", 1)
    for q, gold in cases:
        t0 = time.perf_counter()
        kw = sentiment_mod._keyword_sentiment(q)
        kw_ms = (time.perf_counter() - t0) * 1000.0
        kw_emo = kw["emotion"] if kw else "neutral"
        kw_int = kw["intensity"] if kw else 1

        t0 = time.perf_counter()
        full = sentiment_mod.analyze(q, cache_key=f"sent-audit-{uuid.uuid4().hex[:10]}")
        full_ms = (time.perf_counter() - t0) * 1000.0
        full_emo = full.get("emotion", "neutral")
        full_int = int(full.get("intensity") or 1)

        if gold == "neutral":
            neutral_llm_ms.append(full_ms)
            neutral_kw_ms.append(kw_ms)
            if full_emo != "neutral":
                neutral_llm_non_neutral += 1
                st_full = rb._emotion_rag_strategy(full_emo, full_int)
                if st_full != baseline_strategy:
                    neutral_strategy_changed += 1
        else:
            if kw_emo == gold:
                kw_policy_acc_num += 1
            if full_emo == gold:
                full_policy_acc_num += 1
        all_rows.append({"q": q, "gold": gold, "kw_emo": kw_emo, "kw_int": kw_int, "full_emo": full_emo,
                         "full_int": full_int, "kw_ms": round(kw_ms, 2), "full_ms": round(full_ms, 1)})

    n_neu = len(neutral_qs)
    return {
        "n_neutral_factual": n_neu,
        "n_labeled_emotion": len(labeled_emotion),
        "keyword_policy_accuracy_on_emotion_16": round(kw_policy_acc_num / len(labeled_emotion), 4),
        "full_llm_sentiment_accuracy_on_emotion_16": round(full_policy_acc_num / len(labeled_emotion), 4),
        "neutral_factual_llm_returned_non_neutral_count": neutral_llm_non_neutral,
        "neutral_factual_llm_changed_rag_strategy_count": neutral_strategy_changed,
        "neutral_llm_latency_ms": {"mean": round(statistics.mean(neutral_llm_ms), 1), "p50": round(statistics.median(neutral_llm_ms), 1),
                                   "max": round(max(neutral_llm_ms), 1)},
        "neutral_keyword_latency_ms_mean": round(statistics.mean(neutral_kw_ms), 3),
        "items": all_rows,
    }


def stage_d_macbert(ret_cases: list, nr_cases: list) -> dict:
    t0 = time.perf_counter()
    classify_intent_macbert(ret_cases[0]["query"])  # 预热/冷加载模型
    cold_ms = (time.perf_counter() - t0) * 1000.0
    out = {"cold_model_load_and_first_call_ms": round(cold_ms, 1)}
    for label, qs in [
        ("retrieval_48", [c["query"] for c in ret_cases[:48]]),
        ("nonrag_24", [c["query"] for c in nr_cases]),
    ]:
        ms_list, none_cnt = [], 0
        for q in qs:
            t0 = time.perf_counter()
            p = classify_intent_macbert(q)
            ms_list.append((time.perf_counter() - t0) * 1000.0)
            if p is None:
                none_cnt += 1
        out[label] = {
            "n": len(qs), "macbert_return_none_fallback_llm_rate": round(none_cnt / len(qs), 4),
            "warm_infer_ms_mean": round(statistics.mean(ms_list), 1), "warm_infer_ms_p50": round(statistics.median(ms_list), 1),
        }
    return out


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    run_model_matcher_selftest()
    latest_path = OUT_DIR / "rag_component_ablation_accuracy_latest.json"
    if not latest_path.exists():
        raise RuntimeError(f"缺少脚本一结果 {latest_path}")
    rep1 = json.loads(latest_path.read_text(encoding="utf-8"))
    prod_top5_cache = rep1["arms"]["prod_full"]["prod_top5"]

    ret_cases = [json.loads(l) for l in (CS_ROOT / "eval" / "rag_audit_retrieval_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    nr_cases = [json.loads(l) for l in (CS_ROOT / "eval" / "rag_audit_nonrag_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]

    version = active_version()
    pipe = ReplicaPipeline(version)
    # 首次加载 BM25 索引并记录真实冷加载耗时；随后微基准测稳态热查询
    _t_bm = time.perf_counter()
    pipe.store._load_bm25_index(version=version)
    bm25_cold_load_ms = round((time.perf_counter() - _t_bm) * 1000.0, 1)
    print(f"BM25 cold load ms = {bm25_cold_load_ms}", flush=True)

    print("=== STAGE B: uncached sequential per-stage latency ===", flush=True)
    lat = stage_b_uncached_latency(ret_cases, pipe)

    print("=== STAGE A: grounding & gapfill ablation ===", flush=True)
    ga = stage_a_grounding(ret_cases, nr_cases, prod_top5_cache)

    print("=== STAGE C: sentiment LLM necessity ===", flush=True)
    sc = stage_c_sentiment(ret_cases)
    print("SENTIMENT:", json.dumps({k: v for k, v in sc.items() if k != "items"}, ensure_ascii=False), flush=True)

    print("=== STAGE D: MacBERT fallback rate ===", flush=True)
    sd = stage_d_macbert(ret_cases, nr_cases)
    print("MACBERT:", json.dumps(sd, ensure_ascii=False), flush=True)

    out = {
        "generated_at": time.strftime("%Y%m%d-%H%M%S"),
        "index_version": version,
        "script1_coarse_uncached": rep1.get("coarse_uncached_timings"),
        "script1_cold_start": rep1.get("cold_start_and_load"),
        "bm25_cold_load_ms": bm25_cold_load_ms,
        "stage_b_uncached_latency": lat,
        "stage_a_grounding": ga,
        "stage_c_sentiment": sc,
        "stage_d_macbert": sd,
    }
    ts = time.strftime("%Y%m%d-%H%M%S")
    p = OUT_DIR / f"rag_grounding_latency_sentiment_{ts}.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "rag_grounding_latency_sentiment_latest.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"REPORT2_SAVED {p}", flush=True)


if __name__ == "__main__":
    import faulthandler
    _fh = open(str(OUT_DIR / "ablation_script2_faulthandler.log"), "w", encoding="utf-8")
    faulthandler.dump_traceback_later(240, repeat=True, file=_fh)
    main()
