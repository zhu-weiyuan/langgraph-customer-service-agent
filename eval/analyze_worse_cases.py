# -*- coding: utf-8 -*-
import json, sys
from pathlib import Path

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

# 找出变差的 Top 5
worse = []
for cid in v4_map:
    if cid not in v6_map:
        continue
    v4_enh = v4_map[cid]['enhanced']
    v6_enh = v6_map[cid]['enhanced']
    v4_rank = v4_enh.get('retrieval', {}).get('rank', 0)
    v6_rank = v6_enh.get('retrieval', {}).get('rank', 0)
    if v6_rank < v4_rank:
        worse.append({
            'id': cid, 'query': case_map[cid]['query'],
            'v4_rank': v4_rank, 'v6_rank': v6_rank, 'delta': v6_rank - v4_rank,
            'v4_data': v4_enh, 'v6_data': v6_enh
        })

worse_sorted = sorted(worse, key=lambda x: x['delta'])[:5]

for i, w in enumerate(worse_sorted, 1):
    print(f"{'='*80}")
    print(f"案例 {i}: [{w['id']}] {w['query']}")
    print(f"v4_rank={w['v4_rank']} → v6_rank={w['v6_rank']} (Δ={w['delta']})")
    print()
    
    print("【v4 检索结果 Top 5】")
    v4_rag = w['v4_data'].get('rag_results', [])
    if isinstance(v4_rag, list):
        for j, hit in enumerate(v4_rag[:5], 1):
            src = hit.get('source', 'unknown')
            score = hit.get('score', 0)
            rr_score = hit.get('rerank_score', 0)
            rr_provider = hit.get('reranker_provider', 'rule')
            text = hit.get('text', '')[:80].replace('\n', ' ')
            print(f"  {j}. {src} | score={score:.3f} rerank={rr_score:.3f} ({rr_provider})")
            print(f"     {text}...")
    else:
        print(f"  (empty or invalid: {type(v4_rag)})")
    print()
    
    print("【v6 检索结果 Top 5】")
    v6_rag = w['v6_data'].get('rag_results', [])
    if isinstance(v6_rag, list):
        for j, hit in enumerate(v6_rag[:5], 1):
            src = hit.get('source', 'unknown')
            score = hit.get('score', 0)
            rr_score = hit.get('rerank_score', 0)
            rr_provider = hit.get('reranker_provider', 'rule')
            text = hit.get('text', '')[:80].replace('\n', ' ')
            print(f"  {j}. {src} | score={score:.3f} rerank={rr_score:.3f} ({rr_provider})")
            print(f"     {text}...")
    else:
        print(f"  (empty or invalid: {type(v6_rag)})")
    print()
    
    print("【Golden 答案期望来源】")
    golden = case_map[w['id']]
    expected = golden.get('expected_sources', [])
    print(f"  {expected}")
    print()

