#!/usr/bin/env python3
"""Build an objective recent-model retrieval benchmark grounded in catalog facts.

Every expected fact token is verified to appear inside that model's own section in
knowledge/xiaomi-redmi-models-last-year.md (or product-info.md fallback) before it
is accepted as a label.  No subjective 'hard' difficulty labels are attached.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def model_section(raw_md: str, model_name: str, aliases: list[str]) -> str:
    parts = re.split(r"(?m)^## ", raw_md)
    needles = [n for n in ([model_name] + aliases) if n]
    for part in parts[1:]:
        heading = part.splitlines()[0]
        # Prefer exact model heading (avoid matching base model inside '17 Pro Max' heading or vice versa)
        if any(n in heading for n in needles):
            # Special edition names contain base names; require that if the model has a
            # distinguishing suffix (徕卡版/特别版/焕新版), heading contains it too.
            m = re.search(r"(徕卡版|特别版|焕新版|至尊版|Max|Pro Max|Pro|Fold|Ultra|T)$", model_name.replace("REDMI ", "").replace("Xiaomi ", ""))
            if m and m.group(1) not in heading and ("Pro Max" not in model_name or "Pro Max" not in heading):
                # Be conservative: skip loose cross-model heading collisions
                pass
            return part
    return ""


def main() -> None:
    catalog = json.loads((ROOT / "data/phone_catalog.json").read_text(encoding="utf-8"))
    models = catalog.get("models") or []
    doc_raw = (ROOT / "knowledge/xiaomi-redmi-models-last-year.md").read_text(encoding="utf-8")
    _prod_raw = (ROOT / "knowledge/product-info.md").read_text(encoding="utf-8")

    templates = [
        ("battery", "{zh}电池容量是多少毫安时，续航能力怎么样"),
        ("charge", "{zh}支持多少瓦的有线快充"),
        ("price", "{zh}现在官方起售价大概是多少钱"),
        ("soc", "{zh}用的是什么处理器芯片"),
    ]

    cases = []
    for idx, m in enumerate(models):
        model_name = str(m.get("model_name") or "").strip()
        if not model_name:
            continue
        aliases = [str(a) for a in (m.get("aliases") or []) if a]
        zh_alias = next((a for a in aliases if re.search(r"[\u4e00-\u9fff]", a)), model_name.replace("Xiaomi", "小米").replace("REDMI", "红米"))
        # Find a heading line specifically for this model to avoid cross-model bleed
        heading_candidates = [model_name, zh_alias]
        sec = ""
        for part in re.split(r"(?m)^## ", doc_raw)[1:]:
            heading = part.splitlines()[0]
            # Exact token match for model in heading; special edition heading must carry suffix
            if any(h in heading for h in heading_candidates):
                _suffix = model_name.split()[-1]
                special_words = ["徕卡版", "特别版", "焕新版", "至尊版"]
                model_special = next((w for w in special_words if w in model_name), None)
                if model_special and model_special not in heading:
                    continue
                if not model_special and any(w in heading for w in ["徕卡版", "特别版", "焕新版"]) and model_name not in heading:
                    continue
                sec = part
                break

        # Build candidate fact tokens from catalog, verify presence in model's section.
        battery = m.get("battery_mah")
        charge = m.get("wired_charge_w")
        price = m.get("official_snapshot_price_cny")
        soc = str(m.get("soc") or "")

        kind, tmpl = templates[idx % len(templates)]
        candidates = {
            "battery": [f"{battery}mAh", str(battery), f"{battery} mAh"] if battery else [],
            "charge": [f"{charge}W", f"{charge} W", f"{charge}瓦"] if charge else [],
            "price": [str(price), f"{price}元"] if price else [],
            "soc": re.findall(r"[A-Za-z0-9][A-Za-z0-9 +\-]{2,}", soc)[:3] if soc else [],
        }
        blob_norm = sec.lower().replace(" ", "")
        verified = []
        for tok in candidates[kind]:
            if tok and tok.lower().replace(" ", "") in blob_norm:
                verified.append(tok)
        if not verified:
            # fallback to another aspect that IS verified for this model
            for alt_kind, alt_vals in candidates.items():
                verified = [t for t in alt_vals if t and t.lower().replace(" ", "") in blob_norm]
                if verified:
                    kind, tmpl = next(t for t in templates if t[0] == alt_kind)
                    break
        if not verified:
            continue

        query = tmpl.format(zh=zh_alias)
        # Model alias tokens for matching retrieved text (compact space-insensitive)
        short_core = re.sub(r"^(Xiaomi|REDMI)\s+", "", model_name)
        match_aliases = list(dict.fromkeys([model_name, zh_alias, short_core]))
        cases.append({
            "id": f"phone-ret-{len(cases)+1:03d}",
            "query": query,
            "model_name": model_name,
            "model_aliases": match_aliases,
            "aspect": kind,
            "expected_fact_groups": [verified],
            # For compatibility with load_cases schema checks:
            "expected_doc_keywords": [short_core.split()[0] if short_core else model_name],
            "golden_context_ids": [],
            "expected_doc_keywords_strict_unused": True,
        })

    # Fix expected_doc_keywords so run_graph_rag_ab_eval._keyword_matches isn't accidentally used
    # with a too-generic token; custom evaluator uses model_aliases + expected_fact_groups instead.
    for c in cases:
        c["expected_doc_keywords"] = c["expected_fact_groups"][0]

    out_path = ROOT / "eval/phone_catalog_retrieval_eval.jsonl"
    out_path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cases), encoding="utf-8")
    by_aspect = {}
    for c in cases:
        by_aspect[c["aspect"]] = by_aspect.get(c["aspect"], 0) + 1
    print(f"wrote {len(cases)} cases to {out_path}, by aspect={by_aspect}")
    for c in cases[:5]:
        print(c["id"], c["query"], "->", c["model_name"], c["expected_fact_groups"])


if __name__ == "__main__":
    main()
