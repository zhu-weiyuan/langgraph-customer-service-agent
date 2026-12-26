"""Balanced-label intent experiment (train/val/test = 216/16/24, test 6 per class).

This is a supplementary script to train_intent_macbert.py. It keeps the same
TF-IDF / MacBERT definitions and evaluation functions, but changes the split
so validation and test have exactly 4 and 6 examples per intent, avoiding the
old 28/3/4/4 test set where consult dominated accuracy and chat had only 3 items.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.train_intent_macbert import (  # noqa: E402
    CASE_TYPES,
    LABELS,
    load_rows,
    run_macbert,
    run_tfidf,
    save_splits,
)

TEST_PER_CLASS = 6
VAL_PER_CLASS = 4


def make_balanced_splits(rows, seed_start: int = 42, test_per_class: int = TEST_PER_CLASS,
                         val_per_class: int = VAL_PER_CLASS):
    by_label = defaultdict(list)
    for i, row in enumerate(rows):
        by_label[row['_label']].append(i)

    for label in LABELS:
        need = test_per_class + val_per_class
        if len(by_label[label]) < need:
            raise ValueError(
                f'not enough rows for {label}: {len(by_label[label])} < test {test_per_class} + val {val_per_class}'
            )

    def split_once(seed):
        rng = random.Random(seed)
        tr, va, te = [], [], []
        for label in LABELS:
            ids = list(by_label[label])
            rng.shuffle(ids)
            te.extend(ids[:test_per_class])
            va.extend(ids[test_per_class:test_per_class + val_per_class])
            tr.extend(ids[test_per_class + val_per_class:])
        return sorted(tr), sorted(va), sorted(te)

    best = None
    best_seed = seed_start
    for seed in range(seed_start, seed_start + 2000):
        tr, va, te = split_once(seed)
        test_ct = Counter(rows[i]['_case_type'] for i in te)
        val_ct = Counter(rows[i]['_case_type'] for i in va)
        if min(test_ct.get(x, 0) for x in CASE_TYPES) < 1:
            continue
        if min(val_ct.get(x, 0) for x in CASE_TYPES) < 1:
            continue
        test_hard_ratio = sum(1 for i in te if rows[i].get('difficulty') == 'hard') / len(te)
        val_hard_ratio = sum(1 for i in va if rows[i].get('difficulty') == 'hard') / len(va)
        score = (
            round(-(abs(test_hard_ratio - 0.33) + abs(val_hard_ratio - 0.33)), 4),
            round(min(test_hard_ratio, val_hard_ratio), 4),
            sum(min(test_ct.get(x, 0), 3) for x in CASE_TYPES),
            sum(min(val_ct.get(x, 0), 3) for x in CASE_TYPES),
        )
        if best is None or score > best:
            best = score
            best_seed = seed
    tr, va, te = split_once(best_seed)
    print(
        f'[split] selected seed={best_seed}; sizes train={len(tr)}, val={len(va)}, test={len(te)}; '
        f'test_labels={dict(Counter(rows[i]["_label"] for i in te))}',
        flush=True,
    )
    return tr, va, te, best_seed


def main():
    parser = argparse.ArgumentParser()
    base = Path(__file__).resolve().parent
    parser.add_argument('--data', default=str(base / 'golden_set_generalization_v3.jsonl'))
    parser.add_argument('--test-per-class', type=int, default=TEST_PER_CLASS)
    parser.add_argument('--val-per-class', type=int, default=VAL_PER_CLASS)
    parser.add_argument('--model', default='hfl/chinese-macbert-base')
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--epochs', type=int, default=6)
    parser.add_argument('--batch-size', type=int, default=16)
    parser.add_argument('--max-length', type=int, default=64)
    parser.add_argument('--lr', type=float, default=3e-5)
    parser.add_argument('--output', default=str(base / 'reports' / 'intent_macbert_balanced_report.json'))
    parser.add_argument('--split-dir', default=str(base / 'splits' / 'intent_macbert_v4_balanced'))
    parser.add_argument('--checkpoint-dir', default=str(base / 'reports' / 'intent_macbert_balanced_checkpoint'))
    args = parser.parse_args()

    data_path = Path(args.data)
    rows = load_rows(data_path)
    train_idx, val_idx, test_idx, split_seed = make_balanced_splits(
        rows, args.seed, args.test_per_class, args.val_per_class
    )
    train_rows = [rows[i] for i in train_idx]
    val_rows = [rows[i] for i in val_idx]
    test_rows = [rows[i] for i in test_idx]
    manifest = save_splits(rows, train_idx, val_idx, test_idx, Path(args.split_dir))
    print('[split] manifest=' + json.dumps(manifest, ensure_ascii=False), flush=True)

    tfidf_result, pipe = run_tfidf(train_rows, val_rows, test_rows)
    macbert_result, model, tokenizer, device = run_macbert(
        train_rows, val_rows, test_rows, args, Path(args.checkpoint_dir)
    )

    report = {
        'dataset': str(data_path),
        'dataset_size': len(rows),
        'label_distribution': dict(Counter(r['_label'] for r in rows)),
        'case_type_distribution': dict(Counter(r['_case_type'] for r in rows)),
        'split_design': {
            'test_per_class': args.test_per_class,
            'val_per_class': args.val_per_class,
            'note': 'Test and val are label-balanced by construction; train keeps remaining data.',
        },
        'split_seed': split_seed,
        'split_manifest': manifest,
        'tfidf': tfidf_result,
        'macbert': macbert_result,
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\n=== BALANCED TEST SUMMARY ===', flush=True)
    for name, m in (('tfidf', tfidf_result['test']), ('macbert', macbert_result['test'])):
        print(f"{name}: accuracy={m['accuracy']:.4f}, macro_f1={m['macro_f1']:.4f}", flush=True)
    print(f'report saved: {out}', flush=True)


if __name__ == '__main__':
    main()
