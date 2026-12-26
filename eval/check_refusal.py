import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dotenv import load_dotenv

load_dotenv(Path.cwd() / '.env')

with open('eval/reports/ab_online_llm_judge_full_v3.json', encoding='utf-8') as f:
    data = json.load(f)

# Load original cases
cases = []
for line in Path('eval/golden_set_generalization_v2.jsonl').read_text(encoding='utf-8-sig').splitlines():
    if line.strip():
        cases.append(json.loads(line))
case_map = {c['id']: c for c in cases}

def _expects_refusal(case):
    return bool(case.get('should_refuse')) or case.get('rag_policy') == 'reject'

print("=== Enhanced 漏拦的 OOD 样本 ===")
for d in data['details']:
    case = case_map.get(d['case_id'])
    if not case:
        continue
    if _expects_refusal(case):
        enh_refused = d['enhanced']['retrieval']['refused']
        if not enh_refused:
            q = d['query']
            try:
                q.encode('gbk')
                print(f"  {d['case_id']}: {q[:80]}")
            except Exception:
                print(f"  {d['case_id']}: [含非BMP字符]")

print("\n=== Baseline 漏拦的 OOD 样本 ===")
for d in data['details']:
    case = case_map.get(d['case_id'])
    if not case:
        continue
    if _expects_refusal(case):
        base_refused = d['baseline']['retrieval']['refused']
        if not base_refused:
            q = d['query']
            try:
                q.encode('gbk')
                print(f"  {d['case_id']}: {q[:80]}")
            except Exception:
                print(f"  {d['case_id']}: [含非BMP字符]")

# 统计总 OOD 数
ood_cases = [c for c in cases if _expects_refusal(c)]
print(f"\n总 OOD 样本数: {len(ood_cases)}")
