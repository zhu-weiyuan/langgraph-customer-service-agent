# -*- coding: utf-8 -*-
import json, sys
from pathlib import Path
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

v4 = json.loads(Path('eval/reports/ab_online_llm_judge_full_v4.json').read_text(encoding='utf-8'))
v6 = json.loads(Path('eval/reports/ab_online_llm_judge_full_v6.json').read_text(encoding='utf-8'))

v4_map = {d['case_id']: d for d in v4['details']}
v6_map = {d['case_id']: d for d in v6['details']}

cases = []
for line in Path('eval/golden_set_generalization_v2.jsonl').read_text(encoding='utf-8-sig').splitlines():
    if line.strip():
        cases.append(json.loads(line))
case_map = {c['id']: c for c in cases}

# 分类分析
worse_cases = []
for cid in v4_map:
    if cid not in v6_map: continue
    v4_rank = v4_map[cid]['enhanced']['retrieval'].get('rank', 0)
    v6_rank = v6_map[cid]['enhanced']['retrieval'].get('rank', 0)
    if v6_rank < v4_rank:
        case = case_map.get(cid, {})
        v4_hits = v4_map[cid]['enhanced']['retrieval'].get('hits', 0)
        v6_hits = v6_map[cid]['enhanced']['retrieval'].get('hits', 0)
        worse_cases.append({
            'id': cid,
            'query': case.get('query', ''),
            'category': case.get('category', 'unknown'),
            'scenario': case.get('scenario', 'unknown'),
            'expected_sources': case.get('expected_sources', []),
            'v4_rank': v4_rank,
            'v6_rank': v6_rank,
            'v4_hits': v4_hits,
            'v6_hits': v6_hits,
            'delta': v6_rank - v4_rank
        })

print(f"共 {len(worse_cases)} 个变差样本")
print()

# 按查询长度分析
print("=== 按查询长度分析 ===")
short = [w for w in worse_cases if len(w['query']) < 15]
medium = [w for w in worse_cases if 15 <= len(w['query']) < 30]
long = [w for w in worse_cases if len(w['query']) >= 30]
print(f"短查询(<15字): {len(short)} 条")
print(f"中查询(15-30字): {len(medium)} 条")
print(f"长查询(>=30字): {len(long)} 条")
print()

# 按 v4/v6 命中数对比
print("=== 按召回数对比 ===")
for w in worse_cases[:10]:
    q = w['query'][:40]
    print(f"{w['id']:15s} | v4_hits={w['v4_hits']} v6_hits={w['v6_hits']} | v4_rank={w['v4_rank']} v6_rank={w['v6_rank']} | {q}")
print()

# 看 v6_rank=0 的（完全未召回）
print("=== v6 完全未召回（rank=0）的样本 ===")
zero_rank = [w for w in worse_cases if w['v6_rank'] == 0]
print(f"共 {len(zero_rank)} 条")
for w in zero_rank:
    q = w['query'][:50]
    print(f"  {w['id']:15s} | v4_rank={w['v4_rank']} v4_hits={w['v4_hits']} v6_hits={w['v6_hits']} | {q}")
print()

# 分析：v6 hits 数是否下降
print("=== v6 hits 数变化统计 ===")
hits_decrease = [w for w in worse_cases if w['v6_hits'] < w['v4_hits']]
hits_same = [w for w in worse_cases if w['v6_hits'] == w['v4_hits']]
hits_increase = [w for w in worse_cases if w['v6_hits'] > w['v4_hits']]
print(f"v6 hits 减少: {len(hits_decrease)} 条")
print(f"v6 hits 不变: {len(hits_same)} 条")
print(f"v6 hits 增加: {len(hits_increase)} 条")
print()

# expected_sources 统计
print("=== 期望来源统计 ===")
has_expected = [w for w in worse_cases if w['expected_sources']]
no_expected = [w for w in worse_cases if not w['expected_sources']]
print(f"有明确期望来源: {len(has_expected)} 条")
print(f"无期望来源: {len(no_expected)} 条")

