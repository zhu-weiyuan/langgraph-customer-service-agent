# -*- coding: utf-8 -*-
import json, sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

# 读取所有 KB 文档内容
kb_content = []
for md in Path('knowledge').glob('*.md'):
    kb_content.append(md.read_text(encoding='utf-8').lower())
kb_full = '\n'.join(kb_content)

# 读取评测集
cases = []
for line in Path('eval/golden_set_generalization_v2.jsonl').read_text(encoding='utf-8-sig').splitlines():
    if line.strip():
        cases.append(json.loads(line))

# 读取 v4 结果，找出未召回的
v4 = json.loads(Path('eval/reports/ab_online_llm_judge_full_v4.json').read_text(encoding='utf-8'))
v4_map = {d['case_id']: d for d in v4['details']}

# 分析未召回样本是否真的超纲
out_of_scope = []
kb_coverage_missing = []

for c in cases:
    cid = c['id']
    if cid not in v4_map:
        continue
    v4_rank = v4_map[cid]['enhanced']['retrieval'].get('rank', 0)
    
    if v4_rank == 0:  # 未召回
        query = c['query']
        category = c.get('category', 'unknown')
        
        # 判断是否真的超纲
        # 1. 闲聊/结束语/无关请求 - 本来就不应召回
        if category in ['闲聊', '结束语', '无关请求']:
            out_of_scope.append({
                'id': cid,
                'query': query,
                'category': category,
                'reason': '非业务查询，无需KB'
            })
        else:
            # 2. 业务查询但 KB 没覆盖
            # 提取查询关键概念
            key_concepts = []
            if 'wifi' in query.lower() or '无线网' in query or 'Wi-Fi' in query or 'WIFI' in query:
                key_concepts.append('WiFi连接')
            if '卡' in query or '性能' in query:
                key_concepts.append('性能卡顿')
            if '烫' in query or '发热' in query:
                key_concepts.append('发热')
            if '糊' in query or '相机' in query or '拍照' in query:
                key_concepts.append('相机画质')
            if '空间' in query or '存储' in query:
                key_concepts.append('存储清理')
            if '预算' in query or '买' in query:
                key_concepts.append('购买导购')
            if '国外' in query or '出国' in query or '漫游' in query:
                key_concepts.append('国际漫游')
            if '掉电' in query or '耗电' in query:
                key_concepts.append('待机耗电')
            
            kb_coverage_missing.append({
                'id': cid,
                'query': query,
                'category': category,
                'missing_concepts': key_concepts if key_concepts else ['未知领域']
            })

print(f"=== 超纲题（非业务查询）===")
print(f"共 {len(out_of_scope)} 条 - 这些本来就不应该从 KB 召回")
for o in out_of_scope[:15]:
    print(f"  [{o['id']}] {o['query']}")
    print(f"    类别: {o['category']}, 原因: {o['reason']}")
print()

print(f"=== KB 覆盖缺口（真正的业务超纲题）===")
print(f"共 {len(kb_coverage_missing)} 条 - 这些是真实业务需求但 KB 未覆盖")

# 按缺失概念分组
from collections import defaultdict
missing_by_concept = defaultdict(list)
for m in kb_coverage_missing:
    for concept in m['missing_concepts']:
        missing_by_concept[concept].append(m)

for concept, items in sorted(missing_by_concept.items(), key=lambda x: len(x[1]), reverse=True):
    print(f"\n【缺失专题: {concept}】({len(items)} 条)")
    for item in items[:5]:
        print(f"  [{item['id']}] {item['query']}")

