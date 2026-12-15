# -*- coding: utf-8 -*-
import json, sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

cases = []
for line in Path('eval/golden_set_generalization_v2.jsonl').read_text(encoding='utf-8-sig').splitlines():
    if line.strip():
        cases.append(json.loads(line))

# 从 v4/v6 结果看哪些样本最难
v4 = json.loads(Path('eval/reports/ab_online_llm_judge_full_v4.json').read_text(encoding='utf-8'))
v6 = json.loads(Path('eval/reports/ab_online_llm_judge_full_v6.json').read_text(encoding='utf-8'))

v4_map = {d['case_id']: d for d in v4['details']}
v6_map = {d['case_id']: d for d in v6['details']}

# 找出在 v4 和 v6 都未召回的样本（最难）
hard_cases = []
for c in cases:
    cid = c['id']
    if cid in v4_map and cid in v6_map:
        v4_rank = v4_map[cid]['enhanced']['retrieval'].get('rank', 0)
        v6_rank = v6_map[cid]['enhanced']['retrieval'].get('rank', 0)
        if v4_rank == 0 and v6_rank == 0:
            hard_cases.append({
                'id': cid,
                'query': c['query'],
                'category': c.get('category', 'unknown'),
                'emotion': c.get('emotion', 'neutral')
            })

print(f"=== 最难样本（v4 和 v6 都未召回，rank=0）===")
print(f"共 {len(hard_cases)} 条")
for h in hard_cases:
    print(f"  [{h['id']}] {h['query']}")
    print(f"    类别: {h['category']}, 情绪: {h['emotion']}")
print()

# 找出召回率最低的样本（rank <= 2）
low_rank = []
for c in cases:
    cid = c['id']
    if cid in v4_map:
        v4_rank = v4_map[cid]['enhanced']['retrieval'].get('rank', 0)
        if v4_rank <= 2:
            low_rank.append({
                'id': cid,
                'query': c['query'],
                'category': c.get('category', 'unknown'),
                'v4_rank': v4_rank,
                'v6_rank': v6_map[cid]['enhanced']['retrieval'].get('rank', 0) if cid in v6_map else 0
            })

print(f"=== 低召回样本（v4 rank <= 2）===")
print(f"共 {len(low_rank)} 条")
low_rank_sorted = sorted(low_rank, key=lambda x: x['v4_rank'])
for lr in low_rank_sorted[:20]:
    print(f"  [{lr['id']}] {lr['query'][:50]}")
    print(f"    v4_rank={lr['v4_rank']}, v6_rank={lr['v6_rank']}, 类别={lr['category']}")
print()

# 分析难度特征
print("=== 难度特征分析 ===")
# 1. OOD 检测难度
ood_like = [c for c in cases if any(kw in c['query'] for kw in ['股票', 'App', 'AGV', '音箱', '平板', '笔记本', '订票', '医疗', '代码', 'Python'])]
print(f"类 OOD 查询（容易误判）: {len(ood_like)} 条")
for o in ood_like[:10]:
    print(f"  - {o['query']}")
print()

# 2. 模糊查询
vague = [c for c in cases if len(c['query']) < 10 or '怎么' not in c['query'] and '什么' not in c['query'] and '如何' not in c['query']]
print(f"模糊/极短查询: {len([c for c in cases if len(c['query']) < 10])} 条")
for v in [c for c in cases if len(c['query']) < 10]:
    print(f"  - {v['query']}")
print()

# 3. 多轮依赖前文
multi_dependent = [c for c in cases if 'gen2-' in c['id'] and any(kw in c['query'] for kw in ['那', '这', '刚才', '还', '也', '顺便', '另外'])]
print(f"多轮上下文依赖: {len(multi_dependent)} 条")
for m in multi_dependent[:10]:
    print(f"  - {m['query']}")

