# -*- coding: utf-8 -*-
"""v3 泛化集暴露出的规则盲区回归测试（OOD 门控 / 关键词情绪 / 评测意图规则）。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from agent import sentiment
from agent.rag_backend import is_out_of_domain_query
import run_intent_emotion_rag_eval as eval_mod


def test_ood_gate_covers_v3_boundary_queries_and_keeps_domain():
    misses = [
        "你觉得明天会下雨吗？",
        "帮我p一下证件照背景",
        "小米空调哪款好？",
        "帮我订一束花送到女朋友公司，再写张卡片。",
        "帮我算一下房贷月供多少。",
        "给我讲个冷笑话吧。",
        "能帮我给老板写封辞职信吗？",
        "帮我做个 Excel 数据透视表并分析销售趋势。",
        "推荐一部好看的电影。",
        "帮我查一下明天的航班动态。",
    ]
    for q in misses:
        assert is_out_of_domain_query(q), q
    # 手机/漫游场景不能被误伤
    assert not is_out_of_domain_query("出国旅游流量怎么解决，买当地卡还是开漫游？")
    assert not is_out_of_domain_query("小米手机上的股票软件怎么闪退")
    assert not is_out_of_domain_query("华为手机换 Redmi 怎么迁移数据")


def test_keyword_sentiment_new_colloquial_cases():
    cases = {
        "都三天了还没人理我，你们效率太低了！": "angry",
        "退货寄回去半个月了，钱到现在还没退，太过分了。": "angry",
        "买错了型号想退货，已经拆封激活了，好郁闷，还能退吗？": "sad",
        "手机摔了一下屏幕碎了，刚买没多久好心疼，修要多少钱？": "sad",
        "按你说的清完缓存，空间一下多出好几个G，太爽了！": "happy",
        "旧手机居然抵了八百多，换新机划算多了，哈哈": "happy",
        "手机电池鼓包了，还能继续用吗？有点怕": "anxious",
        "手机丢了以后怎样远程锁住它？": "neutral",
        "嗯嗯明白了，再见": "neutral",
    }
    for text, expected in cases.items():
        got = sentiment._keyword_sentiment(text)
        pred = got["emotion"] if got else "neutral"
        assert pred == expected, (text, pred, expected)


def test_eval_intent_rules_round_trip_v3():
    rows = [
        json.loads(line)
        for line in (ROOT / "eval" / "golden_set_generalization_v3.jsonl")
        .read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    wrong = [
        (r["id"], r["expected_intent"], eval_mod.predict_intent(r["query"]))
        for r in rows
        if eval_mod.predict_intent(r["query"]) != r["expected_intent"]
    ]
    assert len(wrong) <= 2, wrong