"""Graph evidence sufficiency supervisor (早停与有限补跳监督器).

Goal: stop hopping when collected graph evidence is already sufficient for the
question, and only take 1–2 extra hops when it is not — instead of blindly
running a fixed 2-hop traversal on every query.  This reduces graph noise (hub
entities dragging in unrelated specs/after-sales chunks) while keeping explicit
safety bounds:

* Always starts with at most 1 initial hop (0 if no seed entity is found).
* Extra hops are capped by ``max_extra_hops`` (default 2, i.e. <= 3 total hops).
* Stops early on: evidence sufficiency, frontier exhaustion, or zero/low marginal
  novelty (new relations per hop below threshold -> diminishing returns).
* Only returns graph hits relevant to query entities AND asked aspects, with
  greedy aspect-diverse selection so one aspect does not crowd out the others.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# (triggers_in_query, evidence_regex_in_graph_text)
ASPECT_RULES: dict[str, tuple[tuple[str, ...], str]] = {
    "battery": (("电池", "续航", "电量", "mah"), r"电池|续航|mah|电量"),
    "charging": (("充电", "快充"), r"充电|快充|有线充|无线充|\d{2,3}\s*w\b"),
    "price": (("价格", "多少钱", "售价", "起售", "优惠", "预算", "便宜", "贵不贵", "价位", "到手价"), r"价格|售价|起售价|首销价|首销优惠|\d{3,5}\s*元"),
    "soc": (("处理器", "芯片", "soc", "性能", "骁龙", "天玑", "跑分"), r"骁龙|天玑|处理器|芯片|soc"),
    "screen": (("屏幕", "刷新率", "分辨率", "亮度", "直屏", "曲屏"), r"屏幕|显示屏|oled|lcd|nit|尼特|刷新率|hz|分辨率|英寸"),
    "camera": (("相机", "拍照", "像素", "摄像头", "长焦", "影像", "徕卡", "拍摄"), r"相机|像素|摄像头|长焦|广角|主摄|徕卡|影像|万"),
    "memory": (("内存", "存储", "运存", "闪存", "多大容量", "几个g", "ufs"), r"内存|存储|运存|闪存|\d+\s*gb|\d+\s*tb|ufs"),
    "warranty": (("保修", "质保", "售后", "保多久"), r"保修|质保|三包|售后|延保"),
    "refund": (("退货", "退款", "换货", "七天无理由"), r"退货|退款|换货|无理由"),
    "shipping": (("物流", "发货", "几天到", "快递", "配送"), r"物流|发货|快递|配送|送达"),
}


def query_aspects(query: str) -> dict[str, str]:
    """Return {aspect_name: evidence_regex} for aspects explicitly asked in query."""
    q = (query or "").lower()
    out: dict[str, str] = {}
    for name, (triggers, pattern) in ASPECT_RULES.items():
        if any(t in q for t in triggers):
            out[name] = pattern
    return out


def _hit_evidence_text(hit: Mapping[str, Any]) -> str:
    ev = hit.get("graph_evidence") or {}
    if not isinstance(ev, Mapping):
        ev = {}
    return " ".join([
        str(ev.get("subject") or ""), str(ev.get("object") or ""),
        str(ev.get("quote") or ""), str(hit.get("text") or hit.get("content") or ""),
    ]).lower()


def _seed_in_hit(hit: Mapping[str, Any], seeds: Sequence[str]) -> bool:
    ev = hit.get("graph_evidence") or {}
    ev = ev if isinstance(ev, Mapping) else {}
    subj = str(ev.get("subject") or "")
    obj = str(ev.get("object") or "")
    quote = str(ev.get("quote") or "")
    text = str(hit.get("text") or hit.get("content") or "")
    for s in seeds:
        if s and (s == subj or s == obj or s.lower() in quote.lower() or s.lower() in text.lower()):
            return True
    return False


_PURE_ASPECT_LABELS = frozenset({
    "电池", "充电", "保修", "退换货", "屏幕", "相机", "处理器", "内存", "存储",
    "发票", "WiFi", "蓝牙", "莱卡镜头",
})


def is_relevant_graph_hit(
    query: str,
    hit: Mapping[str, Any],
    seeds: Sequence[str],
    aspects: Mapping[str, str] | None = None,
) -> bool:
    """A graph hit must link a primary anchor (model/topic, not a bare aspect label
    like '保修' or '电池' when a model anchor exists) AND its supporting text
    must cover at least one asked aspect when aspects are specified."""
    aspects = dict(aspects if aspects is not None else query_aspects(query))
    ev = hit.get("graph_evidence") or {}
    ev = ev if isinstance(ev, Mapping) else {}
    subj = str(ev.get("subject") or "")
    obj = str(ev.get("object") or "")
    quote = str(ev.get("quote") or "")
    body = str(hit.get("text") or hit.get("content") or quote)
    primary_anchors = [s for s in seeds if s not in _PURE_ASPECT_LABELS] or list(seeds)

    anchor_linked = False
    for s in primary_anchors:
        if not s:
            continue
        if s == subj or s == obj or s.lower() in quote.lower() or s.lower() in body.lower():
            anchor_linked = True
            break
    if not anchor_linked:
        return False
    if not aspects:
        return True

    text_blob = (quote + " " + body) if (quote or body) else f"{subj} {obj}"
    return any(re.search(pat, text_blob, re.I) for pat in aspects.values())


def _dedup_key(hit: Mapping[str, Any]) -> tuple[str, str]:
    ev = hit.get("graph_evidence") or {}
    ev = ev if isinstance(ev, Mapping) else {}
    cid = str(hit.get("id") or hit.get("chunk_id") or "")
    rid = str(ev.get("relation_id") or "")
    return (cid, rid)


def select_relevant_graph_hits(
    query: str,
    pool: Iterable[Mapping[str, Any]],
    *,
    limit: int = 3,
    seeds: Sequence[str] | None = None,
    aspects: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Filter out noise and select up to ``limit`` aspect-diverse graph hits."""
    from .knowledge_graph import extract_entities

    seeds = list(seeds if seeds is not None else extract_entities(query))
    aspects = dict(aspects if aspects is not None else query_aspects(query))
    relevant: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for item in pool or []:
        if not isinstance(item, Mapping):
            continue
        key = _dedup_key(item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        if is_relevant_graph_hit(query, item, seeds, aspects):
            relevant.append(dict(item))

    def quality(h: Mapping[str, Any]) -> tuple[int, float, int]:
        ev = h.get("graph_evidence") or {}
        ev = ev if isinstance(ev, Mapping) else {}
        pred = str(ev.get("predicate") or "related_to")
        pred_rank = 1 if pred != "related_to" else 0
        seed_exact = sum(1 for s in seeds if s in (str(ev.get("subject")), str(ev.get("object"))))
        hop = int(h.get("graph_hop") or 1)
        return (pred_rank, float(seed_exact) - 0.1 * hop, -hop)

    relevant.sort(key=quality, reverse=True)

    # Greedy aspect-diverse pass: one best hit per requested aspect first.
    # Prefer hits whose SPECIFIC quote/object supports the aspect (not a chunk
    # that merely mentions the aspect somewhere far away in its body text).
    chosen: list[dict[str, Any]] = []
    chosen_keys: set[tuple[str, str]] = set()
    for pat in aspects.values():
        rx = re.compile(pat, re.I)
        picked = False
        for h in relevant:
            if _dedup_key(h) in chosen_keys:
                continue
            ev = h.get("graph_evidence") or {}
            ev = ev if isinstance(ev, Mapping) else {}
            local_blob = f"{ev.get('object') or ''} {ev.get('quote') or ''}"
            if rx.search(local_blob):
                chosen.append(h)
                chosen_keys.add(_dedup_key(h))
                picked = True
                break
        if not picked:
            for h in relevant:
                if _dedup_key(h) not in chosen_keys and rx.search(_hit_evidence_text(h)):
                    chosen.append(h)
                    chosen_keys.add(_dedup_key(h))
                    break
        if len(chosen) >= max(1, limit):
            break
    if len(chosen) < limit:
        for h in relevant:
            if _dedup_key(h) not in chosen_keys:
                chosen.append(h)
                chosen_keys.add(_dedup_key(h))
            if len(chosen) >= limit:
                break
    return chosen[: max(0, int(limit))]


def assess_graph_sufficiency(
    query: str,
    graph_hits: Sequence[Mapping[str, Any]],
    *,
    seeds: Sequence[str] | None = None,
    aspects: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate whether collected (already relevant) graph evidence is sufficient.

    Sufficient iff:
    * all explicitly asked aspects are covered by graph evidence (or no specific
      aspect is asked and at least one relevant relation exists), and
    * entity anchor coverage >= 0.5 (or only 1 seed entity), and
    * at least one distinct relation is present.
    """
    from .knowledge_graph import extract_entities

    seeds = list(seeds if seeds is not None else extract_entities(query))
    aspects = dict(aspects if aspects is not None else query_aspects(query))
    combined_text = " ".join(_hit_evidence_text(h) for h in graph_hits)
    covered = [name for name, pat in aspects.items() if re.search(pat, combined_text, re.I)]
    missing = [name for name in aspects if name not in covered]
    aspect_coverage = (len(covered) / len(aspects)) if aspects else (1.0 if graph_hits else 0.0)

    ev_subj_obj = []
    for h in graph_hits:
        ev = h.get("graph_evidence") or {}
        ev = ev if isinstance(ev, Mapping) else {}
        ev_subj_obj.extend([str(ev.get("subject") or ""), str(ev.get("object") or "")])
    if seeds:
        anchored = sum(1 for s in seeds if s in ev_subj_obj or s.lower() in combined_text)
        anchor_coverage = anchored / len(seeds)
    else:
        anchor_coverage = 0.0

    distinct_relations = {
        str((h.get("graph_evidence") or {}).get("relation_id") or _dedup_key(h))
        for h in graph_hits if isinstance(h, Mapping)
    }
    relation_count = len(distinct_relations)
    min_anchors = 0.5 if len(seeds) > 1 else 0.0
    sufficient = (
        relation_count >= 1
        and aspect_coverage >= 1.0
        and (anchor_coverage >= min_anchors or len(seeds) <= 1)
    )
    score = round(
        0.5 * aspect_coverage
        + 0.3 * min(1.0, anchor_coverage)
        + 0.2 * min(1.0, relation_count / 2.0),
        4,
    )
    return {
        "sufficient": sufficient,
        "score": score,
        "aspect_coverage": round(aspect_coverage, 4),
        "anchor_coverage": round(anchor_coverage, 4),
        "covered_aspects": covered,
        "missing_aspects": missing,
        "relation_count": relation_count,
    }


def retrieve_supervised_graph(
    query: str,
    *,
    tenant_id: str = "default",
    limit: int = 3,
    max_extra_hops: int = 2,
    store: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run bounded 1-hop steps governed by the sufficiency supervisor.

    Returns ``(graph_hits_for_merge, trace_dict)``.  ``graph_hits_for_merge`` never
    exceeds ``limit`` and contains only deduplicated, aspect-relevant grounded
    chunks.  ``trace_dict`` records why it stopped and per-hop marginal novelty.
    """
    if store is None:
        from .knowledge_graph import PostgresKnowledgeGraph
        store = PostgresKnowledgeGraph()

    max_extra = max(0, min(3, int(max_extra_hops)))
    max_frontier_size = max(2, int(os.getenv("GRAPH_SUPERVISOR_MAX_FRONTIER", "8")))

    from .knowledge_graph import extract_entities
    seeds = extract_entities(query)
    aspects = query_aspects(query)

    base_trace: dict[str, Any] = {
        "enabled": True,
        "seeds": list(seeds),
        "required_aspects": sorted(aspects.keys()),
        "hops_used": 0,
        "extra_hops_used": 0,
        "max_extra_hops": max_extra,
        "stop_reason": "",
        "sufficient": False,
        "per_hop": [],
    }
    if not seeds:
        base_trace["stop_reason"] = "no_seed_entities"
        return [], base_trace

    current_frontier: list[str] = list(seeds)
    visited: set[str] = set(seeds)
    seen_relations: set[str] = set()
    pool: dict[tuple[str, str], dict[str, Any]] = {}
    per_hop: list[dict[str, Any]] = []
    last_assess: dict[str, Any] = {}

    for hop_idx in range(1 + max_extra):  # hop 1 initial, hop 2..N conditional extras
        raw_hits, neighbors = store.expand_step(
            current_frontier, tenant_id=tenant_id, limit=max(40, len(current_frontier) * 12)
        )
        tagged: list[dict[str, Any]] = []
        hop_relations: set[str] = set()
        for h in raw_hits or []:
            item = dict(h)
            item["graph_hop"] = hop_idx + 1
            ev = item.get("graph_evidence") or {}
            rid = str(ev.get("relation_id") or "") if isinstance(ev, Mapping) else ""
            if rid:
                hop_relations.add(rid)
            pool[_dedup_key(item)] = item
            tagged.append(item)

        new_rel_count = len(hop_relations - seen_relations)
        novel_ratio = (new_rel_count / len(hop_relations)) if hop_relations else 0.0
        seen_relations.update(hop_relations)

        all_relevant = select_relevant_graph_hits(query, pool.values(), limit=len(pool), seeds=seeds, aspects=aspects)
        last_assess = assess_graph_sufficiency(query, all_relevant, seeds=seeds, aspects=aspects)
        per_hop.append({
            "hop": hop_idx + 1,
            "frontier_size": len(current_frontier),
            "relations_seen": len(hop_relations),
            "new_relations": new_rel_count,
            "novel_ratio": round(novel_ratio, 3),
            "relevant_pool_count": len(all_relevant),
            "sufficient": bool(last_assess["sufficient"]),
        })

        if last_assess["sufficient"]:
            base_trace["stop_reason"] = "sufficient_after_hop1" if hop_idx == 0 else "sufficient_after_extra_hop"
            break
        if hop_idx >= max_extra:
            base_trace["stop_reason"] = "max_extra_hops_reached"
            break

        next_frontier = [n for n in (neighbors or []) if n not in visited][:max_frontier_size]
        if not next_frontier:
            base_trace["stop_reason"] = "frontier_exhausted"
            break
        if not hop_relations or novel_ratio < 0.1:
            # Diminishing returns: another hop would mostly re-fetch the same triples.
            base_trace["stop_reason"] = "low_novelty"
            break
        visited.update(current_frontier)
        visited.update(next_frontier)
        current_frontier = next_frontier

    # Strip nothing else; per_hop is already clean.

    final_hits = select_relevant_graph_hits(query, pool.values(), limit=limit, seeds=seeds, aspects=aspects)
    hops_used = len(per_hop)
    base_trace.update({
        "hops_used": hops_used,
        "extra_hops_used": max(0, hops_used - 1),
        "sufficient": bool(last_assess.get("sufficient", False)),
        "sufficiency_score": last_assess.get("score", 0.0),
        "aspect_coverage": last_assess.get("aspect_coverage", 0.0),
        "covered_aspects": last_assess.get("covered_aspects", []),
        "missing_aspects": last_assess.get("missing_aspects", []),
        "raw_hits_pool_count": len(pool),
        "returned_hits_count": len(final_hits),
        "per_hop": per_hop,
    })
    return final_hits, base_trace
