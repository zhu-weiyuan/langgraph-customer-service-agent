"""Build an enlarged intent dataset: 256 v3 rows + 120 new small-class rows.

Only intent-related fields are needed for intent training; new rows keep the
same field names used by train_intent_macbert.py so the same loader works.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
V3 = BASE / 'golden_set_generalization_v3.jsonl'
AUG = BASE / 'intent_generalization_aug_v1.jsonl'
V4 = BASE / 'intent_generalization_v4.jsonl'

CHAT = [
    '嗨，晚上好。',
    '你好，今天怎么样？',
    '在吗，想跟你聊两句。',
    '你是智能客服吗？',
    '你是什么模型呀？',
    '你能做什么？',
    '你会讲笑话吗？',
    '咱们聊点日常吧。',
    '你今天心情好吗？',
    '你喜欢什么颜色？',
    '你能陪我聊聊天吗？',
    '你几岁了？',
    '你是男生还是女生？',
    '你住在哪里？',
    '你平时会学习吗？',
    '你能听懂我说话吗？',
    '你好聪明啊。',
    '你觉得我该开心一点吗？',
    '夸夸我吧。',
    '给我加个油。',
    '早上好，今天天气不错。',
    '晚上好，辛苦啦。',
    '哈喽哈喽。',
    '喂喂，能听到吗？',
    '你在线吗？',
    '你是不是机器人？',
    '你是谁开发的？',
    '你能回答问题吗？',
    '我想找你聊聊天。',
    '今天好无聊啊。',
    '你平时周末一般做什么？',
    '你会唱歌吗？',
    '你有什么爱好？',
    '你吃饭了吗？',
    '我先打个招呼。',
    '嗨，第一次用你。',
    '你回复快不快？',
    '你能陪我解闷吗？',
    '你好厉害呀。',
    '咱们随便聊聊吧。',
]

COMPLAINT = [
    '这服务真是让人无语，等了半天没人处理。',
    '你们客服就会复制粘贴，根本没回答我的问题。',
    '我已经第三次来问了，还是没人给我解决。',
    '说好的今天回复，现在都几点了还没消息。',
    '修个手机拖了一个星期，真的太耽误事了。',
    '退款申请提交好几天了，一点动静都没有。',
    '你们这样推来推去，谁受得了啊。',
    '刚买一周就降价，连个补偿都没有，太气人了。',
    '客服态度冷冰冰的，问一句答一句，太敷衍了。',
    '我话还没说完就给我结束会话，什么服务态度。',
    '之前的承诺全都不算数，你们还有没有信用。',
    '手机修完拿回来还是老毛病，这修了个寂寞。',
    '退货物流显示签收，退款却一直不处理。',
    '明明是质量问题，非要说是我人为损坏。',
    '每次转人工都要等半天，最后还是解决不了。',
    '你们这个售后流程也太折腾人了。',
    '我都解释三遍了，还让我重复描述，真让人崩溃。',
    '发了这么多消息都没人回，你们到底在不在。',
    '赠品漏发，联系客服一直让我等，等到现在也没结果。',
    '发票开错了，重开又拖了半个月，太离谱了。',
    '屏幕换完没两天又闪屏，我现在非常不满意。',
    '买的手机包装是拆过的，你们却说是全新机。',
    '说好上门取件，结果放我鸽子，白等一整天。',
    '维修费用比之前说的多了一大截，完全不透明。',
    '你们是不是根本不想处理，一直拖着我。',
    '我要求退款的诉求到现在都没人正面回应。',
    '客服一直说会反馈，结果一点回音都没有。',
    '刚过保修期一天就不给处理，太不近人情了。',
    '这手机用着一直卡，售后还说是正常现象。',
    '你们这处理速度，真是把人耐心耗光了。',
    '我投诉了两次都没人跟进，太让人失望了。',
    '发错颜色还让我自己承担运费，凭什么。',
    '维修单上写的故障和实际修的完全对不上。',
    '你们客服答非所问，根本没有在听我说话。',
    '等了快一个小时，连个排队进度都没有。',
    '手机寄过去好几天了，连签收确认都没有。',
    '已经影响我正常使用了，你们得给个说法。',
    '这服务体验太差了，我以后不会再买了。',
    '你们必须给我一个明确处理时间，不能一直拖。',
    '我现在非常生气，要求马上换机或者退款。',
]

ENDING = [
    '好的，我知道了，谢谢。',
    '明白了，没有其他问题了。',
    '那就这样，麻烦你了。',
    '清楚了，先不问了。',
    '可以了，谢谢你帮我解答。',
    '行，我照着试试，再见。',
    '都明白了，拜拜。',
    '没问题了，辛苦啦。',
    '好的，先挂了。',
    '谢谢，问题已经解决了。',
    '我这边没事了，先结束吧。',
    '了解，回头有问题再找你。',
    '嗯好，就这么办，谢谢。',
    '不用继续了，我已经清楚了。',
    '那就到这里吧，感谢。',
    '好的，不用再转了。',
    '收到，谢谢客服。',
    '我已经记下了，先这样。',
    '没有其他疑问了，再见。',
    '搞定，谢谢你的耐心解答。',
    '明白，我去操作试试，辛苦了。',
    '暂时没有问题了，拜拜。',
    '好的，我这边先关单了。',
    '知道了，谢谢你。',
    '就这样吧，不用再跟进。',
    '谢谢解答，我先撤了。',
    '可以了，我这边结束咨询。',
    '好的，之后有需要再联系。',
    '嗯，明白了，再见啦。',
    '谢谢，已经处理好了。',
    '没问题，辛苦你了。',
    '好的，不打扰了。',
    '我这边清楚了，谢谢。',
    '行，那就这样，拜拜。',
    '感谢帮忙，先到这里。',
    '好的，我按你说的操作。',
    '没事了，谢谢。',
    '了解啦，再见。',
    '谢谢，先不用继续了。',
    '好的，结束吧，麻烦你了。',
]


def make_rows(texts, label, prefix, emotion, category):
    rows = []
    for i, text in enumerate(texts, start=1):
        if label == 'chat' and i % 7 == 0:
            split, difficulty = 'boundary', 'easy'
        elif label == 'complaint' and i % 8 == 0:
            split, difficulty = 'boundary', 'medium'
        elif label == 'ending' and i % 8 == 0:
            split, difficulty = 'boundary', 'medium'
        elif i % 9 == 0:
            split, difficulty = 'colloquial', 'hard'
        else:
            split, difficulty = 'paraphrase', 'medium' if label == 'complaint' else 'easy'
        rows.append({
            'id': f'{prefix}-{i:03d}',
            'layer': 'intent_generalization',
            'split': split,
            'category': category,
            'difficulty': difficulty,
            'question': text,
            'query': text,
            'should_refuse': False,
            'intent': label,
            'expected_intent': label,
            'emotion': emotion,
            'expected_emotion': emotion,
            'source': 'manual_aug_v1',
        })
    return rows


def main():
    old = [json.loads(l) for l in V3.read_text(encoding='utf-8').splitlines() if l.strip()]
    old_texts = {(r.get('question') or r.get('query') or '').strip() for r in old}
    new = []
    new += make_rows(CHAT, 'chat', 'aug-chat', 'neutral', '闲聊与结束')
    new += make_rows(COMPLAINT, 'complaint', 'aug-complaint', 'angry', '投诉与情绪安抚')
    new += make_rows(ENDING, 'ending', 'aug-ending', 'happy', '闲聊与结束')

    dup_new = [r['question'] for r in new if r['question'] in old_texts]
    if dup_new:
        raise SystemExit('duplicates with v3: ' + str(dup_new))
    if len({r['question'] for r in new}) != len(new):
        raise SystemExit('duplicates inside new rows')

    AUG.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in new) + '\n', encoding='utf-8')
    combined = old + new
    V4.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in combined) + '\n', encoding='utf-8')
    print('aug', len(new), dict(Counter(r['expected_intent'] for r in new)))
    print('v4', len(combined), dict(Counter(r['expected_intent'] for r in combined)))


if __name__ == '__main__':
    main()
