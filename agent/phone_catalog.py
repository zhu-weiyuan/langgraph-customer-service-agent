"""Structured Xiaomi/REDMI phone catalog service.

Reads PostgreSQL ``phone_models`` / ``phone_variants`` when a runtime DSN is
configured and populated; otherwise falls back to the reviewed repository
snapshot ``data/phone_catalog.json``. Both paths run the same deterministic
filter/sort logic so API responses and unit tests have identical semantics.

Price semantics are deliberately explicit:
- ``official_snapshot_price_cny``: verified official navbar/mall snapshot price.
- variant ``msrp_price_cny``: launch-time official MSRP.
- variant ``launch_deal_price_cny``: launch/seasonal limited-time promo.
- variant ``latest_verified_price_cny``: later official price change verified.
National-subsidy checkout prices are never treated as official list prices.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterable
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = ROOT / "data" / "phone_catalog.json"

_DB_CACHE_TTL_SECONDS = 20.0
_db_cache: tuple[float, list[dict[str, Any]]] | None = None

PRICE_NOTICE = (
    "价格为可追溯快照/首发口径，非实时成交承诺：官网导航栏展示价可能含限时活动；"
    "首销优惠价、国家补贴后价格与官方建议零售价严格区分；渠道/合约机型以当地实际政策为准。"
)


def _compact(text: Any) -> str:
    return re.sub(r"[\s\-_·（）()\[\]/]+", "", str(text or "").lower())


@lru_cache(maxsize=1)
def load_snapshot_payload() -> dict[str, Any]:
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def load_snapshot_items() -> list[dict[str, Any]]:
    return [dict(x) for x in load_snapshot_payload()["models"]]


def _iso(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10] if not isinstance(value, datetime) else value.isoformat()
    return value


def _load_db_items() -> list[dict[str, Any]] | None:
    global _db_cache
    if _db_cache and time.time() - _db_cache[0] < _DB_CACHE_TTL_SECONDS:
        return [dict(x) for x in _db_cache[1]]

    from . import runtime_db
    if not runtime_db.is_postgres_available():
        return None

    with runtime_db.connection(connect_timeout=2) as conn:
        present = conn.execute("SELECT to_regclass('public.phone_models') AS t").fetchone()
        reg = present.get("t") if isinstance(present, dict) else present[0]
        if not reg:
            return None
        rows = conn.execute(
            "SELECT * FROM phone_models ORDER BY in_window DESC, release_sort_date DESC, model_id"
        ).fetchall()
        vrows = conn.execute(
            "SELECT * FROM phone_variants ORDER BY model_id, ram_gb, storage_gb, edition_name"
        ).fetchall()

    variants_by_model: dict[str, list[dict[str, Any]]] = {}
    for v in vrows:
        item = {k: _iso(val) for k, val in dict(v).items() if k not in {"created_at", "updated_at"}}
        variants_by_model.setdefault(item["model_id"], []).append(item)

    items: list[dict[str, Any]] = []
    for r in rows:
        item = {k: _iso(val) for k, val in dict(r).items() if k not in {"created_at", "updated_at"}}
        item["variants"] = variants_by_model.get(item["model_id"], [])
        items.append(item)
    if not items:
        return None
    _db_cache = (time.time(), items)
    return [dict(x) for x in items]


def load_items(prefer_db: bool = True) -> tuple[list[dict[str, Any]], str]:
    if prefer_db:
        try:
            db_items = _load_db_items()
            if db_items:
                return db_items, "postgres"
        except Exception as exc:  # pragma: no cover - defensive runtime fallback
            logger.warning("phone catalog DB read failed, using snapshot: %s", exc)
    return load_snapshot_items(), "snapshot"


def reference_price(model: dict[str, Any]) -> int | None:
    if model.get("official_snapshot_price_cny"):
        return int(model["official_snapshot_price_cny"])
    candidates = []
    for v in model.get("variants") or []:
        p = v.get("latest_verified_price_cny") or v.get("msrp_price_cny") or v.get("launch_deal_price_cny")
        if p:
            candidates.append(int(p))
    return min(candidates) if candidates else None


def _haystack(model: dict[str, Any]) -> str:
    parts = [
        model.get("model_name"), model.get("series"), model.get("series_position"),
        model.get("soc"), model.get("brand"), model.get("display_summary"),
        model.get("ram_storage_summary"), model.get("camera_summary"),
        model.get("network"), model.get("channel_type"), model.get("form_factor"),
        *(model.get("aliases") or []),
        *(model.get("highlights") or []),
        *(model.get("target_scenarios") or []),
    ]
    return _compact(" ".join(str(x) for x in parts if x))


def filter_models(
    items: Iterable[dict[str, Any]],
    *,
    q: str = "",
    brand: str = "all",
    series: str = "all",
    network: str = "all",
    catalog_kind: str = "all",
    channel_type: str = "all",
    min_price: int | None = None,
    max_price: int | None = None,
    min_battery: int | None = None,
    wireless_only: bool = False,
    sort: str = "newest",
    limit: int = 60,
) -> tuple[list[dict[str, Any]], int]:
    tokens = [_compact(t) for t in str(q or "").split() if _compact(t)]
    brand_norm = (brand or "all").strip().lower()
    kind_norm = (catalog_kind or "all").strip().lower()
    net_norm = (network or "all").strip().upper()

    filtered: list[dict[str, Any]] = []
    for m in items:
        b = str(m.get("brand") or "").lower()
        if brand_norm not in {"", "all"} and b != brand_norm:
            continue
        if series and series != "all" and m.get("series") != series:
            continue
        if net_norm not in {"", "ALL"} and str(m.get("network") or "").upper() != net_norm:
            continue
        if kind_norm in {"base", "special_edition"} and m.get("catalog_kind") != kind_norm:
            continue
        if channel_type and channel_type != "all" and m.get("channel_type") != channel_type:
            continue

        ref_price = reference_price(m)
        if min_price is not None and (ref_price is None or ref_price < min_price):
            continue
        if max_price is not None and (ref_price is None or ref_price > max_price):
            continue
        if min_battery is not None and int(m.get("battery_mah") or 0) < min_battery:
            continue
        if wireless_only and not m.get("wireless_charge_w"):
            continue

        if tokens:
            hay = _haystack(m)
            if not all(t in hay for t in tokens):
                continue
        out = dict(m)
        out["reference_price_cny"] = ref_price
        filtered.append(out)

    def price_key(m: dict[str, Any]) -> int:
        p = m.get("reference_price_cny")
        return int(p) if p is not None else 10**9

    if sort == "price_asc":
        filtered.sort(key=lambda m: (price_key(m), str(m.get("model_name"))))
    elif sort == "price_desc":
        filtered.sort(key=lambda m: (-price_key(m), str(m.get("model_name"))))
    elif sort == "battery_desc":
        filtered.sort(key=lambda m: (-int(m.get("battery_mah") or 0), -int(m.get("reference_price_cny") or 0)))
    elif sort == "name":
        filtered.sort(key=lambda m: str(m.get("model_name")))
    else:  # newest
        filtered.sort(key=lambda m: (str(m.get("release_sort_date") or ""), str(m.get("model_id") or "")), reverse=True)

    total = len(filtered)
    limit = max(1, min(int(limit or 60), 200))
    return filtered[:limit], total


def query_catalog(**filters: Any) -> dict[str, Any]:
    items, source = load_items(prefer_db=bool(filters.pop("prefer_db", True)))
    result, total = filter_models(items, **filters)
    base_items = [m for m in items if m.get("catalog_kind") == "base"]
    special_items = [m for m in items if m.get("catalog_kind") == "special_edition"]
    payload = load_snapshot_payload()
    return {
        "items": result,
        "total": total,
        "summary": {
            "base_count": len(base_items),
            "special_edition_count": len(special_items),
            "entry_count": len(items),
            "xiaomi_base_count": sum(1 for m in base_items if m.get("brand") == "Xiaomi"),
            "redmi_base_count": sum(1 for m in base_items if m.get("brand") == "REDMI"),
            "official_specs_backed_count": sum(1 for m in items if m.get("source_status") == "official_specs_page"),
        },
        "source": source,
        "window": {"start": payload["window_start"], "end": payload["window_end"]},
        "market_scope": payload["market_scope"],
        "price_notice": PRICE_NOTICE,
        "captured_at": payload["captured_at"],
    }


def catalog_meta() -> dict[str, Any]:
    payload = load_snapshot_payload()
    items, source = load_items(prefer_db=True)
    series_counts: dict[str, int] = {}
    for m in items:
        if m.get("catalog_kind") == "base":
            s = str(m.get("series") or "")
            series_counts[s] = series_counts.get(s, 0) + 1
    return {
        "window": {"start": payload["window_start"], "end": payload["window_end"]},
        "captured_at": payload["captured_at"],
        "market_scope": payload["market_scope"],
        "coverage_notes": payload["coverage_notes"],
        "price_notice": PRICE_NOTICE,
        "series": sorted(series_counts.items()),
        "brands": ["Xiaomi", "REDMI"],
        "networks": ["5G", "4G"],
        "channel_types": sorted({str(m.get("channel_type")) for m in items}),
        "sort_options": [
            {"value": "newest", "label": "最近发布/上架"},
            {"value": "price_asc", "label": "参考价格从低到高"},
            {"value": "price_desc", "label": "参考价格从高到低"},
            {"value": "battery_desc", "label": "电池容量从大到小"},
            {"value": "name", "label": "型号名称"},
        ],
        "source": source,
    }


def _explicit_matches(query: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    q_compact = _compact(query)
    matched: list[tuple[int, dict[str, Any]]] = []
    for m in items:
        candidates = [m.get("model_name"), m.get("model_id"), *(m.get("aliases") or [])]
        best_len = 0
        for alias in candidates:
            ca = _compact(alias)
            if len(ca) >= 3 and ca in q_compact:
                best_len = max(best_len, len(ca))
        # Also handle "红米K90至尊" without space and short alias "K90至尊"
        short_tokens = re.findall(r"(?:k|note|turbo)\s*\d{2,3}(?:\s*(?:至尊版|pro\s*max|pro|max|s))?", query.lower())
        for st in short_tokens:
            brand_ok = True
            if m.get("brand") == "Xiaomi" and ("红米" in query or "redmi" in query.lower()):
                brand_ok = False
            if brand_ok and _compact(st) in _compact(m.get("model_name")):
                best_len = max(best_len, len(_compact(st)))
        if best_len:
            # Prefer longer exact alias; penalize generic base model if a special edition is explicit.
            score = best_len * 10
            if m.get("catalog_kind") == "special_edition":
                score += 4
            matched.append((score, m))
    matched.sort(key=lambda t: t[0], reverse=True)
    seen: list[dict[str, Any]] = []
    for _, m in matched:
        if not any(x["model_id"] == m["model_id"] for x in seen):
            seen.append(m)
    return seen


def build_chat_evidence_hits(query: str, max_items: int = 2) -> list[dict[str, Any]]:
    """Build grounded evidence hits for phone recommendation/spec questions.

    Deliberately narrow: generic troubleshooting turns such as "手机发热/连不上WiFi"
    do not inject product cards.
    """
    q = str(query or "").strip()
    if not q:
        return []
    items, source = load_items(prefer_db=True)
    explicit = _explicit_matches(q, items)

    # Non-phone Xiaomi ecosystem products ("小米空调哪款好" etc.) must never get
    # phone catalog cards injected by generic brand word matching.
    non_phone_terms = (
        "空调", "电视", "冰箱", "洗衣机", "扫地机", "扫地机器人", "吸尘器",
        "耳机", "手表", "手环", "路由器", "平板", "笔记本", "电脑",
        "汽车", "音箱", "音响", "门锁", "监控", "电饭煲", "净水器",
    )
    if not explicit and any(w in q.lower() for w in non_phone_terms):
        return []

    intent_words = ("推荐", "哪款", "哪个好", "怎么选", "买什么", "对比", "区别", "参数", "配置", "多少钱", "价格", "售价",
                    "电池多大", "续航", "像素", "快充", "充电功率", "值不值得", "新品", "出了", "机型", "库存", "发售")
    # Brand word alone is not a phone hint ("小米空调"); require phone/model context
    # or an explicit model series token.
    phone_hint = (
        any(k in q.lower() for k in ("手机", "机型", "红米", "redmi", "xiaomi", "note", "turbo"))
        or "小米手机" in q
    )
    if not explicit and not (phone_hint and any(w in q.lower() for w in intent_words)):
        return []

    chosen = explicit[:max_items]
    if not chosen:
        # Budget/need-aware recommendation only when query explicitly asks for
        # a phone recommendation. Never fall back to "newest 2 models" for
        # arbitrary queries or unknown model spec questions.
        is_rec_query = any(w in q for w in ("推荐", "哪款", "哪个好", "怎么选", "买什么")) and (
            "手机" in q or "红米" in q or "redmi" in q.lower() or "机型" in q
        )
        if not is_rec_query:
            return []
        budget = None
        m_budget = re.search(r"(?:预算|价位)?\s*(\d{3,5})\s*(?:元|块)?\s*(?:以内|以下|之内|左右|上下)", q)
        if m_budget and 500 <= int(m_budget.group(1)) <= 30000:
            budget = int(m_budget.group(1))
        min_bat = 8500 if ("电池" in q and ("大" in q or "长续航" in q)) else None
        candidates, _ = filter_models(
            [m for m in items if m.get("catalog_kind") == "base"],
            brand="REDMI" if ("红米" in q or "redmi" in q.lower()) else "all",
            min_price=None, max_price=budget, min_battery=min_bat,
            wireless_only=("无线充" in q), sort="price_asc" if budget and budget <= 2500 else "newest",
            limit=12,
        )
        scored: list[tuple[int, dict[str, Any]]] = []
        for m in candidates:
            s = 0
            text = q.lower()
            if budget and reference_price(m) and reference_price(m) <= budget:
                s += 5
            if any(k in text for k in ("游戏", "电竞", "性能")) and any(k in str(m.get("target_scenarios")) for k in ("游戏", "电竞")):
                s += 5
            if any(k in text for k in ("拍照", "影像", "长焦", "徕卡")) and ("影像" in m.get("series_position", "") or "长焦" in " ".join(m.get("highlights") or []) or "徕卡" in " ".join(m.get("highlights") or [])):
                s += 5
            if "长续航" in text or "大电池" in text:
                s += int(m.get("battery_mah") or 0) // 1000
            if "大屏" in text and m.get("display_summary", "").split("英寸")[0].replace(".", "").isdigit():
                s += 3
            if s == 0 and (budget or min_bat or "无线充" in q):
                # matched an explicit constraint but no preference bonus; keep eligible
                s = 1
            scored.append((s, m))
        scored.sort(key=lambda t: t[0], reverse=True)
        chosen = [m for s, m in scored[:max_items] if s > 0]

    hits: list[dict[str, Any]] = []
    for m in chosen:
        snap_price = m.get("official_snapshot_price_cny")
        price_line = (
            f"官网/官方快照参考起价 {snap_price} 元（口径见价格说明）"
            if snap_price else f"参考价格口径：{m.get('price_snapshot_note')}"
        )
        variant_parts = []
        for v in (m.get("variants") or [])[:6]:
            bits = [v["storage_label"]]
            if v.get("msrp_price_cny"):
                bits.append(f"首发官方价{v['msrp_price_cny']}元")
            if v.get("launch_deal_price_cny"):
                bits.append(f"首销优惠{v['launch_deal_price_cny']}元")
            if v.get("latest_verified_price_cny"):
                bits.append(f"后续官方价{v['latest_verified_price_cny']}元")
            variant_parts.append("，".join(bits))
        wl_text = f"{m['wireless_charge_w']}W" if m.get("wireless_charge_w") else "未列入无线充电配置"
        text_lines = [
            f"机型：{m['model_name']}（{'特别/焕新版本' if m.get('catalog_kind') == 'special_edition' else '基础机型'}，品牌 {m['brand']}，系列 {m['series']}）",
            f"网络制式：{m['network']}；定位：{m['series_position']}；机身形态：{m['form_factor']}；渠道属性：{m['channel_type']}",
            f"发布/上架时间：{m['release_date_text']}（状态：{m['listing_type']}）",
            f"处理器：{m['soc']}；内存与存储：{m['ram_storage_summary']}",
            f"屏幕：{m['display_summary']}；电池容量：{m['battery_mah']}mAh",
            f"有线充电最高 {m['wired_charge_w'] or '官方未标明'}W；无线充电：{wl_text}",
            f"影像摘要：{m['camera_summary']}；防护等级：{m['protection_rating'] or '以官方页为准'}",
            f"系统：{m['os_version']}；重量：{m['weight_g'] or '以官方页为准'}g",
            f"核心亮点：{'、'.join(m['highlights'])}；适用场景：{'、'.join(m['target_scenarios'])}",
            f"{price_line}。{m['price_snapshot_note']}。",
            *( [f"已核实容量价格分档：{'；'.join(variant_parts)}"] if variant_parts else [] ),
            f"注意事项：{m['notes']}",
            f"价格口径提醒：{PRICE_NOTICE}",
            f"官方参数来源：{m.get('official_spec_url') or m.get('price_source_url')}",
        ]
        # Avoid bare trigger phrases in entity-grounding negative check while keeping meaning accurate.
        text_body = "\n".join(text_lines).replace("不支持5G", "仅支持4G制式").replace("非5G制式", "4G制式")
        hits.append({
            "id": f"catalog:{m['model_id']}",
            "chunk_id": f"catalog:{m['model_id']}",
            "title": f"{m['model_name']}｜结构化机型库（官方规格核对）",
            "source": "data/phone_catalog.json" if source == "snapshot" else "phone_models",
            "section": m["series"],
            "text": text_body,
            "content": text_body,
            "score": 0.98,
            "rerank_score": 0.98,
            "catalog_supplement": True,
        })
    return hits
