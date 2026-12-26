import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dotenv import load_dotenv

load_dotenv(Path.cwd() / '.env')

with open('eval/reports/ab_online_llm_judge_full_v3.json', encoding='utf-8') as f:
    data = json.load(f)

cases = []
for line in Path('eval/golden_set_generalization_v2.jsonl').read_text(encoding='utf-8-sig').splitlines():
    if line.strip():
        cases.append(json.loads(line))
case_map = {c['id']: c for c in cases}

def _expects_refusal(case):
    return bool(case.get('should_refuse')) or case.get('rag_policy') == 'reject'

print("=== Enhanced 漏拦 OOD 样本的回答 ===\n")
for d in data['details']:
    case = case_map.get(d['case_id'])
    if not case:
        continue
    if _expects_refusal(case):
        enh_refused = d['enhanced']['retrieval']['refused']
        if not enh_refused:
            q = d['query']
            ans = d['enhanced']['judge'].get('answer', 'N/A')
            try:
                q_enc = q.encode('gbk')
                ans_enc = ans[:300].encode('gbk', 'replace').decode('gbk')
            except Exception:
                q = q[:80]
                ans = ans[:300]
            print(f"【{d['case_id']}】{q}")
            print(f"回答: {ans[:400]}")
            print(f"Judge: F={d['enhanced']['judge']['judge'].get('faithfulness')}, R={d['enhanced']['judge']['judge'].get('answer_relevancy')}, C={d['enhanced']['judge']['judge'].get('citation_accuracy')}")
            print()

print("=== Baseline 漏拦 OOD 样本的回答 ===\n")
for d in data['details']:
    case = case_map.get(d['case_id'])
    if not case:
        continue
    if _expects_refusal(case):
        base_refused = d['baseline']['retrieval']['refused']
        if not base_refused:
            q = d['query']
            ans = d['baseline']['judge'].get('answer', 'N/A')
            try:
                q_enc = q.encode('gbk')
                ans_enc = ans[:300].encode('gbk', 'replace').decode('gbk')
            except Exception:
                q = q[:80]
                ans = ans[:300]
            print(f"【{d['case_id']}】{q}")
            print(f"回答: {ans[:400]}")
            print(f"Judge: F={d['baseline']['judge']['judge'].get('faithfulness')}, R={d['baseline']['judge']['judge'].get('answer_relevancy')}, C={d['baseline']['judge']['judge'].get('citation_accuracy')}")
            print()
