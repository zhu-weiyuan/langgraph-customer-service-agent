# -*- coding: utf-8 -*-
import json, sys
from pathlib import Path
from collections import Counter, defaultdict

sys.stdout.reconfigure(encoding='utf-8', errors='replace')

cases = []
for line in Path('eval/golden_set_generalization_v2.jsonl').read_text(encoding='utf-8-sig').splitlines():
    if line.strip():
        cases.append(json.loads(line))

print(f"总样本数: {len(cases)}")
print()

# 1. 按类别统计
print("=== 按类别分布 ===")
categories = Counter(c.get('category', 'unknown') for c in cases)
for cat, cnt in categories.most_common():
    print(f"  {cat:20s}: {cnt:3d} ({cnt/len(cases)*100:.1f}%)")
print()

# 2. 按场景统计
print("=== 按场景分布 ===")
scenarios = Counter(c.get('scenario', 'unknown') for c in cases)
for sc, cnt in scenarios.most_common(15):
    print(f"  {sc:25s}: {cnt:3d}")
print()

# 3. 查询长度分析
print("=== 查询长度分析 ===")
lengths = [len(c['query']) for c in cases]
print(f"  最短: {min(lengths)} 字")
print(f"  最长: {max(lengths)} 字")
print(f"  平均: {sum(lengths)/len(lengths):.1f} 字")
print(f"  中位数: {sorted(lengths)[len(lengths)//2]} 字")
print()
short = [c for c in cases if len(c['query']) < 15]
medium = [c for c in cases if 15 <= len(c['query']) < 30]
long = [c for c in cases if len(c['query']) >= 30]
print(f"  短查询 (<15字): {len(short)} ({len(short)/len(cases)*100:.1f}%)")
print(f"  中查询 (15-30字): {len(medium)} ({len(medium)/len(cases)*100:.1f}%)")
print(f"  长查询 (>=30字): {len(long)} ({len(long)/len(cases)*100:.1f}%)")
print()

# 4. 情绪分布
print("=== 情绪分布 ===")
emotions = Counter(c.get('emotion', 'neutral') for c in cases)
for emo, cnt in emotions.most_common():
    print(f"  {emo:15s}: {cnt:3d} ({cnt/len(cases)*100:.1f}%)")
print()

# 5. OOD（域外）样本
print("=== 域外（OOD）样本 ===")
ood_cases = [c for c in cases if c.get('expected_policy') == 'refuse']
print(f"  OOD 样本: {len(ood_cases)} ({len(ood_cases)/len(cases)*100:.1f}%)")
for c in ood_cases:
    print(f"    - {c['query'][:60]}")
print()

# 6. 多轮对话
print("=== 多轮对话样本 ===")
multi_turn = [c for c in cases if 'gen2-' in c['id']]
print(f"  多轮样本: {len(multi_turn)} ({len(multi_turn)/len(cases)*100:.1f}%)")
print()

# 7. 复杂查询特征
print("=== 复杂查询特征 ===")
# 包含多个实体/概念
multi_entity = []
complex_keywords = ['和', '或者', '以及', '还是', '但是', '不过', '顺便', '另外', '同时']
for c in cases:
    if any(kw in c['query'] for kw in complex_keywords):
        multi_entity.append(c)
print(f"  多概念组合查询: {len(multi_entity)} ({len(multi_entity)/len(cases)*100:.1f}%)")
for c in multi_entity[:10]:
    print(f"    - {c['query'][:60]}")
print()

# 8. 情绪强度
print("=== 情绪强度分布 ===")
intensities = Counter(c.get('emotion_intensity', 1) for c in cases)
for intensity, cnt in sorted(intensities.items()):
    print(f"  强度 {intensity}: {cnt:3d} ({cnt/len(cases)*100:.1f}%)")
print()

# 9. 期望来源
print("=== 期望来源（expected_sources）===")
has_sources = [c for c in cases if c.get('expected_sources')]
no_sources = [c for c in cases if not c.get('expected_sources')]
print(f"  有明确期望来源: {len(has_sources)} ({len(has_sources)/len(cases)*100:.1f}%)")
print(f"  无期望来源: {len(no_sources)} ({len(no_sources)/len(cases)*100:.1f}%)")
print()

# 10. 口语化程度
print("=== 口语化程度 ===")
colloquial_markers = ['咋', '啥', '咋办', '咋回事', '呢', '吗', '啊', '哦', '嘛', '吧']
colloquial = [c for c in cases if any(m in c['query'] for m in colloquial_markers)]
print(f"  口语化查询: {len(colloquial)} ({len(colloquial)/len(cases)*100:.1f}%)")

