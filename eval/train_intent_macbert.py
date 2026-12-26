"""Leakage-free intent-classification experiment on golden_set_generalization_v3.

- Builds explicit train/val/test files (stratified by intent and covering
  normal/abnormal/hard/edge/adversarial case types in every split).
- Trains TF-IDF + LogisticRegression on train only.
- Fine-tunes hfl/chinese-macbert-base on train only; selects epoch on val;
  evaluates test once with the selected checkpoint.
- Benchmarks single-request inference latency on the same machine.

Run from the project root:
    C:\\Users\\Administrator\\AppData\\Local\\Programs\\Python\\Python311\\python.exe eval\\train_intent_macbert.py
"""
from __future__ import annotations

import argparse
import json
import random
import time
from collections import Counter
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
)
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.utils import compute_class_weight
from torch.utils.data import DataLoader, TensorDataset
from transformers import (
    AutoModelForSequenceClassification,
    AutoTokenizer,
    get_linear_schedule_with_warmup,
)

LABELS = ["consult", "chat", "complaint", "ending"]
LABEL2ID = {label: i for i, label in enumerate(LABELS)}
CASE_TYPES = ["normal", "abnormal", "hard", "edge", "adversarial"]


def set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def label_of(row: dict) -> str:
    return row.get("expected_intent") or row.get("intent")


def case_type_of(row: dict) -> str:
    """Mutually-exclusive mapping from the dataset's own split/difficulty metadata.

    Priority matters: safety/off-domain examples are counted as adversarial
    even if their wording also looks like a paraphrase or typo case.
    """
    if row.get("split") == "ood_rejection" or row.get("should_refuse") or row.get("category") == "域外拒答":
        return "adversarial"
    if row.get("split") == "boundary":
        return "edge"
    if row.get("split") == "typo_or_spacing":
        return "abnormal"
    if row.get("difficulty") == "hard" or row.get("split") in ("compositional", "implicit_entity", "multi_turn"):
        return "hard"
    return "normal"


def load_rows(data_path: Path):
    rows = []
    for line in data_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        text = (row.get("question") or row.get("query") or "").strip()
        label = label_of(row)
        if text and label in LABEL2ID:
            row["_text"] = text
            row["_label"] = label
            row["_case_type"] = case_type_of(row)
            rows.append(row)
    return rows


def split_quality(rows, train_idx, val_idx, test_idx):
    min_bucket = 999
    min_label = 999
    for idx in (train_idx, val_idx, test_idx):
        b = Counter(rows[i]["_case_type"] for i in idx)
        l = Counter(rows[i]["_label"] for i in idx)
        min_bucket = min(min_bucket, min(b.get(ct, 0) for ct in CASE_TYPES))
        min_label = min(min_label, min(l.get(lb, 0) for lb in LABELS))
    return min_bucket, min_label


def make_explicit_splits(rows, seed: int):
    """Search a seed that gives every split all labels and all five case types."""
    indices = np.arange(len(rows))
    labels = [r["_label"] for r in rows]
    best = None
    best_seed = None
    for candidate_seed in range(seed, seed + 5000):
        tr_va, te = train_test_split(
            indices,
            test_size=0.15,
            random_state=candidate_seed,
            stratify=labels,
        )
        remaining_labels = [labels[i] for i in tr_va]
        tr, va = train_test_split(
            tr_va,
            test_size=0.17647058823529413,  # 15% of total / (70% + 15%)
            random_state=candidate_seed + 10007,
            stratify=remaining_labels,
        )
        quality = split_quality(rows, tr, va, te)
        if best is None or quality > best:
            best = quality
            best_seed = candidate_seed
        # Prefer >=2 examples of every case type in each split, and >=2 of each intent.
        if quality[0] >= 2 and quality[1] >= 2:
            best = quality
            best_seed = candidate_seed
            break
    tr_va, te = train_test_split(
        indices, test_size=0.15, random_state=best_seed, stratify=labels
    )
    tr, va = train_test_split(
        tr_va,
        test_size=0.17647058823529413,
        random_state=best_seed + 10007,
        stratify=[labels[i] for i in tr_va],
    )
    print(f"[split] selected seed={best_seed}, quality(min_bucket,min_label)={best}", flush=True)
    return (
        sorted(int(i) for i in tr),
        sorted(int(i) for i in va),
        sorted(int(i) for i in te),
        best_seed,
    )


def metrics_dict(y_true, y_pred, texts=None, case_types=None):
    report = classification_report(
        y_true,
        y_pred,
        labels=LABELS,
        target_names=LABELS,
        digits=4,
        zero_division=0,
        output_dict=True,
    )
    result = {
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 4),
        "macro_f1": round(float(f1_score(y_true, y_pred, labels=LABELS, average="macro")), 4),
        "weighted_f1": round(float(f1_score(y_true, y_pred, labels=LABELS, average="weighted")), 4),
        "classification_report": report,
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=LABELS).tolist(),
    }
    if texts is not None:
        result["misclassified"] = [
            {"text": texts[i], "true": y_true[i], "pred": y_pred[i]}
            for i in range(len(y_true))
            if y_true[i] != y_pred[i]
        ]
    if case_types is not None:
        by_case = {}
        for ct in CASE_TYPES:
            idxs = [i for i, x in enumerate(case_types) if x == ct]
            if not idxs:
                continue
            ct_true = [y_true[i] for i in idxs]
            ct_pred = [y_pred[i] for i in idxs]
            by_case[ct] = {
                "n": len(idxs),
                "accuracy": round(float(accuracy_score(ct_true, ct_pred)), 4),
            }
        result["by_case_type"] = by_case
    return result


def save_splits(rows, train_idx, val_idx, test_idx, split_dir: Path):
    split_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"sizes": {}, "labels": {}, "case_types": {}}
    for name, idx in (("train", train_idx), ("val", val_idx), ("test", test_idx)):
        out = []
        for i in idx:
            row = {k: v for k, v in rows[i].items() if not k.startswith("_")}
            row["case_type"] = rows[i]["_case_type"]
            out.append(row)
        path = split_dir / f"{name}.jsonl"
        path.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in out) + "\n",
            encoding="utf-8",
        )
        manifest["sizes"][name] = len(idx)
        manifest["labels"][name] = dict(Counter(rows[i]["_label"] for i in idx))
        manifest["case_types"][name] = dict(Counter(rows[i]["_case_type"] for i in idx))
    return manifest


def run_tfidf(train_rows, val_rows, test_rows):
    train_texts = [r["_text"] for r in train_rows]
    train_y = [r["_label"] for r in train_rows]
    pipe = Pipeline([
        ("tfidf", TfidfVectorizer(analyzer="char_wb", ngram_range=(1, 3), min_df=1)),
        ("clf", LogisticRegression(max_iter=2000, class_weight="balanced", C=5.0)),
    ])
    pipe.fit(train_texts, train_y)

    results = {}
    for name, rows in (("val", val_rows), ("test", test_rows)):
        texts = [r["_text"] for r in rows]
        y_true = [r["_label"] for r in rows]
        y_pred = list(pipe.predict(texts))
        results[name] = metrics_dict(y_true, y_pred, texts, [r["_case_type"] for r in rows])
        print(
            f"[tfidf] {name}: accuracy={results[name]['accuracy']:.4f} "
            f"macro_f1={results[name]['macro_f1']:.4f}",
            flush=True,
        )

    vec = pipe.named_steps["tfidf"]
    clf = pipe.named_steps["clf"]
    feature_names = vec.get_feature_names_out()
    top_features = {}
    for class_idx, label in enumerate(clf.classes_):
        coefs = clf.coef_[class_idx]
        order = np.argsort(coefs)[::-1][:12]
        top_features[str(label)] = [
            {"ngram": str(feature_names[j]), "weight": round(float(coefs[j]), 4)}
            for j in order
        ]
    results["top_positive_features"] = top_features
    results["vectorizer_feature_count"] = int(len(feature_names))
    return results, pipe


def evaluate_loader(model, loader, device):
    model.eval()
    preds = []
    with torch.no_grad():
        for input_ids, attention_mask, _ in loader:
            input_ids = input_ids.to(device)
            attention_mask = attention_mask.to(device)
            logits = model(input_ids=input_ids, attention_mask=attention_mask).logits
            preds.extend(logits.argmax(dim=-1).cpu().tolist())
    return preds


def run_macbert(train_rows, val_rows, test_rows, args, checkpoint_dir: Path):
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"[macbert] device={device} model={args.model}", flush=True)

    load_start = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        args.model,
        num_labels=len(LABELS),
        local_files_only=True,
    ).to(device)
    load_seconds = round(time.perf_counter() - load_start, 2)

    def make_dataset(rows):
        enc = tokenizer(
            [r["_text"] for r in rows],
            padding="max_length",
            truncation=True,
            max_length=args.max_length,
            return_tensors="pt",
        )
        labels_t = torch.tensor([LABEL2ID[r["_label"]] for r in rows], dtype=torch.long)
        return TensorDataset(enc["input_ids"], enc["attention_mask"], labels_t)

    train_ds = make_dataset(train_rows)
    val_ds = make_dataset(val_rows)
    test_ds = make_dataset(test_rows)
    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True)
    val_loader = DataLoader(val_ds, batch_size=args.batch_size * 2, shuffle=False)
    test_loader = DataLoader(test_ds, batch_size=args.batch_size * 2, shuffle=False)

    class_weights = compute_class_weight(
        class_weight="balanced",
        classes=np.arange(len(LABELS)),
        y=np.array([LABEL2ID[r["_label"]] for r in train_rows]),
    )
    criterion = nn.CrossEntropyLoss(weight=torch.tensor(class_weights, dtype=torch.float, device=device))
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=0.01)
    total_steps = len(train_loader) * args.epochs
    scheduler = get_linear_schedule_with_warmup(
        optimizer,
        num_warmup_steps=max(1, int(total_steps * 0.1)),
        num_training_steps=total_steps,
    )

    history = []
    best_val_f1 = -1.0
    best_epoch = 0
    best_val_preds = None
    set_seed(args.seed)

    for epoch in range(1, args.epochs + 1):
        model.train()
        total_loss = 0.0
        for input_ids, attention_mask, labels_t in train_loader:
            input_ids = input_ids.to(device)
            attention_mask = attention_mask.to(device)
            labels_t = labels_t.to(device)
            optimizer.zero_grad(set_to_none=True)
            logits = model(input_ids=input_ids, attention_mask=attention_mask).logits
            loss = criterion(logits, labels_t)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            scheduler.step()
            total_loss += float(loss.item())

        val_pred_ids = evaluate_loader(model, val_loader, device)
        val_preds = [LABELS[i] for i in val_pred_ids]
        val_true = [r["_label"] for r in val_rows]
        val_acc = accuracy_score(val_true, val_preds)
        val_f1 = f1_score(val_true, val_preds, labels=LABELS, average="macro")
        history.append({
            "epoch": epoch,
            "train_loss": round(total_loss / max(1, len(train_loader)), 4),
            "val_accuracy": round(float(val_acc), 4),
            "val_macro_f1": round(float(val_f1), 4),
        })
        print(
            f"[macbert] epoch {epoch}/{args.epochs} loss={history[-1]['train_loss']:.4f} "
            f"val_acc={val_acc:.4f} val_macro_f1={val_f1:.4f}",
            flush=True,
        )
        if val_f1 > best_val_f1:
            best_val_f1 = val_f1
            best_epoch = epoch
            best_val_preds = val_preds
            checkpoint_dir.mkdir(parents=True, exist_ok=True)
            model.save_pretrained(checkpoint_dir)
            tokenizer.save_pretrained(checkpoint_dir)

    # Reload the checkpoint selected by validation and evaluate test exactly once.
    model = AutoModelForSequenceClassification.from_pretrained(
        checkpoint_dir,
        num_labels=len(LABELS),
        local_files_only=True,
    ).to(device)
    test_pred_ids = evaluate_loader(model, test_loader, device)
    test_preds = [LABELS[i] for i in test_pred_ids]

    val_result = metrics_dict(
        [r["_label"] for r in val_rows],
        best_val_preds,
        [r["_text"] for r in val_rows],
        [r["_case_type"] for r in val_rows],
    )
    test_result = metrics_dict(
        [r["_label"] for r in test_rows],
        test_preds,
        [r["_text"] for r in test_rows],
        [r["_case_type"] for r in test_rows],
    )
    print(
        f"[macbert] selected epoch={best_epoch} "
        f"test_acc={test_result['accuracy']:.4f} test_macro_f1={test_result['macro_f1']:.4f}",
        flush=True,
    )
    return {
        "model": args.model,
        "device": str(device),
        "best_epoch": best_epoch,
        "history": history,
        "load_seconds": load_seconds,
        "val": val_result,
        "test": test_result,
    }, model, tokenizer, device


def benchmark_tfidf(pipe, test_texts, warmup=30, iterations=300):
    for i in range(warmup):
        pipe.predict([test_texts[i % len(test_texts)]])
    timings = []
    for i in range(iterations):
        text = test_texts[i % len(test_texts)]
        t0 = time.perf_counter_ns()
        pipe.predict([text])
        timings.append((time.perf_counter_ns() - t0) / 1e6)
    arr = np.array(timings)
    return {
        "device": "cpu",
        "batch_size": 1,
        "iterations": iterations,
        "mean_ms": round(float(arr.mean()), 3),
        "p50_ms": round(float(np.percentile(arr, 50)), 3),
        "p95_ms": round(float(np.percentile(arr, 95)), 3),
    }


def benchmark_macbert(model, tokenizer, device, test_texts, warmup=20, iterations=150):
    def predict_one(text):
        inputs = tokenizer(
            text,
            return_tensors="pt",
            truncation=True,
            max_length=64,
            padding="max_length",
        )
        inputs = {k: v.to(device) for k, v in inputs.items()}
        logits = model(**inputs).logits
        return int(logits.argmax(dim=-1).item())

    model.to(device)
    model.eval()
    with torch.inference_mode():
        for i in range(warmup):
            predict_one(test_texts[i % len(test_texts)])
        if device.type == "cuda":
            torch.cuda.synchronize()
        timings = []
        for i in range(iterations):
            text = test_texts[i % len(test_texts)]
            t0 = time.perf_counter_ns()
            predict_one(text)
            if device.type == "cuda":
                torch.cuda.synchronize()
            timings.append((time.perf_counter_ns() - t0) / 1e6)
    arr = np.array(timings)
    return {
        "device": str(device),
        "batch_size": 1,
        "iterations": iterations,
        "mean_ms": round(float(arr.mean()), 3),
        "p50_ms": round(float(np.percentile(arr, 50)), 3),
        "p95_ms": round(float(np.percentile(arr, 95)), 3),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--data",
        default=str(Path(__file__).resolve().parent / "golden_set_generalization_v3.jsonl"),
    )
    parser.add_argument("--model", default="hfl/chinese-macbert-base")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--epochs", type=int, default=6)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--max-length", type=int, default=64)
    parser.add_argument("--lr", type=float, default=3e-5)
    parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parent / "reports" / "intent_macbert_finetune_report.json"),
    )
    parser.add_argument(
        "--split-dir",
        default=str(Path(__file__).resolve().parent / "splits" / "intent_macbert_v3"),
    )
    parser.add_argument(
        "--checkpoint-dir",
        default=str(Path(__file__).resolve().parent / "reports" / "intent_macbert_checkpoint"),
    )
    args = parser.parse_args()

    data_path = Path(args.data)
    rows = load_rows(data_path)
    print(
        f"[data] {data_path.name}: {len(rows)} examples, "
        f"labels={ {l: Counter(r['_label'] for r in rows)[l] for l in LABELS} }, "
        f"cases={dict(Counter(r['_case_type'] for r in rows))}",
        flush=True,
    )

    train_idx, val_idx, test_idx, split_seed = make_explicit_splits(rows, args.seed)
    train_rows = [rows[i] for i in train_idx]
    val_rows = [rows[i] for i in val_idx]
    test_rows = [rows[i] for i in test_idx]
    manifest = save_splits(rows, train_idx, val_idx, test_idx, Path(args.split_dir))
    print("[split] manifest=" + json.dumps(manifest, ensure_ascii=False), flush=True)

    tfidf_result, pipe = run_tfidf(train_rows, val_rows, test_rows)
    macbert_result, model, tokenizer, device = run_macbert(
        train_rows, val_rows, test_rows, args, Path(args.checkpoint_dir)
    )

    test_texts = [r["_text"] for r in test_rows]
    latency = {
        "note": "单条请求端到端延迟（预处理/分词 + 前向 + 取 argmax），CUDA 每次计时前后同步；不含模型首次加载",
        "tfidf_logreg": benchmark_tfidf(pipe, test_texts),
        "macbert_cuda": benchmark_macbert(model, tokenizer, torch.device("cuda"), test_texts),
        "macbert_cpu": benchmark_macbert(model, tokenizer, torch.device("cpu"), test_texts, warmup=5, iterations=40),
    }
    print("[latency] " + json.dumps(latency, ensure_ascii=False), flush=True)

    report = {
        "dataset": str(data_path),
        "dataset_size": len(rows),
        "label_distribution": dict(Counter(r["_label"] for r in rows)),
        "case_type_distribution": dict(Counter(r["_case_type"] for r in rows)),
        "split_seed": split_seed,
        "split_manifest": manifest,
        "split_files": {
            "train": str(Path(args.split_dir) / "train.jsonl"),
            "val": str(Path(args.split_dir) / "val.jsonl"),
            "test": str(Path(args.split_dir) / "test.jsonl"),
        },
        "max_length": args.max_length,
        "epochs_max": args.epochs,
        "batch_size": args.batch_size,
        "learning_rate": args.lr,
        "tfidf": tfidf_result,
        "macbert": macbert_result,
        "latency": latency,
    }

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== TEST SUMMARY (untouched test split) ===", flush=True)
    for name, m in (("tfidf", tfidf_result["test"]), ("macbert", macbert_result["test"])):
        print(f"{name}: accuracy={m['accuracy']:.4f}, macro_f1={m['macro_f1']:.4f}", flush=True)
    print(f"report saved: {out}", flush=True)


if __name__ == "__main__":
    main()
