"""RAG 组件消融实验（准确率矩阵 + 旧评测集复测 + 冷启动/粗召回无缓存耗时）。

设计纪律（针对评测真实性）：
1. 复刻线上 `_retrieve_queries` 主链各部件，带可插拔开关；启动时先跑 `prod_full` 与真实
   `ar._retrieve_queries` 的 Top-5 一致性 parity 校验，避免“自己复刻一条假链路”。
2. 远程 reranker 在准确率矩阵中做「同一候选池输入顺序完全相同 → 结果 memoize」以消除跨臂方差，
   但绝不用 memoize 耗时充当延迟；任何 fallback 到规则排序的结果不重试成功绝不入 memo，并计数。
3. 延迟数据只用：冷启动一次性加载耗时、顺序无缓存粗召回耗时（本脚本），以及后续脚本二的
   顺序无缓存逐阶段微基准。准确率矩阵并发运行的 wall time 一律不作为延迟报告。
4. 新检索题（120 条）按 5 个结构层分开统计，非检索/对抗陷阱（24 条）单独分母，绝不混入检索命中率。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CS_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CS_ROOT))
sys.path.insert(0, str(CS_ROOT / "scripts"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(CS_ROOT / ".env")
os.environ["RAG_SEARCH_CACHE_TTL"] = "0"  # 防止内部检索缓存跨臂污染
os.environ["RAG_STRICT"] = "1"  # 评测模式禁止 embedding 熔断后静默退化成纯关键词检索

from build_rag_audit_suite import norm, tok_in  # noqa: E402

from agent import agentic_rag as ar  # noqa: E402
from agent import rag_backend as rb  # noqa: E402
from agent.hybrid_rag import (  # noqa: E402
    HybridRetriever,
    RuleReranker,
    map_children_to_parents,
)
from agent.knowledge_graph import PostgresKnowledgeGraph, merge_evidence  # noqa: E402
from agent.pgvector_hybrid import _rrf_fuse_weighted  # noqa: E402
from agent.phone_catalog import build_chat_evidence_hits  # noqa: E402
from agent.remote_reranker import RemoteReranker  # noqa: E402

OUT_DIR = CS_ROOT / "eval" / "reports"
CKPT_DIR = OUT_DIR / "ablation_ckpt"
STRATA = ["A_template_spec", "B_paraphrase_lowlex", "C_near_model_confusion", "D_multi_aspect", "E_policy_and_negation"]

DEFAULT_CFG = {
    "branches": "hybrid",          # hybrid | dense | bm25
    "reranker": "remote",          # remote | rule | none
    "rerank_window": 0,            # 0 = rerank all coarse candidates (线上默认)
    "boost_weight": 0.3,           # _model_field_boost 权重（线上默认 0.3）
    "min_overlap": 0.04,           # RAG_MIN_LEXICAL_OVERLAP（线上默认 0.04）
    "min_rerank_score": 0.05,      # RAG_MIN_RERANK_SCORE（线上默认 0.05）
    "min_results": 3,              # RAG_MIN_RESULTS 兜底回填（线上默认 3）
    "parent_map": True,            # child -> parent 映射（线上默认开启）
    "catalog_prepend": True,       # build_chat_evidence_hits 目录卡前置（线上 retrieve 默认开启）
    "graph_mode": "supervisor",    # supervisor | legacy | off
    "top_k": 6,                    # _retrieve_queries 内部 top_k
    "top_k_mult": 4,               # 情绪 neutral baseline
}

ARMS = {
    "prod_full": {},
    "rule_rerank": {"reranker": "rule"},
    "no_rerank_rrf_as_is": {"reranker": "none"},  # 不换阈值，看直接替换的后果（量纲耦合）
    "no_rerank_rrf_clean": {"reranker": "none", "min_rerank_score": 0.0, "min_results": 0},
    "rerank_win_10": {"rerank_window": 10},
    "dense_only": {"branches": "dense"},
    "bm25_only": {"branches": "bm25"},
    "bm25_only_no_rr": {"branches": "bm25", "reranker": "none", "min_rerank_score": 0.0, "min_results": 0, "graph_mode": "off"},
    "dense_only_no_rr": {"branches": "dense", "reranker": "none", "min_rerank_score": 0.0, "min_results": 0, "graph_mode": "off"},
    "no_model_boost": {"boost_weight": 0.0},
    "no_overlap_gate": {"min_overlap": 0.0},
    "no_min_score_gate": {"min_rerank_score": 0.0},
    "backfill_off_only": {"min_results": 0},
    "no_gates_and_backfill": {"min_overlap": 0.0, "min_rerank_score": 0.0, "min_results": 0},
    "no_parent_map": {"parent_map": False},
    "no_catalog_prepend": {"catalog_prepend": False},
    "no_graph": {"graph_mode": "off"},
    "legacy_graph_2hop": {"graph_mode": "legacy"},
}

LEGACY_ARMS = {
    "prod_full": {},
    "rule_rerank": {"reranker": "rule"},
    "no_rerank_rrf_clean": {"reranker": "none", "min_rerank_score": 0.0, "min_results": 0},
    "dense_only": {"branches": "dense"},
    "bm25_only": {"branches": "bm25"},
    "no_graph": {"graph_mode": "off"},
    "no_catalog_prepend": {"catalog_prepend": False},
}

SUFFIX_NEG_LOOKAHEAD = r"(?!\s*(?:Pro|Max|Ultra|Fold|Flip|SE|至尊版|特别版|透明版)\b)(?![A-Za-z0-9])"


def brand_agnostic_core(model: str) -> str:
    m = re_sub(r"^(?:REDMI|Redmi|红米|Xiaomi|小米)\s*", "", model.strip())
    return m


def re_sub(pat: str, rep: str, s: str) -> str:
    import re
    return re.sub(pat, rep, s)


def model_pattern(model: str):
    import re
    core = brand_agnostic_core(model)
    # core 内空格允许弹性空白（如 "Note 18 Pro" 匹配 "Note18 Pro"）
    parts = [re.escape(p) for p in core.split()]
    body = r"\s*".join(parts)
    pat = rf"(?:(?:REDMI|Redmi|红米|Xiaomi|小米)\s*)?{body}{SUFFIX_NEG_LOOKAHEAD}"
    return re.compile(pat, re.IGNORECASE)


PATTERN_CACHE = {}


def model_identity_scope(item: dict) -> str:
    # title（目录卡含机型名）+ section（主题/段落）+ text 前 130 字符（我们的分块 breadcrumb【主题：...】固定在开头）
    # 刻意不把正文后段包含进来：对比表格正文会提到多个机型，不能把“在表里出现过”当成“该块专讲此机型”。
    return f"{item.get('title', '')}\n{item.get('section', '')}\n{str(item.get('text') or item.get('content') or '')[:130]}"


def matches_model(item: dict, model: str) -> bool:
    if model not in PATTERN_CACHE:
        PATTERN_CACHE[model] = model_pattern(model)
    return bool(PATTERN_CACHE[model].search(model_identity_scope(item)))


def run_model_matcher_selftest() -> None:
    def it(title, text):
        return {"title": title, "section": "", "text": text}
    assert matches_model(it("t", "【主题：REDMI Note 18 Pro（基础机型）】 电池 6000mAh"), "REDMI Note 18 Pro")
    assert not matches_model(it("t", "【主题：REDMI Note 18 Pro Max（基础机型）】 电池 7000mAh"), "REDMI Note 18 Pro")
    assert matches_model(it("t", "【主题：REDMI Note 18 Pro Max】 7000mAh"), "Note 18 Pro Max")
    assert not matches_model(it("t", "【主题：REDMI K100 Pro】 8500mAh"), "K100")
    assert matches_model(it("t", "【主题：REDMI K100】 8500mAh"), "REDMI K100")
    assert matches_model(it("REDMI Turbo 5｜机型资料卡", "电池"), "REDMI Turbo 5")
    assert not matches_model(it("t", "【主题：小米 17T】 参数"), "小米 17")
    assert not matches_model(it("t", "【主题：小米 15 Ultra 详细参数】 参数"), "小米 15")


class MemoRemoteReranker:
    """按 (query, pool chunk_id 序列) memoize 完整排序结果；slice top_n 与单次 top_n 调用数学等价（cross-encoder 对每对打分独立排序）。"""

    def __init__(self):
        self.rr = RemoteReranker.from_env(fallback=RuleReranker())
        self.memo: dict = {}
        self.lock = threading.Lock()
        self.stats = {"api_calls": 0, "memo_hits": 0, "fallback_retries": 0, "unresolved_fallbacks": 0, "uncached_call_ms": []}
        self._memo_pkl = CKPT_DIR / "remote_rerank_memo.pkl"
        if self._memo_pkl.exists():
            import pickle
            try:
                self.memo = pickle.loads(self._memo_pkl.read_bytes())
                print(f"Loaded {len(self.memo)} remote rerank memo entries from disk", flush=True)
            except Exception as exc:
                print(f"Ignore corrupt rerank memo cache: {exc}", flush=True)
        self._new_since_save = 0

    def _save_memo_locked(self) -> None:
        import pickle
        tmp = self._memo_pkl.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps(self.memo))
        tmp.replace(self._memo_pkl)
        self._new_since_save = 0

    def rerank(self, query: str, pool: list, top_n: int, use_memo: bool = True) -> list:
        key = (query, tuple(str(x.get("id") or x.get("chunk_id")) for x in pool))
        if use_memo:
            with self.lock:
                if key in self.memo:
                    self.stats["memo_hits"] += 1
                    return [dict(x) for x in self.memo[key][:top_n]]
        t0 = time.perf_counter()
        last_out = []
        ok = False
        for attempt in range(3):
            last_out = self.rr.rerank(query, [dict(x) for x in pool], top_n=len(pool))
            if last_out and all(h.get("reranker_provider") == "siliconflow" for h in last_out):
                ok = True
                break
            with self.lock:
                self.stats["fallback_retries"] += 1
            time.sleep(1.2 * (attempt + 1))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with self.lock:
            self.stats["api_calls"] += 1
            self.stats["uncached_call_ms"].append(round(elapsed_ms, 1))
            if not ok:
                self.stats["unresolved_fallbacks"] += 1
            if ok and use_memo:
                self.memo[key] = [dict(x) for x in last_out]
                self._new_since_save += 1
                if self._new_since_save >= 5:
                    self._save_memo_locked()
        return [dict(x) for x in last_out[:top_n]]


def active_version() -> str:
    rb._get_pg_search_fn()
    v = rb._cache["pg_store"].get_active_index_version()
    if not v:
        raise RuntimeError("get_active_index_version() returned None")
    return str(v)


class ReplicaPipeline:
    def __init__(self, version: str):
        self.version = version
        rb._get_pg_search_fn()  # 初始化并缓存线上 PgHybridStore
        self.store = rb._cache["pg_store"]
        self.parent_map = self.store.load_parent_map_versioned(version)
        self.rule = RuleReranker()
        self.rr = MemoRemoteReranker()
        self.kw_min_score = float(os.getenv("RAG_KW_MIN_SCORE", "0.01"))
        self.coarse_cache: dict[str, dict] = {}
        self.coarse_timing_rows: list[dict] = []
        self.embed_retry_events = {"retries": 0, "queries_with_retry": 0, "errors": []}
        self._coarse_pkl = CKPT_DIR / f"coarse_cache_{version}.pkl"
        if self._coarse_pkl.exists():
            import pickle
            try:
                saved = pickle.loads(self._coarse_pkl.read_bytes())
                for q, entry in saved.items():
                    self.coarse_cache[q] = entry["data"]
                    self.coarse_timing_rows.append(entry["timing"])
                print(f"Loaded {len(self.coarse_cache)} coarse entries from disk cache", flush=True)
            except Exception as exc:
                print(f"Ignore corrupt coarse cache: {exc}", flush=True)

    def coarse_build(self, query: str) -> dict:
        import random
        last_exc = None
        for attempt in range(4):
            try:
                t0 = time.perf_counter()
                qvec = self.store._query_embedding(query)
                if not qvec:
                    raise RuntimeError("query embedding returned None")
                t1 = time.perf_counter()
                vec50 = self.store._versioned_vector_search_qvec(qvec, 50, self.version)
                t2 = time.perf_counter()
                kw50 = self.store.versioned_keyword_search(query, top_k=50, index_version=self.version, kw_min_score=self.kw_min_score)
                t3 = time.perf_counter()
                if attempt > 0:
                    self.embed_retry_events["queries_with_retry"] += 1
                return {
                    "vec50": vec50, "kw50": kw50,
                    "embed_ms": (t1 - t0) * 1000.0, "vector_sql_ms": (t2 - t1) * 1000.0, "bm25_ms": (t3 - t2) * 1000.0,
                }
            except Exception as exc:
                last_exc = exc
                self.embed_retry_events["retries"] += 1
                self.embed_retry_events["errors"].append(f"{type(exc).__name__}: {str(exc)[:120]}")
                time.sleep(min(6.0, 1.5 * (attempt + 1)) + random.uniform(0, 0.5))
        raise RuntimeError(f"coarse_build failed after retries for query={query!r}: {last_exc}")

    def get_coarse(self, query: str) -> dict:
        if query in self.coarse_cache:
            return self.coarse_cache[query]
        built = self.coarse_build(query)
        self.coarse_cache[query] = built
        self.coarse_timing_rows.append({k: v for k, v in built.items() if k.endswith("_ms")})
        if len(self.coarse_cache) % 15 == 0:
            self._save_coarse_cache()
        return built

    def _save_coarse_cache(self) -> None:
        import pickle
        tmp = self._coarse_pkl.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps({q: {"data": d, "timing": {k: v for k, v in d.items() if k.endswith("_ms")}} for q, d in self.coarse_cache.items()}))
        tmp.replace(self._coarse_pkl)

    def make_pool(self, query: str, recall_k: int, branches: str, fresh: bool = False) -> tuple[list, dict]:
        if fresh:
            c = self.coarse_build(query)
        else:
            c = self.get_coarse(query)
        vec, kw = c["vec50"], c["kw50"]
        t0 = time.perf_counter()
        if branches == "dense":
            pool = [dict(x) for x in vec[:recall_k]]
        elif branches == "bm25":
            pool = [dict(x) for x in kw[:recall_k]]
        else:
            pool = _rrf_fuse_weighted(vec[:max(recall_k, 50)], kw[:max(recall_k, 50)], top_k=recall_k, k_vec=20, k_kw=60)
        rrf_ms = (time.perf_counter() - t0) * 1000.0
        return pool, {"embed_ms": c["embed_ms"], "vector_sql_ms": c["vector_sql_ms"] if branches != "bm25" else 0.0,
                      "bm25_ms": c["bm25_ms"] if branches != "dense" else 0.0, "rrf_fuse_ms": rrf_ms}

    def search_pool(self, query: str, cfg: dict, fresh: bool = False, use_memo: bool = True) -> tuple[list, dict]:
        tm: dict = {}
        recall_k = max(int(cfg["top_k"]) * int(cfg["top_k_mult"]), 20)
        pool, t_coarse = self.make_pool(query, recall_k, cfg["branches"], fresh=fresh)
        tm.update(t_coarse)

        t0 = time.perf_counter()
        window = int(cfg["rerank_window"]) or len(pool)
        rr_mode = cfg["reranker"]
        if rr_mode == "remote" and pool:
            reranked = self.rr.rerank(query, pool, window, use_memo=use_memo)
        elif rr_mode == "rule" and pool:
            reranked = self.rule.rerank(query, [dict(x) for x in pool], top_n=window)
        else:
            reranked = [dict(x) for x in pool[:window]]
            for r in reranked:
                r["rerank_score"] = float(r.get("score") or 0.0)
        tm["rerank_ms"] = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        for item in reranked:
            if "lexical_overlap" not in item:
                item["lexical_overlap"] = round(rb._gate_lexical_overlap(query, item), 6)
        if cfg["boost_weight"] > 0:
            for item in reranked:
                item["rerank_score"] = float(item.get("rerank_score", item.get("score", 0.0)) or 0.0) + rb._model_field_boost(query, item) * cfg["boost_weight"]
            reranked.sort(key=lambda x: float(x.get("rerank_score", 0.0) or 0.0), reverse=True)
        after_boost = list(reranked)
        if cfg["min_overlap"] > 0:
            reranked = [r for r in reranked if float(r.get("lexical_overlap", 0) or 0) >= cfg["min_overlap"]]
        n_after_overlap = len(reranked)
        if cfg["min_rerank_score"] > 0:
            reranked = [r for r in reranked if float(r.get("rerank_score", 0.0) or 0) >= cfg["min_rerank_score"]]
        n_after_score_gate = len(reranked)
        # 线上 RAG_MIN_RESULTS 兜底回填（原样复刻 rag_backend.py:810-836 逻辑）
        backfilled_ids = set()
        min_results = int(cfg["min_results"])
        if min_results > 0 and len(reranked) < min(int(cfg["top_k"]), min_results):
            target_n = min(int(cfg["top_k"]), min_results)
            top_score = max([float(r.get("rerank_score", r.get("score", 0)) or 0) for r in after_boost] or [0.0])
            floor = max(0.25 * top_score, cfg["min_rerank_score"])
            kept_ids = {str(r.get("id") or r.get("chunk_id")) for r in reranked}
            for cand in after_boost:
                cid = str(cand.get("id") or cand.get("chunk_id"))
                if cid in kept_ids:
                    continue
                sc = float(cand.get("rerank_score", cand.get("score", 0)) or 0)
                if sc >= floor:
                    reranked.append(dict(cand))
                    backfilled_ids.add(cid)
                    kept_ids.add(cid)
                    if len(reranked) >= target_n:
                        break
        for r in reranked:
            r["_backfilled"] = str(r.get("id") or r.get("chunk_id")) in backfilled_ids
        tm["boost_gates_backfill_ms"] = (time.perf_counter() - t0) * 1000.0

        t0 = time.perf_counter()
        if cfg["parent_map"]:
            mapped = map_children_to_parents(reranked, self.parent_map)
        else:
            seen, mapped = set(), []
            for r in reranked:
                key = str(r.get("id") or r.get("chunk_id") or id(r))
                if key in seen:
                    continue
                seen.add(key)
                mapped.append(dict(r))
        results = [HybridRetriever._normalize(r) for r in mapped[: int(cfg["top_k"])]]
        tm["parent_map_norm_ms"] = (time.perf_counter() - t0) * 1000.0
        stats = {
            "coarse_pool_n": len(pool), "after_boost_n": len(after_boost),
            "after_overlap_gate_n": n_after_overlap, "after_min_score_gate_n": n_after_score_gate,
            "backfilled_into_topk_n": sum(1 for x in results if x.get("_backfilled")),
        }
        # HybridRetriever._normalize 丢了自定义 _backfilled 字段，按 id 集合补标
        for r in results:
            r["_backfilled"] = str(r.get("id")) in {str(x.get("id") or x.get("chunk_id")) for x in reranked if x.get("_backfilled")}
        return results, {**tm, **stats}

    def retrieve_plus_catalog(self, query: str, cfg: dict, fresh: bool = False, use_memo: bool = True) -> tuple[list, dict]:
        results, tm = self.search_pool(query, cfg, fresh=fresh, use_memo=use_memo)
        top_k = int(cfg["top_k"])
        if cfg["catalog_prepend"]:
            t0 = time.perf_counter()
            extra = build_chat_evidence_hits(query, max_items=min(2, max(1, top_k)))
            tm["catalog_prepend_ms"] = (time.perf_counter() - t0) * 1000.0
            seen = {str(r.get("title")) for r in extra}
            merged = list(extra) + [r for r in results if str(r.get("title")) not in seen]
            merged = merged[: max(top_k, len(extra))]
        else:
            tm["catalog_prepend_ms"] = 0.0
            merged = results[:top_k]
        for m in merged:
            m.setdefault("_backfilled", False)
            m["_is_graph"] = False
        return merged, tm

    def retrieve_queries(self, raw_query: str, cfg: dict, fresh: bool = False, use_memo: bool = True) -> tuple[list, dict]:
        # 与线上 _retrieve_queries 相同的 typo 归一
        q = ar.apply_query_typos(raw_query) if hasattr(ar, "apply_query_typos") else raw_query
        for k, v in getattr(ar, "_QUERY_TYPO_MAP", {}).items():
            q = q.replace(k, v)
        base, tm = self.retrieve_plus_catalog(q, cfg, fresh=fresh, use_memo=use_memo)
        t0 = time.perf_counter()
        _base_ids = {str(x.get("id")) for x in base}
        if cfg["graph_mode"] == "off":
            merged = [dict(x) for x in base]
            graph_meta = {"graph_raw_hits": 0, "graph_extra_hops": 0, "graph_stop_reason": "off", "graph_used": False}
        elif cfg["graph_mode"] == "legacy":
            from agent.knowledge_graph import extract_entities
            ents = extract_entities(q)
            if ents:
                ghits = PostgresKnowledgeGraph().expand(q, tenant_id="default", max_hops=2, limit=5)
                merged = merge_evidence(base, ghits, limit=5)
                graph_meta = {"graph_raw_hits": len(ghits), "graph_extra_hops": 2, "graph_stop_reason": "legacy_fixed_2hop", "graph_used": bool(ghits)}
            else:
                merged = [dict(x) for x in base]
                graph_meta = {"graph_raw_hits": 0, "graph_extra_hops": 0, "graph_stop_reason": "no_entity", "graph_used": False}
        else:
            # 直接调用线上真实 _augment_with_graph（默认 GRAPH_SUPERVISOR_ENABLED=1 路径），确保完全对齐线上实体判断/merge_evidence
            stub_res = {"graph_entities": [], "graph_hits": 0, "graph_used": False, "graph_supervision": []}
            merged = ar._augment_with_graph(q, [dict(x) for x in base], stub_res, tenant_id="default")
            ghits_cnt = int(stub_res.get("graph_hits") or 0)
            traces = stub_res.get("graph_supervision") or []
            last_tr = traces[-1] if traces else {}
            graph_meta = {"graph_raw_hits": ghits_cnt, "graph_extra_hops": last_tr.get("extra_hops_used", 0),
                          "graph_stop_reason": last_tr.get("stop_reason", ""), "graph_used": bool(stub_res.get("graph_used"))}
        for x in merged:
            x["_is_graph"] = bool(x.get("graph_supplement"))

        # 与线上 _retrieve_queries:445-472 相同的去重、排序与图谱预留槽位逻辑
        seen, deduped = set(), []
        for h in merged:
            key = (str(h.get("id") or h.get("chunk_id") or h.get("title")), str(h.get("source") or ""))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(h)
        deduped.sort(key=lambda x: (1 if x.get("graph_supplement") else 0, -float(x.get("rerank_score") or x.get("score") or 0)))
        base_items = [x for x in deduped if not x.get("graph_supplement")]
        graph_items = [x for x in deduped if x.get("graph_supplement")]
        base_items.sort(key=lambda x: float(x.get("rerank_score") or x.get("score") or 0), reverse=True)
        chosen_graph = graph_items[:2]
        base_quota = max(3, 5 - len(chosen_graph))
        chosen_base = base_items[:base_quota]
        chosen_graph = chosen_graph[: max(0, 5 - len(chosen_base))]
        selected = (chosen_base + chosen_graph)[:5]
        tm["graph_ms"] = (time.perf_counter() - t0) * 1000.0
        graph_meta["graph_in_final_top5"] = sum(1 for x in selected if x.get("graph_supplement"))
        return selected, {**tm, **graph_meta}


# ── 指标函数 ────────────────────────────────────────────────

def group_satisfied(groups: list, text_norm: str) -> bool:
    return all(any(tok_in(tok, text_norm) for tok in group) for group in groups)


def req_satisfied_in_pool(req: dict, top_hits: list) -> bool:
    cand = [h for h in top_hits if (not req.get("model") or matches_model(h, req["model"]))]
    if not cand:
        return False
    src = req.get("source_contains")
    if src:
        cand_src = [h for h in cand if src in str(h.get("source") or "")]
        if cand_src:
            cand = cand_src
        else:
            return False
    blob = norm(" ".join(str(h.get("text") or h.get("content") or "") for h in cand))
    return group_satisfied(req["groups"], blob)


def context_groups_satisfied(req: dict, top_hits: list) -> bool:
    # 宽松口径：不看机型是否匹配（会把同屏表格或邻机型的数值也算命中），仅看整段 Top-K 文本里有没有这些词
    blob = norm(" ".join(str(h.get("text") or h.get("content") or "") for h in top_hits))
    if req.get("source_contains"):
        src_blob = norm(" ".join(str(h.get("text") or h.get("content") or "") for h in top_hits if req["source_contains"] in str(h.get("source") or "")))
        if src_blob and not group_satisfied(req["groups"], src_blob):
            return False
    return group_satisfied(req["groups"], blob)


def eval_retrieval_case(case: dict, top_hits: list) -> dict:
    reqs = case["requirements"]
    ctx_all = all(context_groups_satisfied(r, top_hits) for r in reqs)
    exact_all = all(req_satisfied_in_pool(r, top_hits) for r in reqs)

    def exact_at(k: int) -> bool:
        sub = top_hits[:k]
        return all(req_satisfied_in_pool(r, sub) for r in reqs)

    # 宽松命中但严格机型不命中 = 拿到的是兄弟机型/错机型的证据（误导风险）
    sibling_only = bool(ctx_all and not exact_all)
    return {
        "ctx_fact_hit_at5": ctx_all,
        "exact_model_fact_hit_at1": exact_at(1),
        "exact_model_fact_hit_at3": exact_at(3),
        "exact_model_fact_hit_at5": exact_all,
        "sibling_only_hit": sibling_only,
        "avg_ctx_chars": len(ar._build_context_string(top_hits)) if top_hits else 0,
        "graph_chunks_top5": sum(1 for h in top_hits if h.get("graph_supplement") or h.get("_is_graph")),
        "backfilled_chunks_top5": sum(1 for h in top_hits if h.get("_backfilled")),
        "final_topk_n": len(top_hits),
        "top5_scores": [round(float(h.get("rerank_score") or h.get("score") or 0), 4) for h in top_hits],
    }


def summarize_retrieval(rows: list[dict]) -> dict:
    def rate(key, sub):
        return round(sum(1 for r in sub if r[key]) / len(sub), 4) if sub else None
    out = {
        "n": len(rows),
        "ctx_fact_hit_at5": rate("ctx_fact_hit_at5", rows),
        "exact_model_fact_hit_at1": rate("exact_model_fact_hit_at1", rows),
        "exact_model_fact_hit_at3": rate("exact_model_fact_hit_at3", rows),
        "exact_model_fact_hit_at5": rate("exact_model_fact_hit_at5", rows),
        "sibling_only_hit_rate": rate("sibling_only_hit", rows),
        "avg_ctx_chars": round(statistics.mean(r["avg_ctx_chars"] for r in rows), 1) if rows else 0,
        "avg_graph_chunks_top5": round(statistics.mean(r["graph_chunks_top5"] for r in rows), 3) if rows else 0,
        "avg_backfilled_chunks_top5": round(statistics.mean(r["backfilled_chunks_top5"] for r in rows), 3) if rows else 0,
        "backfill_nonempty_turn_rate": round(sum(1 for r in rows if r["backfilled_chunks_top5"] > 0) / len(rows), 4) if rows else None,
        "avg_final_topk_n": round(statistics.mean(r["final_topk_n"] for r in rows), 2) if rows else 0,
        "empty_top5_rate": round(sum(1 for r in rows if r["final_topk_n"] == 0) / len(rows), 4) if rows else 0,
    }
    by_s = {}
    for s in STRATA:
        sub = [r for r in rows if r["stratum"] == s]
        by_s[s] = {
            "n": len(sub),
            "ctx_fact_hit_at5": rate("ctx_fact_hit_at5", sub),
            "exact_model_fact_hit_at5": rate("exact_model_fact_hit_at5", sub),
            "sibling_only_hit_rate": rate("sibling_only_hit", sub),
        }
    out["by_stratum"] = by_s
    return out


def kw_metrics(case: dict, hits: list) -> dict:
    kws = [k for k in (case.get("expected_doc_keywords") or []) if k and k != "None"]
    if not kws:
        return {"skip": True}
    top5 = hits[:5]
    any_hits, all_hits = 0, 0
    for rank, h in enumerate(top5, 1):
        hay = f"{h.get('title', '')} {h.get('section', '')} {h.get('text') or h.get('content') or ''}"
        hit_any = any(k in hay for k in kws)
        hit_all = all(k in hay for k in kws)
        if hit_any and not any_hits:
            any_hits = rank
        if hit_all and not all_hits:
            all_hits = rank
    srcs = [str(h.get("source") or "") for h in top5]
    exp_src = case.get("golden_context_ids") or case.get("expected_sources") or []
    src_hit = False
    if exp_src:
        src_hit = any(any(e in s or s in e for s in srcs if s) for e in exp_src)
    return {
        "skip": False, "kw_any_hit": bool(any_hits), "kw_any_rr": 1.0 / any_hits if any_hits else 0.0,
        "kw_all_hit": bool(all_hits), "kw_all_rr": 1.0 / all_hits if all_hits else 0.0,
        "source_hit": src_hit,
    }


def summarize_kw(rows: list[dict]) -> dict:
    valid = [r for r in rows if not r.get("skip")]
    if not valid:
        return {"n": 0}
    n = len(valid)
    return {
        "n": n,
        "kw_any_hit_at5": round(sum(r["kw_any_hit"] for r in valid) / n, 4),
        "kw_any_mrr_at5": round(sum(r["kw_any_rr"] for r in valid) / n, 4),
        "kw_all_hit_at5": round(sum(r["kw_all_hit"] for r in valid) / n, 4),
        "kw_all_mrr_at5": round(sum(r["kw_all_rr"] for r in valid) / n, 4),
        "source_hit_at5": round(sum(r["source_hit"] for r in valid) / n, 4),
    }


def compact_hit(h: dict, keep_text: bool = False) -> dict:
    d = {
        "id": h.get("id"), "title": h.get("title"), "section": h.get("section"), "source": h.get("source"),
        "rerank_score": h.get("rerank_score"), "score": h.get("score"),
        "lexical_overlap": h.get("lexical_overlap"), "parent_id": h.get("parent_id"),
        "_backfilled": bool(h.get("_backfilled")), "_is_graph": bool(h.get("graph_supplement") or h.get("_is_graph")),
    }
    if keep_text:
        d["text"] = str(h.get("text") or h.get("content") or "")
        d["content"] = d["text"]
    return d


ONLINE_NONRAG_CACHE: dict = {}
ONLINE_NONRAG_LOCK = threading.Lock()


def online_nonrag_once(q: str) -> dict:
    with ONLINE_NONRAG_LOCK:
        if q in ONLINE_NONRAG_CACHE:
            return ONLINE_NONRAG_CACHE[q]
    gate_skip = bool(rb.should_skip_retrieval(q))
    gate_ood = bool(rb.is_out_of_domain_query(q))
    online_hits = rb.retrieve(q, top_k=5) or []
    val = {"gate_skip": gate_skip, "gate_ood": gate_ood, "online_top5_n": len(online_hits)}
    with ONLINE_NONRAG_LOCK:
        ONLINE_NONRAG_CACHE[q] = val
    return val


def run_arm_over_cases(pipe: ReplicaPipeline, arm_name: str, cfg_override: dict, cases: list, mode: str) -> dict:
    cfg = {**DEFAULT_CFG, **cfg_override}
    out_rows, raw_top5 = [], {}

    def one(c):
        t0 = time.perf_counter()
        selected, info = pipe.retrieve_queries(c["query"], cfg)
        wall_ms = (time.perf_counter() - t0) * 1000.0
        return c, selected, info, wall_ms

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(one, c) for c in cases]
        for fut in as_completed(futs):
            c, selected, info, wall_ms = fut.result()
            if mode == "retrieval":
                r = eval_retrieval_case(c, selected)
                r["id"] = c["id"]
                r["stratum"] = c["stratum"]
                out_rows.append(r)
            elif mode == "nonrag":
                q = c["query"]
                onl = online_nonrag_once(q)
                out_rows.append({
                    "id": c["id"], "kind": c["kind"], "query": q,
                    "gate_skip": onl["gate_skip"], "gate_ood": onl["gate_ood"],
                    "gate_blocked": onl["gate_skip"] or onl["gate_ood"],
                    "replica_top5_nonempty": len(selected) > 0,
                    "online_top5_n": onl["online_top5_n"],
                    "online_nonempty_after_gate": onl["online_top5_n"] > 0,
                    "backfilled_chunks_top5": sum(1 for h in selected if h.get("_backfilled")),
                    "wall_ms_not_for_latency": wall_ms,
                })
            elif mode == "legacy":
                m = kw_metrics(c, selected)
                m["id"] = c.get("id")
                m["difficulty"] = c.get("difficulty", "")
                m["multi_hop"] = bool(c.get("multi_hop", False))
                m["rag_expected"] = c.get("rag_expected", True)
                out_rows.append(m)
            raw_top5[c.get("id", c["query"])] = {
                "hits": [compact_hit(h, keep_text=(arm_name == "prod_full")) for h in selected],
                "info": info,
            }
    result = {"arm": arm_name, "cfg": cfg, "raw_top5": raw_top5}
    if mode == "retrieval":
        result["metrics"] = summarize_retrieval(out_rows)
    elif mode == "nonrag":
        by_k = {}
        for kind in sorted({r["kind"] for r in out_rows}):
            sub = [r for r in out_rows if r["kind"] == kind]
            by_k[kind] = {
                "n": len(sub),
                "rule_gate_block_rate": round(sum(r["gate_blocked"] for r in sub) / len(sub), 4),
                "online_nonempty_after_gate_rate": round(sum(r["online_nonempty_after_gate"] for r in sub) / len(sub), 4),
                "avg_online_top5_n": round(statistics.mean(r["online_top5_n"] for r in sub), 2),
            }
        result["metrics"] = {
            "overall_rule_gate_block_rate": round(sum(r["gate_blocked"] for r in out_rows) / len(out_rows), 4),
            "overall_online_nonempty_rate": round(sum(r["online_nonempty_after_gate"] for r in out_rows) / len(out_rows), 4),
            "by_kind": by_k, "items": out_rows,
        }
    elif mode == "legacy":
        result["metrics_overall"] = summarize_kw(out_rows)
        hard_tagged = [r for r in out_rows if r.get("difficulty") == "hard"]
        if hard_tagged:
            result["hard22_metrics"] = summarize_kw(hard_tagged)
        mh = [r for r in out_rows if r.get("multi_hop")]
        if mh:
            result["multi_hop_flag_metrics"] = summarize_kw(mh)
    return result


def audit_legacy_static() -> dict:
    ret_path = CS_ROOT / "eval" / "retrieval_eval.jsonl"
    rows = [json.loads(l) for l in ret_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    qmap = {}
    for r in rows:
        qmap.setdefault(r["query"], set()).add((bool(r.get("rag_expected")), tuple(r.get("expected_doc_keywords") or [])))
    dup_queries = {q: v for q, v in Counter(r["query"] for r in rows).items() if v > 1}
    contradictory = {q: sorted([list(x) for x in s], key=str) for q, s in qmap.items() if len({x[0] for x in s}) > 1}
    clean = [r for r in rows if r.get("rag_expected") is True and r.get("expected_doc_keywords") and r["expected_doc_keywords"] != ["None"]]
    in_q = sum(1 for r in clean if any(k in r["query"] for k in r["expected_doc_keywords"]))
    all_in_q = sum(1 for r in clean if all(k in r["query"] for k in r["expected_doc_keywords"]))
    cats = Counter(r.get("category") for r in rows)
    qlens = [len(r["query"]) for r in rows]

    hard_rows = [json.loads(l) for l in (CS_ROOT / "eval" / "rag_eval_hard.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    tagged_hard = [r for r in hard_rows if r.get("difficulty") == "hard"]
    mh = [r for r in tagged_hard if r.get("multi_hop")]
    return {
        "retrieval_eval": {
            "total_rows": len(rows), "rag_expected_true": sum(1 for r in rows if r.get("rag_expected") is True),
            "rag_expected_false": sum(1 for r in rows if r.get("rag_expected") is False),
            "placeholder_None_keywords": sum(1 for r in rows if r.get("expected_doc_keywords") == ["None"]),
            "duplicate_query_texts": len(dup_queries), "contradictory_rag_expected_queries": contradictory,
            "category_count": len(cats), "categories_with_le_2_items": sum(1 for v in cats.values() if v <= 2),
            "clean_positive_rows": len(clean),
            "clean_kw_in_query_any_rate": round(in_q / len(clean), 4),
            "clean_kw_in_query_all_rate": round(all_in_q / len(clean), 4),
            "query_len_min_mean_max": [min(qlens), round(statistics.mean(qlens), 2), max(qlens)],
        },
        "rag_eval_hard": {
            "total_rows": len(hard_rows), "unique_queries": len({r["query"] for r in hard_rows}),
            "tagged_hard_rows": len(tagged_hard), "untagged_rows": len(hard_rows) - len(tagged_hard),
            "multi_hop_true_rows": len(mh),
            "multi_hop_non_multihop_examples": [{"id": r.get("id"), "query": r["query"], "keywords": r.get("expected_doc_keywords")} for r in mh if r.get("id") in {"hard-mobile-020", "hard-mobile-021", "hard-mobile-022"}],
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CKPT_DIR.mkdir(parents=True, exist_ok=True)
    run_model_matcher_selftest()

    ts = time.strftime("%Y%m%d-%H%M%S")
    version = active_version()
    print(f"ACTIVE INDEX VERSION = {version}", flush=True)

    t_init = time.perf_counter()
    pipe = ReplicaPipeline(version)
    cold_parent_ms = (time.perf_counter() - t_init) * 1000.0

    # 冷启动 BM25 索引构建耗时（首次调用）
    bm25_load_note = ""
    try:
        bm25_store = getattr(pipe.store, "_bm25_indexes", {})
        bm25_was_loaded = version in bm25_store if isinstance(bm25_store, dict) else False
        t0 = time.perf_counter()
        pipe.store._load_bm25_index(version)
        bm25_load_ms = (time.perf_counter() - t0) * 1000.0
    except Exception as exc:
        bm25_was_loaded = None
        bm25_load_ms = -1.0
        bm25_load_note = f"{type(exc).__name__}: {exc}"

    # 目录卡 DB 加载是否每次查库（连续 3 次无缓存计时）
    catalog_load_calls_ms = []
    from agent.phone_catalog import load_items
    for _ in range(3):
        t0 = time.perf_counter()
        items = load_items(prefer_db=True)
        catalog_load_calls_ms.append(round((time.perf_counter() - t0) * 1000.0, 2))

    ret_cases = [json.loads(l) for l in (CS_ROOT / "eval" / "rag_audit_retrieval_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    nr_cases = [json.loads(l) for l in (CS_ROOT / "eval" / "rag_audit_nonrag_v1.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    legacy_all = [json.loads(l) for l in (CS_ROOT / "eval" / "retrieval_eval.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    legacy_clean115 = [r for r in legacy_all if r.get("rag_expected") is True and r.get("expected_doc_keywords") and r["expected_doc_keywords"] != ["None"]]
    legacy_hard22 = [json.loads(l) for l in (CS_ROOT / "eval" / "rag_eval_hard.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    legacy_hard22 = [r for r in legacy_hard22 if r.get("difficulty") == "hard"]

    if args.smoke:
        ret_cases = ret_cases[:3]
        legacy_clean115 = legacy_clean115[:2]

    # 预构建粗召回缓存（无缓存顺序执行，记录每查询真实 embed/vector_sql/bm25 耗时；BM25 已在上面预热索引加载）
    all_queries = sorted({c["query"] for c in ret_cases + nr_cases + legacy_clean115 + legacy_hard22})
    t0 = time.perf_counter()
    for i, q in enumerate(all_queries, 1):
        pipe.get_coarse(q)
        if i % 20 == 0:
            print(f"coarse warmup {i}/{len(all_queries)} elapsed={(time.perf_counter()-t0):.1f}s cached_total={len(pipe.coarse_cache)}", flush=True)
    pipe._save_coarse_cache()
    coarse_warm_s = time.perf_counter() - t0
    all_t = list(pipe.coarse_timing_rows)
    coarse_stats = {
        "n_queries_uncached_sequential": len(all_t),
        "warm_total_s_this_process": round(coarse_warm_s, 2),
    }
    for key in ("embed_ms", "vector_sql_ms", "bm25_ms"):
        vals = sorted(r[key] for r in all_t)
        coarse_stats[key] = {"mean": round(statistics.mean(vals), 1), "p50": round(statistics.median(vals), 1), "p95": round(vals[int(len(vals) * 0.95) - 1], 1)} if vals else {}
    coarse_stats["embed_retry_events"] = pipe.embed_retry_events
    print("Coarse uncached timings:", json.dumps(coarse_stats), flush=True)

    # Parity check：分两层校验——(A) 基础检索复刻 retrieve_plus_catalog vs 线上 rb.retrieve(q, top_k=6)；
    # (B) 含图谱完整复刻 retrieve_queries vs 线上真实 ar._retrieve_queries([q], res, ...)
    parity_rows = []
    sample_for_parity = ret_cases[:8]
    for c in sample_for_parity:
        cfg = dict(DEFAULT_CFG)
        base_rep, _ = pipe.retrieve_plus_catalog(c["query"], cfg)
        real_base = rb.retrieve(c["query"], top_k=6) or []
        base_ids = [str(h.get("id")) for h in base_rep]
        rbase_ids = [str(h.get("id")) for h in real_base]
        base_iou = len(set(base_ids) & set(rbase_ids)) / max(1, len(set(base_ids) | set(rbase_ids)))

        rep_top, _ = pipe.retrieve_queries(c["query"], cfg)
        res_stub = {"queries_tried": [], "graph_hits": 0, "graph_used": False, "graph_entities": [], "graph_supervision": []}
        real_top = ar._retrieve_queries([c["query"]], res_stub, tenant_id="default")
        rep_ids = [str(h.get("id")) for h in rep_top]
        real_ids = [str(h.get("id")) for h in real_top]
        overlap = len(set(rep_ids) & set(real_ids)) / max(1, len(set(rep_ids) | set(real_ids)))
        parity_rows.append({"query": c["query"], "base_iou": round(base_iou, 3), "iou_top5": round(overlap, 3), "exact_order_match": rep_ids == real_ids,
                            "rep_n": len(rep_ids), "real_n": len(real_ids)})
        print(f"PARITY {c['query'][:24]}: base_iou={base_iou:.2f} full_iou={overlap:.2f} exact_order={rep_ids == real_ids}", flush=True)

    # 跑主消融矩阵
    arm_results = {}
    arms_to_run = {"prod_full": {}}
    arms_to_run.update(ARMS)
    for name, override in arms_to_run.items():
        ckpt_path = CKPT_DIR / f"{name}_smoke.json" if args.smoke else CKPT_DIR / f"{name}.json"
        if not args.smoke and ckpt_path.exists():
            print(f"Resume from checkpoint: {name}", flush=True)
            arm_results[name] = json.loads(ckpt_path.read_text(encoding="utf-8"))
            continue
        t0 = time.perf_counter()
        r_new = run_arm_over_cases(pipe, name, override, ret_cases, "retrieval")
        r_nr = run_arm_over_cases(pipe, name, override, nr_cases, "nonrag")
        r_leg = run_arm_over_cases(pipe, name, override, legacy_clean115, "legacy")
        # hard22 只对部分关键臂复测，避免冗余
        r_hard = run_arm_over_cases(pipe, name, override, legacy_hard22, "legacy") if name in LEGACY_ARMS or name in {"no_parent_map", "backfill_off_only", "no_model_boost", "bm25_only_no_rr"} else {}
        merged = {
            "arm": name, "cfg": r_new["cfg"],
            "retrieval_metrics": r_new["metrics"],
            "nonrag_metrics": r_nr["metrics"],
            "legacy115_metrics": r_leg["metrics_overall"],
            "legacy_hard22_metrics": r_hard.get("metrics_overall"),
            "legacy_hard22_multi_hop_metrics": r_hard.get("multi_hop_flag_metrics"),
            "prod_top5": r_new["raw_top5"] if name == "prod_full" else None,
            "new_nonrag_top5_counts": {k: len(v["hits"]) for k, v in r_nr["raw_top5"].items()},
        }
        arm_results[name] = merged
        ckpt_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        with pipe.rr.lock:
            pipe.rr._save_memo_locked()
        m = merged["retrieval_metrics"]
        print(f"[ARM {name}] elapsed={time.perf_counter()-t0:.1f}s exact_model_hit@5={m['exact_model_fact_hit_at5']} ctx_hit@5={m['ctx_fact_hit_at5']} empty_rate={m['empty_top5_rate']} ctx_chars={m['avg_ctx_chars']} by_stratum_exact={ {s: v['exact_model_fact_hit_at5'] for s, v in m['by_stratum'].items()} }", flush=True)
        print(f"   legacy115 any/all={merged['legacy115_metrics']['kw_any_hit_at5']}/{merged['legacy115_metrics']['kw_all_hit_at5']} hard22 any/all={(merged['legacy_hard22_metrics'] or {}).get('kw_any_hit_at5')}/{(merged['legacy_hard22_metrics'] or {}).get('kw_all_hit_at5')}", flush=True)
        print(f"   nonrag overall_nonempty={merged['nonrag_metrics']['overall_online_nonempty_rate']} by_kind={ {k: (v['rule_gate_block_rate'], v['online_nonempty_after_gate_rate']) for k, v in merged['nonrag_metrics']['by_kind'].items()} }", flush=True)

    report = {
        "generated_at": ts, "index_version": version, "mode": "smoke" if args.smoke else "full",
        "legacy_static_audit": audit_legacy_static(),
        "cold_start_and_load": {
            "parent_map_init_ms": round(cold_parent_ms, 1),
            "parent_map_entries": len(pipe.parent_map),
            "bm25_index_already_loaded_before_cold_check": bm25_was_loaded,
            "bm25_index_load_call_ms": round(bm25_load_ms, 1),
            "bm25_load_note": bm25_load_note,
            "catalog_load_items_3_consecutive_ms": catalog_load_calls_ms,
            "catalog_items_count": len(items),
        },
        "coarse_uncached_timings": coarse_stats,
        "parity_check_prod_full_vs_real_retrieve_queries": parity_rows,
        "remote_reranker_memo_stats": pipe.rr.stats,
        "arms": arm_results,
    }
    out_path = OUT_DIR / f"rag_component_ablation_accuracy_{ts}{'_smoke' if args.smoke else ''}.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    # 固定软链接式 latest 文件供脚本二读取（保留时间戳原件）
    if not args.smoke:
        (OUT_DIR / "rag_component_ablation_accuracy_latest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"REPORT_SAVED {out_path}", flush=True)
    print("REMOTE_RR_STATS", json.dumps({k: v for k, v in pipe.rr.stats.items() if k != "uncached_call_ms"}), flush=True)


if __name__ == "__main__":
    import faulthandler
    _fh_path = OUT_DIR / "ablation_script1_faulthandler.log"
    _fh = open(_fh_path, "w", encoding="utf-8")
    faulthandler.dump_traceback_later(240, repeat=True, file=_fh)
    main()
