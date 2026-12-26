"""Add 60 harder small-class samples to v4 and produce v5 (436 rows)."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
V4 = BASE / 'intent_generalization_v4.jsonl'
OUT = BASE / 'intent_generalization_v5.jsonl'

CHAT_HARD = [
    '我刚打开页面，还没想好问什么。',
    '你先别急着结束，我组织一下语言。',
    '我这边现在方便说话。',
    '我先理一理思路。',
    '你还在处理吗？',
    '我这个问题可能有点长。',
    '我是不是进错地方了？',
    '我刚刚是不是发错窗口了？',
    '你先等我组织一下语言。',
    '我还没跟上你刚才的意思。',
    '你是随时都在吗？',
    '我先确认一下，现在是人工还是自动回复？',
    '我这边有点吵，等一下再说。',
    '你说话的方式还挺特别的。',
    '你刚才那句话是什么意思？',
    '我想先问个题外话。',
    '我打字有点慢，你等一下。',
    '我们这是第一次对话吧？',
    '你先给我一点提示，我不知道怎么描述。',
    '我一时间不知道该问什么。',
]

COMPLAINT_HARD = [
    '行，那我再等三天看看。',
    '你们每次都这么说。',
    '我知道了，反正也没人管。',
    '那我这手机就一直这样用着？',
    '我理解你们有流程，但我已经等很久了。',
    '你们规定是规定，我的损失谁负责？',
    '我也不想为难你，可这事总得有人管。',
    '你们自己觉得这个结果合理吗？',
    '每次都要我主动问才有人动。',
    '看来只能一直等下去了。',
    '你们说会处理，我记着这句话。',
    '这么大的问题，就一句正常现象？',
    '我是不是还得再跑一趟？',
    '这已经影响到我工作了。',
    '我也不要求别的，就想有人给个准话。',
    '你们这样安排，我很难接受。',
    '我都按你们说的做了，结果还是这样。',
    '我不想每次都从头解释。',
    '所以现在还是没人能处理，对吧？',
    '原来这就是你们的处理方式。',
]

ENDING_HARD = [
    '行，那我去试试。',
    '我知道了，先放这儿吧。',
    '那就先这么办。',
    '好，我先去忙。',
    '可以，我这边没有别的了。',
    '我大概明白了。',
    '你先忙你的吧。',
    '行，有进展再说。',
    '好，我这边可以了。',
    '我知道了，你们忙吧。',
    '那我先按这个来。',
    '先放着吧，我自己看看。',
    '嗯，我再考虑一下。',
    '行，我这边先放下。',
    '那先不弄了。',
    '可以了，我这边没别的事。',
    '好，暂时不用了。',
    '明白了，我先自己弄。',
    '那我先去忙别的了。',
    '行，我这边结束了。',
]


def make_rows(texts, label, prefix, emotion, category):
    rows = []
    for i, text in enumerate(texts, start=1):
        split = 'implicit_entity' if i % 4 == 0 else 'colloquial'
        rows.append({
            'id': f'{prefix}-{i:03d}',
            'layer': 'intent_generalization',
            'split': split,
            'category': category,
            'difficulty': 'hard',
            'question': text,
            'query': text,
            'should_refuse': False,
            'intent': label,
            'expected_intent': label,
            'emotion': emotion,
            'expected_emotion': emotion,
            'source': 'manual_hard_aug_v1',
        })
    return rows


def main():
    old = [json.loads(l) for l in V4.read_text(encoding='utf-8').splitlines() if l.strip()]
    old_texts = {(r.get('question') or r.get('query') or '').strip() for r in old}
    new = []
    new += make_rows(CHAT_HARD, 'chat', 'hard-chat', 'neutral', '闲聊与结束')
    new += make_rows(COMPLAINT_HARD, 'complaint', 'hard-complaint', 'angry', '投诉与情绪安抚')
    new += make_rows(ENDING_HARD, 'ending', 'hard-ending', 'happy', '闲聊与结束')

    dup_old = [r['question'] for r in new if r['question'] in old_texts]
    if dup_old:
        raise SystemExit('duplicates with v4: ' + str(dup_old))
    if len({r['question'] for r in new}) != len(new):
        raise SystemExit('duplicates inside hard rows')

    combined = old + new
    OUT.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in combined) + '\n', encoding='utf-8')
    print('hard_aug', len(new), dict(Counter(r['expected_intent'] for r in new)))
    print('v5', len(combined), dict(Counter(r['expected_intent'] for r in combined)))
    print('v5 difficulty', dict(Counter(r['difficulty'] for r in combined)))


if __name__ == '__main__':
    main()
