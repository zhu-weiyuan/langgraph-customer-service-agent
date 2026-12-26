"""在线意图分类器：可选 MacBERT 微调模型，失败或低置信度回退 LLM。

模型来自 ``eval/train_intent_macbert.py`` 选出的验证集最优 checkpoint
（``eval/reports/intent_macbert_checkpoint``，标签顺序与训练脚本 LABELS 一致）。
为了不拖垮进程启动和离线单测：
- torch / transformers 只在首次真正预测时延迟导入；
- ``INTENT_CLASSIFIER_BACKEND`` 默认 ``llm``，显式设为 ``macbert`` 才启用；
- 模型目录缺失、依赖缺失、推理异常或最大 softmax 概率低于
  ``INTENT_MACBERT_MIN_CONFIDENCE`` 时返回 ``None``，由调用方走 LLM 兜底。
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("agent.intent_classifier")

# 必须与 eval/train_intent_macbert.py 的 LABELS 顺序保持一致
LABELS = ["consult", "chat", "complaint", "ending"]
DEFAULT_MIN_CONFIDENCE = 0.5

_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_MODEL_DIR = _ROOT / "eval" / "reports" / "intent_macbert_checkpoint"


@dataclass(frozen=True)
class IntentPrediction:
    intent: str
    confidence: float


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("invalid %s=%r, fallback to %s", name, raw, default)
        return default


def backend_name() -> str:
    return (os.getenv("INTENT_CLASSIFIER_BACKEND") or "llm").strip().lower()


def model_dir() -> Path:
    raw = os.getenv("INTENT_MACBERT_MODEL_DIR")
    if not raw:
        return _DEFAULT_MODEL_DIR
    path = Path(raw).expanduser()
    return path if path.is_absolute() else (_ROOT / path)


def min_confidence() -> float:
    return _env_float("INTENT_MACBERT_MIN_CONFIDENCE", DEFAULT_MIN_CONFIDENCE)


def _resolve_device(torch_mod, requested: str) -> str:
    req = (requested or "auto").strip().lower()
    if req in {"cpu", "cuda"}:
        return req
    return "cuda" if torch_mod.cuda.is_available() else "cpu"


class MacBertIntentClassifier:
    """线程安全的懒加载推理器；一次只加载一个 checkpoint。"""

    def __init__(self, model_path: Path, device: str = "auto", max_length: int = 64):
        self.model_path = Path(model_path)
        self.device_pref = device
        self.max_length = max_length
        self._lock = threading.Lock()
        self._ready = False
        self._tokenizer = None
        self._model = None
        self._torch = None

    def _load(self) -> None:
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            if not self.model_path.is_dir():
                raise FileNotFoundError(f"MacBERT checkpoint not found: {self.model_path}")
            import torch  # noqa: PLC0415 — 延迟导入，避免无依赖环境 import 失败
            from transformers import (  # noqa: PLC0415
                AutoModelForSequenceClassification,
                AutoTokenizer,
            )

            tokenizer = AutoTokenizer.from_pretrained(
                str(self.model_path), local_files_only=True
            )
            model = AutoModelForSequenceClassification.from_pretrained(
                str(self.model_path),
                num_labels=len(LABELS),
                local_files_only=True,
            )
            device = _resolve_device(torch, self.device_pref)
            model.to(device)
            model.eval()
            self._tokenizer = tokenizer
            self._model = model
            self._torch = torch
            self._device = device
            self._ready = True
            logger.info(
                "MacBERT intent classifier loaded: path=%s device=%s",
                self.model_path, device,
            )

    def predict(self, text: str) -> IntentPrediction:
        self._load()
        torch = self._torch
        tokenizer = self._tokenizer
        model = self._model
        enc = tokenizer(
            text,
            return_tensors="pt",
            truncation=True,
            max_length=self.max_length,
            padding=True,
        )
        enc = {k: v.to(self._device) for k, v in enc.items()}
        with torch.no_grad():
            logits = model(**enc).logits
            probs = torch.softmax(logits, dim=-1)[0]
            confidence, index = torch.max(probs, dim=-1)
        return IntentPrediction(
            intent=LABELS[int(index.item())],
            confidence=float(confidence.item()),
        )


_classifier_lock = threading.Lock()
_classifier: MacBertIntentClassifier | None = None
_unavailable_logged = False


def _get_classifier() -> MacBertIntentClassifier | None:
    global _classifier, _unavailable_logged
    if _classifier is not None and _classifier.model_path == model_dir():
        return _classifier
    with _classifier_lock:
        if _classifier is not None and _classifier.model_path == model_dir():
            return _classifier
        path = model_dir()
        if not path.is_dir():
            if not _unavailable_logged:
                logger.warning(
                    "INTENT_CLASSIFIER_BACKEND=macbert but checkpoint missing: %s; "
                    "falling back to LLM", path,
                )
                _unavailable_logged = True
            return None
        _classifier = MacBertIntentClassifier(
            model_path=path,
            device=os.getenv("INTENT_MACBERT_DEVICE", "auto"),
            max_length=int(os.getenv("INTENT_MACBERT_MAX_LENGTH", "64") or 64),
        )
        _unavailable_logged = False
        return _classifier


def reset_intent_classifier() -> None:
    """测试用：清空进程级缓存，便于切换 env 与 mock。"""
    global _classifier, _unavailable_logged
    with _classifier_lock:
        _classifier = None
        _unavailable_logged = False


def classify_intent_macbert(text: str) -> IntentPrediction | None:
    """返回高置信度 MacBERT 预测；不满足启用条件或低置信度时返回 None。"""
    if backend_name() != "macbert":
        return None
    text = (text or "").strip()
    if not text:
        return None
    classifier = _get_classifier()
    if classifier is None:
        return None
    try:
        prediction = classifier.predict(text)
    except Exception:
        logger.warning("MacBERT intent inference failed; falling back to LLM", exc_info=True)
        return None
    threshold = min_confidence()
    if prediction.confidence < threshold:
        logger.info(
            "MacBERT intent below confidence threshold: intent=%s conf=%.3f threshold=%.3f",
            prediction.intent, prediction.confidence, threshold,
        )
        return None
    return prediction
