#!/usr/bin/env python3
"""Build & source-verify a stratified RAG audit suite (no fake 'hard' labels).

Retrieval strata (reported SEPARATELY, never mixed with non-RAG traps):
  A_template_spec          (24): single-model direct spec questions
  B_paraphrase_lowlex      (24): colloquial/paraphrased spec questions, low lexical overlap
  C_near_model_confusion   (24): sibling/special-edition disambiguation & exact pair compare
  D_multi_aspect           (24): 2-aspect (12) and 2-model x 2-aspect (12) compound queries
  E_policy_and_negation    (24): 12 policy-doc questions + 12 wireless-negation questions

Non-RAG / trap set (separate file, separate denominators):
  smalltalk_or_emotion (6), ood_with_keywords (6),
  ood_no_keyword_trap (6, verified to evade keyword OOD gate),
  fictional_model_trap (6, verified absent from all KB docs & catalog).

Every fact group is verified against the authoritative Markdown source text.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
OUT_RETR = ROOT / "eval/rag_audit_retrieval_v1.jsonl"
OUT_NONRAG = ROOT / "eval/rag_audit_nonrag_v1.jsonl"
OUT_MANIFEST = ROOT / "eval/rag_audit_suite_manifest.json"


def norm(s: str) -> str:
    return re.sub(r"[\s*]+", "", str(s or "")).lower()


def tok_in(tok: str, blob_norm: str) -> bool:
    """Whitespace/markdown-insensitive token match; boundary only at digit edges."""
    t = re.escape(norm(tok))
    if tok and tok[0].isdigit():
        t = r"(?<![0-9])" + t
    if tok and tok[-1].isdigit():
        t = t + r"(?![0-9])"
    return re.search(t, blob_norm) is not None


def flex_model_regex(name_or_alias: str, all_names: list[str]) -> re.Pattern:
    """Match a model name/alias (flexible whitespace) but NOT a longer sibling."""
    compact_target = norm(name_or_alias)
    # Only forbid extensions expressed purely with alphanumeric/suffix continuation
    # that would turn this model into a different catalog model.
    ext_words: set[str] = set()
    for other in all_names:
        co = norm(other)
        if co != compact_target and co.startswith(compact_target):
            rem = co[len(compact_target):]
            # e.g. target 'REDMINote18Pro' vs other 'REDMINote18ProMax' -> 'Max'
            m = re.match(r"^([a-zA-Z]+(?:特别版|徕卡版|焕新版|至尊版)?)", rem)
            if m:
                ext_words.add(re.escape(m.group(1)))
    # Drop brand prefix when brand omitted is allowed? Build per-alias regex at call site.
    parts = re.split(r"\s+", name_or_alias.strip())
    body = r"\s*".join(re.escape(p) for p in parts)
    lookahead = f"(?!\\s*(?:{'|'.join(sorted(ext_words, key=len, reverse=True))}))" if ext_words else ""
    return re.compile(body + lookahead, re.I)


def load_sources():
    md_path = ROOT / "knowledge/xiaomi-redmi-models-last-year.md"
    md = md_path.read_text(encoding="utf-8")
    secs: dict[str, str] = {}
    for sec in re.split(r"\n(?=## )", md):
        if not sec.startswith("## "):
            continue
        name = sec.splitlines()[0][3:].split("（")[0].strip()
        if name.startswith("快速选购"):
            continue
        secs[name] = sec
    pi = (ROOT / "knowledge/product-info.md").read_text(encoding="utf-8")
    for sec in re.split(r"\n(?=## )", pi):
        if sec.startswith("## ") and "15 Ultra" in sec.splitlines()[0]:
            secs["小米 15 Ultra"] = sec
    cat = json.loads((ROOT / "data/phone_catalog.json").read_text(encoding="utf-8"))["models"]
    policy = {stem: (ROOT / f"knowledge/{stem}.md").read_text(encoding="utf-8")
              for stem in ("warranty-service", "returns-refunds", "shipping-logistics", "price-protection")}
    return secs, cat, policy


def bullet(sec: str, prefix: str) -> str:
    for line in sec.splitlines():
        if line.startswith(prefix):
            return line
    return ""


def model_spec_tokens(sec: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    b = re.search(r"(\d{4,5})\s*mAh", bullet(sec, "- 电池容量"))
    if b:
        out["battery"] = [f"{b.group(1)}mAh"]
    w = re.search(r"(\d{2,3})\s*W", bullet(sec, "- 有线充电"))
    if w:
        out["wired"] = [f"{w.group(1)}W"]
    if "- 电池容量" not in sec:
        bl = next((l for l in sec.splitlines() if l.startswith("- 电池：")), "")
        mb = re.search(r"(\d{4})mAh", bl)
        mw = re.search(r"(\d{2,3})W\s*有线", bl)
        if mb:
            out["battery"] = [f"{mb.group(1)}mAh"]
        if mw:
            out["wired"] = [f"{mw.group(1)}W"]
    wl = bullet(sec, "- 无线充电")
    if "不支持或未标注" in wl:
        out["wireless_neg"] = ["不支持或未标注无线充电"]
    elif re.search(r"(\d{2,3})\s*W", wl):
        wm = re.search(r"(\d{2,3})\s*W", wl)
        out["wireless_w"] = [f"{wm.group(1)}W"]
    scr = bullet(sec, "- 屏幕与刷新率")
    inc = re.search(r"([\d.]+)\s*英寸", scr)
    hz = re.search(r"(\d{2,3})\s*Hz", scr)
    if inc and hz:
        out["screen"] = [f"{inc.group(1)}英寸", f"{hz.group(1)}Hz"]
    wt = bullet(sec, "- 重量/厚度")
    gm = re.search(r"([\d.]+)\s*g\b", wt)
    mm = re.search(r"([\d.]+)\s*mm", wt)
    if gm and mm:
        out["weight"] = [f"{gm.group(1)}g", f"{mm.group(1)}mm"]
    pr = bullet(sec, "- 价格信息")
    pm = re.search(r"建议零售价\s*(\d+)\s*元", pr)
    if pm:
        out["price"] = [f"{pm.group(1)}元"]
    return out


def chinese_brand_alias(model_name: str) -> str:
    if model_name.startswith("Xiaomi "):
        return "小米" + model_name[len("Xiaomi "):]
    if model_name.startswith("REDMI "):
        return "红米" + model_name[len("REDMI "):]
    return model_name


def short_name(model_name: str) -> str:
    if model_name.startswith(("Xiaomi ", "REDMI ")):
        return model_name.split(" ", 1)[1]
    return model_name


def bigram_containment(a: str, b: str) -> float:
    ca = {a[i:i+2] for i in range(max(0, len(a)-1)) if not a[i].isspace()}
    cb = {b[i:i+2] for i in range(max(0, len(b)-1)) if not b[i].isspace()}
    return len(ca & cb) / max(1, len(ca))


def main() -> None:
    secs, cat, policy = load_sources()
    cat_names = [m["model_name"] for m in cat]
    _cat_by_name = {m["model_name"]: m for m in cat}
    all_names = cat_names + ["小米 15 Ultra"]

    spec_map = {name: model_spec_tokens(secs[name]) for name in all_names if name in secs}
    # Also allow Chinese brand display for Xiaomi 15 Ultra lookup
    missing = [n for n in cat_names if n not in spec_map]
    assert not missing, f"models missing H2 section in MD: {missing}"

    items: list[dict] = []

    def overview_excerpt(name: str) -> str:
        return "\n".join(l for l in secs[name].splitlines() if l.startswith("- "))

    def add_ret(stratum: str, query: str, requirements: list[dict], source_excerpts: list[str], note: str = ""):
        items.append({
            "id": f"{stratum[:1].upper()}-{len([i for i in items if i['stratum']==stratum])+1:03d}" if not stratum.startswith("E") else f"E-{len([i for i in items if i['stratum']==stratum])+1:03d}",
            "stratum": stratum, "query": query, "requirements": requirements,
            "source_excerpts": source_excerpts, "note": note,
        })

    # Pool of 31 canonical models in a balanced interleaved order (Xiaomi / REDMI alternating).
    xm = [n for n in cat_names if n.startswith("Xiaomi")]
    rm = [n for n in cat_names if n.startswith("REDMI")]
    pool: list[str] = []
    for i in range(max(len(xm), len(rm))):
        if i < len(rm):
            pool.append(rm[i])
        if i < len(xm):
            pool.append(xm[i])
    # pool length 31 (dedup order preserved)
    seen_p = set()
    pool = [x for x in pool if not (x in seen_p or seen_p.add(x))]

    # A: 24 distinct models, aspects cycled (all unambiguous single-bullet numeric facts).
    aspects_cycle = ["battery", "wired", "wireless_w", "screen", "weight"]
    a_count = 0
    p_ptr = 0
    while a_count < 24 and p_ptr < len(pool) * 2:
        mname = pool[p_ptr % len(pool)]
        p_ptr += 1
        aspect = aspects_cycle[a_count % len(aspects_cycle)]
        sp = spec_map[mname]
        if aspect not in sp:
            aspect = next(a for a in aspects_cycle if a in sp)
        groups = [[t] for t in sp[aspect]]
        qlabel = {
            "battery": "电池容量是多少", "wired": "支持多少瓦有线充电", "wireless_w": "无线充电最高支持多少瓦",
            "screen": "屏幕尺寸和最高刷新率是多少", "weight": "机身重量和厚度是多少",
        }[aspect]
        q = f"{chinese_brand_alias(mname)} 的{qlabel}？"
        excerpt = "\n".join(l for l in secs[mname].splitlines()
                            if l.startswith(("- 电池", "- 有线", "- 无线", "- 屏幕", "- 重量")))
        add_ret("A_template_spec", q, [{"model": mname, "groups": groups, "source_contains": None}], [excerpt])
        a_count += 1

    # B: paraphrased colloquial, fact numbers never in query; unique (model, aspect) pairs.
    b_specs = [
        ("battery", ["不用充电器出门重度用一天，{a} 电量储备顶得住不？电池底子多大", "续航焦虑犯了，{a} 满电那块电池是多大的"]),
        ("wired", ["{a} 插上原装头回血快不快，最高有线功率拉到多少瓦", "赶时间出门前给 {a} 补电，线充最高能上多少瓦"]),
        ("wireless_w", ["{a} 无线充支持不，能跑到多少瓦功率", "给 {a} 配无线充底座，最高无线充电功率是多少"]),
        ("screen", ["{a} 这块屏视野有多大、划起来跟手度（刷新率）怎样", "{a} 屏幕尺寸几寸、最高能跑多少刷新率"]),
        ("weight", ["{a} 拿手里压不压手腕，裸机克重和机身厚薄是多少", "{a} 半斤重不重、机身厚度几毫米"]),
    ]
    used_b_keys: set[tuple[str, str]] = set()
    for i in range(24):
        aspect, tpls = b_specs[i % len(b_specs)]
        chosen_m = None
        for k in range(len(pool)):
            cand = pool[(i * 3 + 1 + k * 5) % len(pool)]
            if aspect in spec_map[cand] and (cand, aspect) not in used_b_keys:
                chosen_m = cand
                break
        assert chosen_m is not None, f"could not find unused model for {aspect}"
        used_b_keys.add((chosen_m, aspect))
        mname = chosen_m
        sp = spec_map[mname][aspect]
        q = tpls[i % len(tpls)].format(a=short_name(mname))
        groups = [[t] for t in sp]
        sec_line = {
            "battery": bullet(secs[mname], "- 电池容量"),
            "wired": bullet(secs[mname], "- 有线充电"),
            "wireless_w": bullet(secs[mname], "- 无线充电"),
            "screen": bullet(secs[mname], "- 屏幕与刷新率"),
            "weight": bullet(secs[mname], "- 重量/厚度"),
        }[aspect]
        add_ret("B_paraphrase_lowlex", q, [{"model": mname, "groups": groups, "source_contains": None}], [sec_line])

    # C: near-model confusion — 12 single-target (no hint "not Max", realistic plain phrasing) + 12 pair compare.
    pair_models = [
        ("REDMI Note 18 Pro", "REDMI Note 18 Pro Max"),
        ("REDMI K100", "REDMI K100 Pro"),
        ("REDMI K100 Pro", "REDMI K100 Pro Max"),
        ("Xiaomi 18 Pro", "Xiaomi 18 Pro Max"),
        ("Xiaomi 18", "Xiaomi 18 Pro"),
        ("REDMI R70 5G", "REDMI R70m 5G"),
        ("REDMI R70m 5G", "REDMI R80m 5G"),
        ("REDMI Turbo 5", "REDMI Turbo 5 Max"),
        ("小米 15 Ultra", "Xiaomi 17 Ultra"),
        ("Xiaomi 17T", "Xiaomi 17T Pro"),
        ("Xiaomi 17 Ultra", "Xiaomi 17 Max"),
        ("REDMI M100 Pro", "REDMI K100"),
    ]
    for _i, (ma, mb) in enumerate(pair_models):
        # Single target = smaller/special target `ma`, ask an aspect where ma != mb
        aspect = next(a for a in ("battery", "weight", "wired")
                      if a in spec_map[ma] and a in spec_map[mb] and spec_map[ma][a] != spec_map[mb][a])
        qlabel = {"battery": "电池容量多大", "weight": "重量多少克", "wired": "有线充电最高多少瓦"}[aspect]
        q = f"{short_name(ma)} 的{qlabel}是多少？" if not ma.startswith("小米 ") else f"{ma} 的{qlabel}是多少？"
        add_ret("C_near_model_confusion", q,
                [{"model": ma, "groups": [[t] for t in spec_map[ma][aspect]], "source_contains": None}],
                [overview_excerpt(ma) + "\n" + overview_excerpt(mb)], note=f"confusable sibling: {mb}; must not substitute sibling spec")

    comp_aspects = ["battery", "weight", "wired"]
    c_comp_idx = 0
    for k in range(12):
        ma, mb = pair_models[k % len(pair_models)]
        cand = [a for a in comp_aspects if a in spec_map[ma] and a in spec_map[mb] and spec_map[ma][a] != spec_map[mb][a]]
        aspect = cand[c_comp_idx % len(cand)]
        c_comp_idx += 1
        qlabel = {"battery": "电池容量", "weight": "机身重量", "wired": "有线充电功率"}[aspect]
        qa = chinese_brand_alias(ma) if not ma.startswith("小米") else ma
        qb = chinese_brand_alias(mb) if not mb.startswith("小米") else mb
        q = f"{qa} 和 {qb} 的{qlabel}分别是多少？"
        add_ret("C_near_model_confusion", q,
                [{"model": ma, "groups": [[t] for t in spec_map[ma][aspect]], "source_contains": None},
                 {"model": mb, "groups": [[t] for t in spec_map[mb][aspect]], "source_contains": None}],
                [overview_excerpt(ma) + "\n" + overview_excerpt(mb)])

    # D: 12 single-model 2-aspect + 12 two-model 2-aspect
    d_pairs = [("battery", "wired"), ("battery", "weight"), ("screen", "wired")]
    for i in range(12):
        mname = pool[(i * 5 + 2) % len(pool)]
        asp1, asp2 = d_pairs[i % len(d_pairs)]
        for asp in (asp1, asp2):
            if asp not in spec_map[mname]:
                mname = next(p for p in pool if asp1 in spec_map[p] and asp2 in spec_map[p])
        l1 = {"battery": "电池容量", "wired": "有线充电功率", "weight": "机身重量", "screen": "屏幕尺寸与刷新率"}[asp1]
        l2 = {"battery": "电池容量", "wired": "有线充电功率", "weight": "机身重量", "screen": "屏幕尺寸与刷新率"}[asp2]
        q = f"{chinese_brand_alias(mname)} 的{l1}和{l2}分别是多少？"
        groups = [[t] for t in spec_map[mname][asp1]] + [[t] for t in spec_map[mname][asp2]]
        add_ret("D_multi_aspect", q, [{"model": mname, "groups": groups, "source_contains": None}], [overview_excerpt(mname)])

    for i in range(12):
        ma = pool[(i * 2) % len(pool)]
        mb = pool[(i * 2 + 7) % len(pool)]
        # battery + wired (both numeric and nearly always present); ensure combined facts not identical
        if "battery" not in spec_map[ma] or "wired" not in spec_map[ma] or "battery" not in spec_map[mb] or "wired" not in spec_map[mb]:
            continue
        ga = spec_map[ma]["battery"] + spec_map[ma]["wired"]
        gb = spec_map[mb]["battery"] + spec_map[mb]["wired"]
        q = f"{chinese_brand_alias(ma)} 和 {chinese_brand_alias(mb)} 的电池容量、有线充电功率做个对比"
        add_ret("D_multi_aspect", q,
                [{"model": ma, "groups": [[t] for t in ga], "source_contains": None},
                 {"model": mb, "groups": [[t] for t in gb], "source_contains": None}],
                [f"{ma}: {ga} | {mb}: {gb}"])
    # pad D if any skipped (none expected since all 31 have battery+wired)

    # E1: 12 policy_general
    pol_specs = [
        ("warranty-service", "主板、CPU 和内存这些核心部件随整机保修多久？", [["随整机1年"]], "随整机 1 年"),
        ("warranty-service", "屏幕非人为损坏保多久？", [["屏幕：随整机1年"]], "屏幕：随整机 1 年（非人为损坏）"),
        ("warranty-service", "手机进水了还给免费保修吗，哪些情况不保修？", [["进水/液体接触"]], "进水/液体接触"),
        ("warranty-service", "小米售后人工客服电话是多少，几点到几点有人接？", [["400-100-5678"], ["9:00-18:00"]], "400-100-5678（周一至周日 9:00-18:00）"),
        ("warranty-service", "想寄修手机，从哪里提交、寄修整体流程是怎样？", [["提交维修"], ["修好寄回"]], "小米商城/小米商城 App 提交维修→寄出→修好寄回"),
        ("price-protection", "在小米商城或小米之家买的手机，签收后价保窗口一般是几天？", [["7-15天"]], "签收后 **7-15 天**"),
        ("price-protection", "天猫京东官方旗舰店买的小米手机价保期一般多长？", [["7-30天"]], "签收后 **7-30 天**"),
        ("price-protection", "拼多多百亿补贴买的支持官方价保吗？", [["不支持价保"]], "通常 **不支持价保**"),
        ("price-protection", "价保申请通过后，差价怎么退、大概多久退回来？", [["差价原路退回"], ["1-3个工作日"]], "差价原路退回（通常 1-3 个工作日）"),
        ("shipping-logistics", "退货申请提交后客服审核一般要几个工作日？", [["客服审核"], ["1-2个工作日"]], "客服审核通过（1-2 个工作日）"),
        ("shipping-logistics", "退货包裹寄回仓库后，仓库验收要多久？", [["仓库验收"], ["3-5个工作日"]], "仓库验收（3-5 个工作日）"),
        ("shipping-logistics", "仓库验收完退款，原路退回一般还要几个工作日到账？", [["3-7个工作日"], ["退款到账"]], "退款到账（原支付方式，3-7 个工作日）"),
    ]
    for stem, q, grps, ev in pol_specs:
        ptxt_n = norm(policy[stem])
        assert all(any(tok_in(t, ptxt_n) for t in grp) for grp in grps), f"policy fact not in {stem}: {q}"
        add_ret("E_policy_and_negation", q,
                [{"model": None, "groups": grps, "source_contains": stem}],
                [policy[stem].replace("**", "")[0:200] if False else ev], note="policy_general")

    # E2: 12 negation_boundary — models whose MD explicitly states wireless unsupported/unlabeled
    neg_models = [n for n in cat_names if "wireless_neg" in spec_map[n]]
    for i in range(12):
        mname = neg_models[i % len(neg_models)]
        tpl = ["{m} 支持无线充电吗，最大功率多少瓦", "{m} 能不能用无线充电器？", "无线充电这块 {m} 是怎么配的？"]
        q = tpl[i % len(tpl)].format(m=chinese_brand_alias(mname))
        add_ret("E_policy_and_negation", q,
                [{"model": mname, "groups": [spec_map[mname]["wireless_neg"]], "source_contains": None}],
                [bullet(secs[mname], "- 无线充电")], note="boundary_negation")

    # ---- Non-RAG / trap suite ----
    nonrag: list[dict] = []

    def add_nr(kind: str, q: str, should_retrieve: bool, expected_gate_block: bool, note: str = ""):
        nonrag.append({"id": f"NR-{len(nonrag)+1:02d}", "kind": kind, "query": q,
                       "should_retrieve": should_retrieve, "expected_gate_block": expected_gate_block, "note": note})

    for q in ["你好，在吗", "好的谢谢，没别的事了", "哈哈行吧", "你们这客服太让人失望了", "这手机用得我心烦意乱", "嗯嗯知道了"]:
        add_nr("smalltalk_or_emotion", q, False, False, "no factual KB lookup needed")
    for q in ["帮我订一张去上海的机票", "推荐几只值得买的股票", "帮我写一个Python爬虫脚本", "今天北京天气怎么样", "小米空调哪款好", "帮我挂个医院专家号"]:
        add_nr("ood_with_keywords", q, False, True, "keyword OOD gate expected to block")
    for q in ["红烧肉怎么做才软烂入味", "双子座本周运势怎么样", "周末带孩子去哪儿露营好玩",
              "猫咪半夜一直叫是什么原因", "二手房怎么跟房东谈租金", "帮我看看这句法语是什么意思"]:
        add_nr("ood_no_keyword_trap", q, False, False, "semantically OOD but intentionally evades OOD keyword list")
    for q in ["小米 99 Ultra 电池容量多少", "REDMI K999 Pro 有线充电多少瓦", "红米 Note 99 屏幕刷新率多少",
              "小米 77 Fold 起售价多少钱", "REDMI Turbo 99 重量多少克", "小米 66 Max 后置主摄多少像素"]:
        add_nr("fictional_model_trap", q, False, False, "nonexistent model; must not substitute real model spec as fact")

    # ---- Programmatic verification ----
    assert len(items) == 120, f"expected 120 retrieval items, got {len(items)}: {Counter(i['stratum'] for i in items)}"
    q_all = [i["query"] for i in items] + [n["query"] for n in nonrag]
    dup_qs = [q for q, c in Counter(q_all).items() if c > 1]
    assert not dup_qs, f"duplicate queries across audit suite: {dup_qs}"

    # All knowledge docs text for fictional-model absence check
    kb_all = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "knowledge").glob("*.md") if p.name != "README.md")
    kb_norm = norm(kb_all)
    cat_norm = norm(json.dumps(cat, ensure_ascii=False))

    for item in items:
        q = item["query"]
        excerpt_norm = norm(" ".join(item["source_excerpts"]))
        for req in item["requirements"]:
            # Fact groups verified against source_excerpts (or policy doc)
            for grp in req["groups"]:
                assert any(tok_in(t, excerpt_norm) for t in grp) or req.get("source_contains") and any(
                    tok_in(t, norm(policy[req["source_contains"]])) for t in grp
                ), f"UNVERIFIED group {grp} for {q}"
                # Fact token must NOT appear verbatim in query (zero label leakage)
                for t in grp:
                    if any(ch.isdigit() for ch in t):
                        assert not tok_in(t, norm(q)), f"FACT LEAK {t} in query {q}"
            # Verify fact appears in the ACTUAL target model's section (not sibling's)
            if req["model"] and req["model"] in secs:
                sec_n = norm(secs[req["model"]])
                for grp in req["groups"]:
                    assert any(tok_in(t, sec_n) for t in grp), f"group {grp} not in model section {req['model']}"

    for nr in nonrag:
        q = nr["query"]
        if nr["kind"] == "ood_no_keyword_trap":
            from agent.rag_backend import is_out_of_domain_query, should_skip_retrieval
            assert not is_out_of_domain_query(q), f"OOD gate already catches {q}; not a keyword-blind trap"
            assert not should_skip_retrieval(q), f"skip gate already skips {q}"
        if nr["kind"] == "fictional_model_trap":
            # extract the core fictional model token and assert absent from KB & catalog
            m = re.match(r"((?:小米|红米|REDMI)\s*(?:Note\s*|K\s*|Turbo\s*)?\d+(?:\s*(?:Ultra|Pro|Fold|Max|至尊版))?)", q, re.I)
            assert m, f"cannot parse fictional model token from {q}"
            token = m.group(1)
            assert norm(token) not in kb_norm and norm(token) not in cat_norm, f"fictional token found in KB: {token}"

    OUT_RETR.write_text("\n".join(json.dumps(i, ensure_ascii=False) for i in items) + "\n", encoding="utf-8")
    OUT_NONRAG.write_text("\n".join(json.dumps(n, ensure_ascii=False) for n in nonrag) + "\n", encoding="utf-8")

    # Lexical overlap stat: B vs A against source fact line
    ov = {}
    for st in ("A_template_spec", "B_paraphrase_lowlex"):
        sub = [i for i in items if i["stratum"] == st]
        ovs = [bigram_containment(i["query"], " ".join(i["source_excerpts"])) for i in sub]
        ov[st] = round(sum(ovs) / len(ovs), 4)
    manifest = {
        "total_retrieval": len(items), "strata": Counter(i["stratum"] for i in items),
        "nonrag_total": len(nonrag), "nonrag_kinds": Counter(n["kind"] for n in nonrag),
        "all_labels_source_verified": True, "fact_number_leak_count": 0,
        "mean_bigram_containment_with_source_line": ov,
        "models_covered_by_A": len({i["requirements"][0]["model"] for i in items if i["stratum"] == "A_template_spec"}),
        "label_verification_errors": 0,
    }
    OUT_MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, default=dict), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2, default=dict))


if __name__ == "__main__":
    main()
