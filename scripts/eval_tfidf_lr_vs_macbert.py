"""Fair three-way comparison after dataset cleanup: TF-IDF+LR vs old/new MacBERT.

- TF-IDF+LR freshly fitted ONLY on v7_clean train (315 rows) using exact pipeline
  params from eval/train_intent_macbert.py run_tfidf.
- MacBERT uses production MacBertIntentClassifier (max_length=64, LABELS order).
- Four-class test sets contain NO OOD/rejection samples in their denominators.
- OOD 31 rows are evaluated separately (forced-pred distribution, confidence,
  threshold tradeoff and ROC-AUC of max_prob separating OOD from in-domain).
"""
from __future__ import annotations

import json
import os
import pickle
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    roc_auc_score,
)
from sklearn.pipeline import Pipeline

CS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CS))
os.chdir(CS)

LABELS = ["consult", "chat", "complaint", "ending"]
MAX_LEN = 64


def load_jsonl(p: Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def text_of(r: dict) -> str:
    return (r.get("question") or r.get("query") or "").strip()


train_dir = CS / "eval/splits/intent_macbert_v7_clean"
train_rows = load_jsonl(train_dir / "train.jsonl")
val_rows = load_jsonl(train_dir / "val.jsonl")
test_rows = load_jsonl(train_dir / "test.jsonl")
assert len(train_rows) == 315 and len(val_rows) == 40 and len(test_rows) == 48

v3_dir = CS / "eval/splits/intent_macbert_v3"
v3_tv = load_jsonl(v3_dir / "train.jsonl") + load_jsonl(v3_dir / "val.jsonl")
v3_tv_ids = {r["id"] for r in v3_tv}
v3_tv_texts = {text_of(r) for r in v3_tv}

v7_train_ids = {r["id"] for r in train_rows} | {r["id"] for r in val_rows}
v7_train_texts = {text_of(r) for r in train_rows} | {text_of(r) for r in val_rows}

fair_prev = json.loads((CS / "eval/reports/intent_checkpoint_fair_compare_20261225.json").read_text(encoding="utf-8"))
common_ids = set(fair_prev["common_ids"])
common_rows = [r for r in test_rows if r["id"] in common_ids]
assert len(common_rows) == 29, f"expected 29 common rows, got {len(common_rows)}"
# verify zero overlap of common_rows with both v7 train/val and v3 train/val
assert all(r["id"] not in v7_train_ids and text_of(r) not in v7_train_texts for r in common_rows)
assert all(r["id"] not in v3_tv_ids and text_of(r) not in v3_tv_texts for r in common_rows)

overlap_v7test_with_v3tv = sum(1 for r in test_rows if r["id"] in v3_tv_ids or text_of(r) in v3_tv_texts)
ood_rows = load_jsonl(CS / "eval/intent_generalization_ood_v1.jsonl")

# ── 1. Train TF-IDF + LR (exact params from train_intent_macbert.run_tfidf) ──
t0 = time.perf_counter()
pipe = Pipeline([
    ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(1, 3), min_df=1)),
    ("clf", LogisticRegression(max_iter=2000, class_weight="balanced", C=5.0)),
])
pipe.fit([text_of(r) for r in train_rows], [r["intent"] for r in train_rows])
fit_ms = (time.perf_counter() - t0) * 1000
with tempfile.NamedTemporaryFile(suffix=".pkl", delete=False) as tf:
    pickle.dump(pipe, tf)
    tmp_pkl = tf.name
model_disk_mb = round(os.path.getsize(tmp_pkl) / (1024 * 1024), 3)
os.unlink(tmp_pkl)
vocab_size = int(len(pipe.named_steps["tfidf"].get_feature_names_out()))

feature_names = pipe.named_steps["tfidf"].get_feature_names_out()
clf = pipe.named_steps["clf"]
top_features = {}
for ci, label in enumerate(clf.classes_):
    order = np.argsort(clf.coef_[ci])[::-1][:10]
    top_features[str(label)] = [{"ngram": str(feature_names[j]), "w": round(float(clf.coef_[ci][j]), 2)} for j in order]

# ── 2. Load production MacBERT classifiers ──
from agent.intent_classifier import MacBertIntentClassifier

new_mb = MacBertIntentClassifier(CS / "eval/reports/intent_macbert_clean_v7_checkpoint", device="auto", max_length=MAX_LEN)
old_mb = MacBertIntentClassifier(CS / "eval/reports/intent_macbert_checkpoint", device="auto", max_length=MAX_LEN)


def tfidf_proba_batch(texts: list[str]):
    probs = pipe.predict_proba(texts)
    classes = list(clf.classes_)
    out = []
    for p in probs:
        vec = {lbl: float(p[classes.index(lbl)]) for lbl in LABELS}
        out.append(vec)
    return out


import torch


def mb_proba_batch(mb: MacBertIntentClassifier, texts: list[str]):
    mb.predict(texts[0])  # ensure loaded
    out = []
    for t in texts:
        enc = mb._tokenizer(t, return_tensors="pt", truncation=True, max_length=mb.max_length, padding=True)
        enc = {k: v.to(mb._device) for k, v in enc.items()}
        with torch.no_grad():
            logits = mb._model(**enc).logits
            probs = torch.softmax(logits, dim=-1)[0]
        vec = {LABELS[i]: float(probs[i].item()) for i in range(len(LABELS))}
        out.append(vec)
    return out


def metrics_from_proba(rows: list[dict], proba_list: list[dict]) -> dict:
    y_true = [r["intent"] for r in rows]
    y_pred = [max(p, key=p.get) for p in proba_list]
    confs = [max(p.values()) for p in proba_list]
    lowconf = sum(1 for c in confs if c < 0.5) / len(rows)
    per_class = {}
    for lbl in LABELS:
        idxs = [i for i, y in enumerate(y_true) if y == lbl]
        tp = sum(1 for i in idxs if y_pred[i] == lbl)
        pred_n = sum(1 for y in y_pred if y == lbl)
        prec = tp / pred_n if pred_n else 0.0
        rec = tp / len(idxs) if idxs else 0.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        per_class[lbl] = {"precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4), "support": len(idxs)}
    wrong_confs = [confs[i] for i in range(len(rows)) if y_true[i] != y_pred[i]]
    mis = [{"id": rows[i]["id"], "text": text_of(rows[i]), "true": y_true[i], "pred": y_pred[i], "conf": round(confs[i], 4),
            "difficulty": rows[i].get("difficulty"), "case_type": rows[i].get("case_type"), "split": rows[i].get("split")}
           for i in range(len(rows)) if y_true[i] != y_pred[i]]
    res = {
        "n": len(rows),
        "accuracy": round(accuracy_score(y_true, y_pred), 4),
        "macro_f1": round(f1_score(y_true, y_pred, labels=LABELS, average="macro"), 4),
        "lowconf_lt_0.5_rate": round(lowconf, 4),
        "mean_conf": round(float(np.mean(confs)), 4),
        "mean_conf_wrong": round(float(np.mean(wrong_confs)), 4) if wrong_confs else None,
        "per_class": per_class,
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=LABELS).tolist(),
        "misclassified": mis,
    }
    # Subgroups with n >= 5 only (avoid tiny-sample noise)
    groups = {}
    slices = {
        "difficulty_hard": [i for i, r in enumerate(rows) if r.get("difficulty") == "hard"],
        "difficulty_not_hard": [i for i, r in enumerate(rows) if r.get("difficulty") != "hard"],
        "case_type_hard": [i for i, r in enumerate(rows) if r.get("case_type") == "hard"],
        "paraphrase_or_colloquial": [i for i, r in enumerate(rows) if r.get("split") in ("paraphrase", "colloquial")],
        "compositional_implicit_multiturn": [i for i, r in enumerate(rows) if r.get("split") in ("compositional", "implicit_entity", "multi_turn")],
        "typo_or_boundary": [i for i, r in enumerate(rows) if r.get("split") in ("typo_or_spacing", "boundary")],
    }
    for gname, idxs in slices.items():
        if len(idxs) >= 5:
            sub_y = [y_true[i] for i in idxs]
            sub_p = [y_pred[i] for i in idxs]
            groups[gname] = {"n": len(idxs), "accuracy": round(sum(a == b for a, b in zip(sub_y, sub_p)) / len(idxs), 4),
                             "lowconf_lt_0.5_rate": round(sum(confs[i] < 0.5 for i in idxs) / len(idxs), 4)}
    res["subgroups_n_ge_5"] = groups
    return res


models = {
    "tfidf_lr": lambda texts: tfidf_proba_batch(texts),
    "macbert_old": lambda texts: mb_proba_batch(old_mb, texts),
    "macbert_new": lambda texts: mb_proba_batch(new_mb, texts),
}

datasets = {
    "v7_test_48": test_rows,
    "common_unseen_clean_29": common_rows,
    "v7_val_40_ref_only": val_rows,
}

report = {
    "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    "label_order": LABELS,
    "macbert_max_length": MAX_LEN,
    "tfidf_lr": {
        "train_n": len(train_rows),
        "params": "TfidfVectorizer(analyzer='char_wb', ngram_range=(1,3), min_df=1) + LogisticRegression(max_iter=2000, class_weight='balanced', C=5.0)",
        "fit_time_ms": round(fit_ms, 1),
        "vocab_size": vocab_size,
        "pickled_model_size_mb": model_disk_mb,
        "top_positive_features": top_features,
    },
    "overlap_note": {
        "v7_test_48_rows_overlap_old_trainval": overlap_v7test_with_v3tv,
        "common_29_overlap_old_or_v7_trainval": 0,
    },
    "four_class_eval": {},
    "ood_forced_classification_eval_no_acc": {},
    "latency_and_size": {},
}

for dname, rows in datasets.items():
    texts = [text_of(r) for r in rows]
    report["four_class_eval"][dname] = {}
    for mname, fn in models.items():
        proba_list = fn(texts)
        report["four_class_eval"][dname][mname] = metrics_from_proba(rows, proba_list)

# Self-verify MacBERT reproduction against previous fair compare
repro_ok = {}
prev_sets = fair_prev["sets"]
repro_ok["v7_48_new_matches_prev"] = abs(report["four_class_eval"]["v7_test_48"]["macbert_new"]["accuracy"] - prev_sets["v7_test_full48 (22条在旧train/val)"]["new"]["acc"]) < 1e-6
repro_ok["v7_48_old_matches_prev"] = abs(report["four_class_eval"]["v7_test_48"]["macbert_old"]["accuracy"] - prev_sets["v7_test_full48 (22条在旧train/val)"]["old"]["acc"]) < 1e-6
repro_ok["common29_new_matches_prev"] = abs(report["four_class_eval"]["common_unseen_clean_29"]["macbert_new"]["accuracy"] - prev_sets["common_unseen_clean"]["new"]["acc"]) < 1e-6
repro_ok["common29_old_matches_prev"] = abs(report["four_class_eval"]["common_unseen_clean_29"]["macbert_old"]["accuracy"] - prev_sets["common_unseen_clean"]["old"]["acc"]) < 1e-6
report["reproduction_self_check"] = repro_ok
print("Reproduction self-check vs previous fair compare:", repro_ok, flush=True)

# OOD 31: forced prediction distribution & OOD separability (no 4-class accuracy)
ood_texts = [text_of(r) for r in ood_rows]
in_rows = common_rows  # clean in-domain 29 reference
in_texts = [text_of(r) for r in in_rows]
for mname, fn in models.items():
    ood_proba = fn(ood_texts)
    in_proba = fn(in_texts)
    ood_maxp = [max(p.values()) for p in ood_proba]
    in_maxp = [max(p.values()) for p in in_proba]
    y_score = in_maxp + ood_maxp
    y_true_bin = [1] * len(in_maxp) + [0] * len(ood_maxp)
    auc = round(float(roc_auc_score(y_true_bin, y_score)), 4)
    pred_dist = dict(Counter(max(p, key=p.get) for p in ood_proba))
    thresholds = {}
    for th in (0.5, 0.3, 0.2):
        ood_block = sum(c < th for c in ood_maxp) / len(ood_maxp)
        in_false_block = sum(c < th for c in in_maxp) / len(in_maxp)
        thresholds[f"lt_{th}"] = {"ood_block_rate": round(ood_block, 4), "in_domain_false_block_rate": round(in_false_block, 4)}
    report["ood_forced_classification_eval_no_acc"][mname] = {
        "n_ood": len(ood_rows),
        "forced_pred_class_distribution": pred_dist,
        "mean_max_conf": round(float(np.mean(ood_maxp)), 4),
        "median_max_conf": round(float(np.median(ood_maxp)), 4),
        "max_prob_roc_auc_for_ood_vs_clean29": auc,
        "threshold_tradeoffs": thresholds,
    }

# MacBERT checkpoint dir size
def dir_size_mb(p: Path) -> float:
    return round(sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / (1024 * 1024), 2)

# Latency benchmarks (batch=1 single request)
lat_texts = [text_of(r) for r in test_rows]
# TF-IDF CPU
for t in lat_texts[:10]:
    pipe.predict([t])
t_lat = []
for i in range(300):
    t = lat_texts[i % len(lat_texts)]
    a = time.perf_counter()
    pipe.predict_proba([t])
    t_lat.append((time.perf_counter() - a) * 1000)

# MacBERT GPU (auto -> cuda on system python) per model + CPU single-model
def bench_mb(mb: MacBertIntentClassifier, n=80):
    for t in lat_texts[:6]:
        mb.predict(t)
    dev = str(mb._device)
    ts = []
    for i in range(n):
        t = lat_texts[i % len(lat_texts)]
        a = time.perf_counter()
        mb.predict(t)
        if "cuda" in dev:
            torch.cuda.synchronize()
        ts.append((time.perf_counter() - a) * 1000)
    return {"device": dev, "p50_ms": round(float(np.median(ts)), 3), "p95_ms": round(float(np.percentile(ts, 95)), 3), "mean_ms": round(float(np.mean(ts)), 3)}

new_gpu = bench_mb(new_mb)
old_gpu = bench_mb(old_mb)
new_cpu_clf = MacBertIntentClassifier(CS / "eval/reports/intent_macbert_clean_v7_checkpoint", device="cpu", max_length=MAX_LEN)
new_cpu = bench_mb(new_cpu_clf)

report["latency_and_size"] = {
    "tfidf_lr_cpu_ms": {"p50_ms": round(float(np.median(t_lat)), 4), "p95_ms": round(float(np.percentile(t_lat, 95)), 4), "mean_ms": round(float(np.mean(t_lat)), 4), "model_pickle_mb": model_disk_mb, "vocab_size": vocab_size},
    "macbert_new_gpu_ms": {**new_gpu, "checkpoint_dir_mb": dir_size_mb(CS / "eval/reports/intent_macbert_clean_v7_checkpoint")},
    "macbert_old_gpu_ms": old_gpu,
    "macbert_new_cpu_ms": new_cpu,
}

out_path = CS / "eval/reports/tfidf_lr_vs_macbert_20261226.json"
out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

# Print concise human-readable summary
print("\n================ SUMMARY ================")
for dname in ("v7_test_48", "common_unseen_clean_29", "v7_val_40_ref_only"):
    print(f"\n### {dname} (n={report['four_class_eval'][dname]['tfidf_lr']['n']}) ###")
    for mname in models:
        m = report["four_class_eval"][dname][mname]
        print(f"  {mname:12s}: acc={m['accuracy']} macroF1={m['macro_f1']} lowconf(<0.5)={m['lowconf_lt_0.5_rate']} perF1={ {k: v['f1'] for k, v in m['per_class'].items()} }")
        if dname != "v7_val_40_ref_only":
            print("     subgroups:", m["subgroups_n_ge_5"])
            print("     confusion(LABELS order):", m["confusion_matrix"])

print("\n### OOD 31 (no acc; forced 4-class) ###")
for mname in models:
    print(" ", mname, json.dumps(report["ood_forced_classification_eval_no_acc"][mname], ensure_ascii=False))

print("\n### Latency & Size ###")
print(json.dumps(report["latency_and_size"], ensure_ascii=False, indent=2))
print("\nTop TF-IDF positive features:")
print(json.dumps(top_features, ensure_ascii=False))
print("SAVED ->", out_path)
