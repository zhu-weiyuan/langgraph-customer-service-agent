# -*- coding: utf-8 -*-
"""纯 Python Okapi BM25 索引（供 pgvector 混合检索的关键词分支使用）。

设计目标：
- 不依赖 PostgreSQL BM25 扩展，pgvector 镜像只需原有 vector 扩展即可工作；
- 语料规模为客服知识库的 child chunks（当前约数百到数千条），内存索引足够；
- 打分公式为标准 Okapi BM25，IDF 使用非负形式，避免高频词产生负分；
- 调用方负责分词并传入 token 列表，本模块只做统计与打分，便于单测。
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Dict, List, Sequence, Tuple


class BM25Index:
    """基于预分词文档的 BM25 索引。

    Args:
        documents: [(payload, tokens), ...]。payload 会原样随命中结果返回；
            tokens 是该文档的词列表（可包含重复词以体现字段权重）。
        k1: 词频饱和参数，常用 1.2–2.0，默认 1.5。
        b: 文档长度归一化参数，0 表示不归一化，1 表示完全归一化，默认 0.75。
    """

    def __init__(
        self,
        documents: Sequence[Tuple[Any, Sequence[str]]],
        *,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self.k1 = max(0.0, float(k1))
        self.b = min(1.0, max(0.0, float(b)))
        self._payloads: List[Any] = []
        self._term_freqs: List[Counter] = []
        self._doc_lengths: List[int] = []
        df: Counter = Counter()

        for payload, tokens in documents:
            clean_tokens = [str(t) for t in tokens if str(t)]
            tf = Counter(clean_tokens)
            self._payloads.append(payload)
            self._term_freqs.append(tf)
            self._doc_lengths.append(len(clean_tokens))
            df.update(tf.keys())

        self._doc_count = len(self._payloads)
        total_length = sum(self._doc_lengths)
        self._avg_doc_length = (total_length / self._doc_count) if self._doc_count else 0.0
        self._idf: Dict[str, float] = {}
        for term, term_df in df.items():
            # BM25 的非负 IDF 变体：log(1 + (N - df + .5) / (df + .5))
            self._idf[term] = math.log(
                1.0 + (self._doc_count - term_df + 0.5) / (term_df + 0.5)
            )

    @property
    def doc_count(self) -> int:
        return self._doc_count

    def search(
        self,
        query_tokens: Sequence[str],
        *,
        top_k: int = 50,
        min_score: float = 0.0,
    ) -> List[Tuple[float, Any]]:
        """返回 [(score, payload), ...]，按 BM25 分数降序。"""
        if self._doc_count == 0 or top_k <= 0:
            return []
        # 去重但保留顺序；未在语料出现的词直接跳过
        query_terms = []
        seen = set()
        for token in query_tokens:
            term = str(token)
            if term and term not in seen and term in self._idf:
                seen.add(term)
                query_terms.append(term)
        if not query_terms:
            return []

        avgdl = self._avg_doc_length or 1.0
        k1 = self.k1
        b = self.b
        scored: List[Tuple[float, int]] = []
        for idx, tf in enumerate(self._term_freqs):
            score = 0.0
            doc_len = self._doc_lengths[idx]
            norm = k1 * (1.0 - b + b * doc_len / avgdl)
            for term in query_terms:
                freq = tf.get(term, 0)
                if not freq:
                    continue
                numerator = freq * (k1 + 1.0)
                denominator = freq + norm
                if denominator > 0:
                    score += self._idf[term] * (numerator / denominator)
            if score > 0.0 and score >= min_score:
                scored.append((score, idx))

        # 分数降序；同分时按语料顺序稳定排序
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            (float(score), self._payloads[idx])
            for score, idx in scored[: max(0, int(top_k))]
        ]


__all__ = ["BM25Index"]