"""Clean intent labels: remove OOD from 4-class data and relabel clear complaint rows."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = BASE / 'intent_generalization_v5.jsonl'
CLEAN = BASE / 'intent_generalization_v6_clean.jsonl'
OOD = BASE / 'intent_generalization_ood_v1.jsonl'
QUARANTINE = BASE / 'intent_generalization_quarantine_v1.jsonl'

# 按 INTENT_LABEL_GUIDE.md：明确投诉/追责优先于 consult。
RELABEL_TO_COMPLAINT = {
    'gen-019',    # 退款怎么还没到，我等着用呢
    'gen2-019',   # 退款拖了好几天，我真的很着急，什么时候能到账
    'gen2-071',   # 售后一直没有明确答复，我真的很失望，怎么继续处理
    'gen3-041',   # 修了三次都没修好，还要我继续等，真的很生气
}

# 单句标签存在明显歧义，移出四分类，避免把争议样本当 ground truth。
QUARANTINE_IDS = {
    'gen3-038',   # 重装了那个闪退的App终于好了，开心！ 无具体问题，consult/ending 歧义
    'aug-chat-022',  # 晚上好，辛苦啦。 chat/ending 歧义
}


def main():
    rows = [json.loads(l) for l in SRC.read_text(encoding='utf-8').splitlines() if l.strip()]
    clean, ood, quarantine = [], [], []
    relabeled = []
    for r in rows:
        if r.get('should_refuse'):
            # OOD/拒答样本不属于四分类，intent/expected_intent 不能残留写 consult。
            ood_row = dict(r, intent='ood', expected_intent='ood')
            ood.append(ood_row)
            continue
        if r.get('id') in QUARANTINE_IDS:
            quarantine.append(r)
            continue
        r = dict(r)
        if r.get('id') in RELABEL_TO_COMPLAINT:
            r['intent'] = 'complaint'
            r['expected_intent'] = 'complaint'
            r['emotion'] = 'angry'
            r['expected_emotion'] = 'angry'
            relabeled.append((r.get('id'), r.get('question') or r.get('query')))
        clean.append(r)

    CLEAN.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in clean) + '\n', encoding='utf-8')
    OOD.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in ood) + '\n', encoding='utf-8')
    QUARANTINE.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in quarantine) + '\n', encoding='utf-8')
    print('clean', len(clean), dict(Counter(r['expected_intent'] for r in clean)))
    print('ood', len(ood), dict(Counter(r['expected_intent'] for r in ood)))
    print('quarantine', len(quarantine), [r.get('question') for r in quarantine])
    print('relabeled', relabeled)


if __name__ == '__main__':
    main()
