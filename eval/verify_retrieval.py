# -*- coding: utf-8 -*-
import os, sys
from pathlib import Path
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dotenv import load_dotenv
load_dotenv(Path.cwd() / '.env')
from agent.rag_backend import retrieve

tests = [
    '家里的无线网怎么都连不上手机',
    '手机彻底没反应，按电源键也不亮',
    '这台红米用着咋这么卡，动不动就转圈',
    '相机拍啥都糊，咋整',
    '手机提示空间爆了，怎么腾地方',
    '我昨天买的现在便宜了，能补差价吗',
    '刚拆封就发现屏幕裂了，该找谁',
    '在国外还能用这张卡上网吗',
    '小米云备份平时怎么开启',
    '股票软件怎么闪退',
    'WiFi 一直断开怎么排查',
    '手机突然发烫又掉电快怎么办',
    '售后一直没有明确答复怎么继续处理',
    '预算两千左右想买性能强一点的',
]
out = []
for q in tests:
    hits = retrieve(q, 5)
    srcs = [h.get('source') for h in hits[:3]]
    out.append(f'{srcs}  <- {q[:25]}')
Path('eval/verify_retrieval.txt').write_text('\n'.join(out), encoding='utf-8')
print('DONE')
