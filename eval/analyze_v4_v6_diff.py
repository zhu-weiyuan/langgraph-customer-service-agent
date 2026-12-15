# -*- coding: utf-8 -*-
import json, sys
from pathlib import Path
from collections import defaultdict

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

# 分类：召回变差 / 召回变好 / 召回不变
worse = []
better = []
unchanged = []

for cid in v4_map:
    if cid not in v6_map:
        continue
    
    v4_enh = v4_map[cid]['enhanced']['retrieval']
    v6_enh = v6_map[cid]['enhanced']['retrieval']
    
    v4_rank = v4_enh.get('rank', 0)
    v6_rank = v6_enh.get('rank', 0)
    
    case = case_map.get(cid, {})
    query = case.get('query', 'unknown')
    category = case.get('category', 'unknown')
    scenario = case.get('scenario', 'unknown')
    
    if v6_rank < v4_rank:  # rank 下降 = 变差（0 表示未召回）
        worse.append({
            'id': cid, 'query': query, 'category': category, 'scenario': scenario,
            'v4_rank': v4_rank, 'v6_rank': v6_rank, 'delta': v6_rank - v4_rank
        })
    elif v6_rank > v4_rank:
        better.append({
            'id': cid, 'query': query, 'category': category, 'scenario': scenario,
            'v4_rank': v4_rank, 'v6_rank': v6_rank, 'delta': v6_rank - v4_rank
        })
    else:
        unchanged.append({
            'id': cid, 'query': query, 'v4_rank': v4_rank, 'v6_rank': v6_rank
        })

print(f"召回变差: {len(worse)} 条")
print(f"召回变好: {len(better)} 条")
print(f"召回不变: {len(unchanged)} 条")
print()

# 按类别分组变差的样本
worse_by_category = defaultdict(list)
for w in worse:
    worse_by_category[w['category']].append(w)

print("=== 变差样本按类别分布 ===")
for cat, items in sorted(worse_by_category.items(), key=lambda x: -len(x[1])):
    print(f"{cat}: {len(items)} 条")
print()

# 按 scenario 分组
worse_by_scenario = defaultdict(list)
for w in worse:
    worse_by_scenario[w['scenario']].append(w)

print("=== 变差样本按场景分布 ===")
for sc, items in sorted(worse_by_scenario.items(), key=lambda x: -len(x[1])):
    print(f"{sc}: {len(items)} 条")
print()

# 打印前 20 个变差最严重的样本
print("=== Top 20 变差最严重的样本 ===")
worse_sorted = sorted(worse, key=lambda x: x['delta'])
for i, w in enumerate(worse_sorted[:20], 1):
    q = w['query'][:50] if len(w['query']) <= 50 else w['query'][:50] + '...'
    print(f"{i}. [{w['id']}] {q}")
    print(f"   v4_rank={w['v4_rank']} → v6_rank={w['v6_rank']} (Δ={w['delta']}) | {w['scenario']} | {w['category']}")
print()

# 打印前 10 个变好的样本
print("=== Top 10 变好最明显的样本 ===")
better_sorted = sorted(better, key=lambda x: -x['delta'])
for i, b in enumerate(better_sorted[:10], 1):
    q = b['query'][:50] if len(b['query']) <= 50 else b['query'][:50] + '...'
    print(f"{i}. [{b['id']}] {q}")
    print(f"   v4_rank={b['v4_rank']} → v6_rank={b['v6_rank']} (Δ={b['delta']}) | {b['scenario']} | {b['category']}")

