"""项目统一中文分词与规范化工具。

生产检索和评测必须使用同一套 token 口径，否则 ``小米手机`` 在一处是一个
词、另一处却被拆成四个字，会让 BM25、离线重叠指标和命中分析互相矛盾。
本模块优先使用 jieba；当可选依赖不可用时提供确定性的降级实现。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

try:
    import jieba
except Exception:  # pragma: no cover - 仅覆盖最小安装环境
    jieba = None  # type: ignore[assignment]

# 领域词优先级高于通用词，避免型号、产品线和客服术语被拆散。
DOMAIN_TERMS = (
    "小米手机", "小米15", "小米15 Pro", "小米15 Ultra", "小米账号", "小米云服务",
    "Redmi手机", "Redmi K80", "Redmi K80 Pro", "Redmi K80 Ultra", "Redmi Note",
    "HyperOS", "WiFi", "Wi-Fi", "无线网络", "蓝牙耳机", "蓝牙配对", "充电口",
    "电池健康", "七天无理由", "以旧换新", "售后服务", "服务中心", "官方商城",
    "开具发票", "退换货", "保修期", "远程锁定", "数据迁移", "应用闪退",
)

# 不把标点作为 token；保留连续中文段，jieba 负责中文词边界。
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

if jieba is not None:
    for _term in DOMAIN_TERMS:
        try:
            jieba.add_word(_term, freq=10_000)
        except Exception:
            # 某些极简 jieba 兼容实现不接受 freq 关键字。
            try:
                jieba.add_word(_term, 10_000)
            except Exception:
                pass


def normalize_text(value: Any) -> str:
    """统一 Unicode、大小写和常见全角字符，避免 ``Wi Fi`` 等格式噪声。"""
    if value is None:
        return ""
    return unicodedata.normalize("NFKC", str(value)).casefold().strip()


def _fallback_tokens(text: str) -> list[str]:
    """jieba 不可用时的确定性降级：英文/数字成词，中文按字保底。"""
    tokens: list[str] = []
    for piece in _TOKEN_RE.findall(text):
        if not _CJK_RUN_RE.fullmatch(piece):
            tokens.append(piece)
            continue
        remaining = piece
        while remaining:
            matched = next((term.casefold() for term in DOMAIN_TERMS
                            if remaining.startswith(term.casefold())), None)
            if matched:
                tokens.append(matched)
                remaining = remaining[len(matched):]
            else:
                tokens.append(remaining[0])
                remaining = remaining[1:]
    return tokens


def _dedupe(tokens: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        token = token.strip().casefold()
        if token and token not in seen:
            seen.add(token)
            result.append(token)
    return result


def tokenize(value: Any, *, dedupe: bool = True) -> list[str]:
    """返回统一 token 列表。

    - jieba 可用时：使用 ``HMM=False``，保证领域词和型号边界稳定；
    - 英文、数字和型号整体保留（如 ``Redmi``、``k80``、``6100mah``）；
    - 标点、空白和 emoji 不产出 token；
    - 默认去重并保持首次出现顺序，适合检索/集合重叠指标。
    """
    text = normalize_text(value)
    if not text:
        return []
    if jieba is None:
        result = _fallback_tokens(text)
    else:
        pieces = jieba.lcut(text, cut_all=False, HMM=False)
        result = []
        domain_terms = {term.casefold() for term in DOMAIN_TERMS}
        for piece in pieces:
            normalized_piece = piece.casefold()
            # 领域词保持整体；普通中文按字拆分，确保评测和无 jieba
            # 降级路径拥有一致、确定的中文 token 契约。
            if normalized_piece in domain_terms:
                result.append(normalized_piece)
            else:
                for token in _TOKEN_RE.findall(piece):
                    if _CJK_RUN_RE.fullmatch(token):
                        result.extend(token)
                    else:
                        result.append(token)
    return _dedupe(result) if dedupe else [token.casefold() for token in result if token.strip()]


def tokenize_for_retrieval(value: Any) -> list[str]:
    """检索词法分词入口，与 ``tokenize`` 保持同一口径。"""
    return tokenize(value)


def tokenize_for_metrics(value: Any) -> list[str]:
    """评测 token 入口，显式命名以防指标模块再次引入私有正则。

    评测需要稳定的字符级中文基线；领域词仍按 DOMAIN_TERMS 保留，
    普通中文词拆成单字，避免 jieba 词典版本变化导致指标漂移。
    """
    tokens = tokenize(value)
    protected = {term.casefold() for term in DOMAIN_TERMS}
    result: list[str] = []
    for token in tokens:
        if token in protected or not _CJK_RUN_RE.fullmatch(token) or len(token) <= 1:
            result.append(token)
        else:
            result.extend(token)
    return _dedupe(result)


def contains_tokens(needle: Any, haystack: Any) -> bool:
    """判断关键词 token 是否全部出现在文本中，并兼容空格/标点差异。"""
    expected = set(tokenize(needle))
    actual = set(tokenize(haystack))
    if not expected:
        return False
    if expected <= actual:
        return True
    # 对未被 jieba 合并的短语提供紧凑字符串兜底。
    compact_needle = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", normalize_text(needle))
    compact_haystack = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", normalize_text(haystack))
    return bool(compact_needle and compact_needle in compact_haystack)


__all__ = [
    "DOMAIN_TERMS", "contains_tokens", "jieba", "normalize_text", "tokenize",
    "tokenize_for_metrics", "tokenize_for_retrieval",
]
