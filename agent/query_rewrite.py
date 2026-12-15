# -*- coding: utf-8 -*-
"""Rule-based multi-turn query rewriting for the Xiaomi/Redmi support corpus."""
from __future__ import annotations

import re
from typing import Any, Dict

_MODEL_RE = re.compile(
    "(?:\u5c0f\u7c73\\s*(?:1[345](?:\\s*(?:Pro|Ultra|T|S))?|MIX\\s*\\d+|Civi\\s*\\d+)|"
    "Redmi\\s*(?:K\\d+(?:\\s*(?:Pro|\u81f3\u5c0a\u7248|\u7535\u7ade\u7248))?|"
    "Note\\s*\\d+(?:\\s*(?:Pro|Turbo))?|Turbo\\s*\\d+(?:\\s*(?:Pro|\u81f3\u5c0a\u7248))?))",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(r"E\d{3}", re.IGNORECASE)
_TOPIC_WORDS = (
    "\u4fdd\u4fee", "\u53d1\u7968", "\u9000\u8d27", "\u9000\u6b3e", "\u4f18\u60e0", "\u4ee5\u65e7\u6362\u65b0", "\u6570\u636e\u8fc1\u79fb",
    "\u5145\u7535", "\u7535\u6c60", "\u6389\u7535", "\u8017\u7535", "\u5c4f\u5e55", "\u76f8\u673a", "\u62cd\u7167", "WiFi",
    "\u65e0\u7ebf\u7f51", "\u65e0\u7ebf\u7f51\u7edc", "\u84dd\u7259", "5G", "SIM", "\u6f2b\u6e38", "\u6d77\u5916", "\u56fd\u5916",
    "\u6f8e\u6e43OS", "HyperOS", "\u8d26\u53f7", "\u6ce8\u9500", "\u5e94\u7528\u95ea\u9000", "\u8f6f\u4ef6\u95ea\u9000",
    "\u5f00\u4e0d\u4e86\u673a", "\u65e0\u6cd5\u5f00\u673a", "\u9ed1\u5c4f", "\u6b7b\u673a", "\u9001\u4fee", "\u670d\u52a1\u4e2d\u5fc3",
)
_PRONOUN_RE = re.compile("(?:\u5b83|\u4ed6|\u5979|\u8fd9|\u90a3|\u5176|\u8fd9\u4e2a|\u90a3\u4e2a|\u521a\u624d|\u4e0a\u8ff0|\u8be5|\u6211\u8fd9|\u8fd9\u79cd|\u8fd9\u4e2a\u60c5\u51b5|\u8fd9\u4e2a\u95ee\u9898)")
# Elliptical follow-ups depend on prior turns even without an explicit pronoun.
_CONTEXT_DEPENDENT_RE = re.compile(
    "(?:\u8fd8\u662f\u4e0d\u884c|\u4ecd\u7136\u4e0d\u884c|\u4ecd\u4e0d\u884c|\u4f9d\u65e7\u4e0d\u884c|\u8fd8\u4e0d\u884c|\u8fd8\u662f\u8fde\u4e0d\u4e0a|\u53c8\u8fde\u4e0d\u4e0a|\u8fd8\u662f\u6ca1\u89e3\u51b3|\u4ecd\u6ca1\u89e3\u51b3|\u8981\u9001\u4fee|\u9700\u8981\u9001\u4fee|\u9700\u8981\u7ef4\u4fee|\u4fee\u4e0d\u597d)"
)


def _dedupe(values: list[str], limit: int = 6) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        value = re.sub(r"\s+", " ", str(value or "")).strip()
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            out.append(value)
        if len(out) >= limit:
            break
    return out


def rewrite_query_with_history(query: str, item: Dict[str, Any] | None) -> str:
    """Append recent support entities only for context-dependent questions."""
    raw_query = str(query or "").strip()
    conversation = item.get("conversation") if isinstance(item, dict) else None
    if not raw_query or not isinstance(conversation, list) or not conversation:
        return raw_query
    if not (_PRONOUN_RE.search(raw_query) or _CONTEXT_DEPENDENT_RE.search(raw_query)):
        return raw_query

    entities: list[str] = []
    for message in conversation[-4:]:
        if not isinstance(message, dict):
            continue
        text = str(message.get("content") or "")
        entities.extend(match.group(0) for match in _MODEL_RE.finditer(text))
        entities.extend(match.group(0).upper() for match in _ERROR_RE.finditer(text))
        for topic in _TOPIC_WORDS:
            if topic.casefold() in text.casefold():
                entities.append(topic)
    entities = _dedupe(entities)
    if not entities:
        return raw_query
    return f"{raw_query} （历史提及：{'、'.join(entities)}）"


__all__ = ["rewrite_query_with_history"]
