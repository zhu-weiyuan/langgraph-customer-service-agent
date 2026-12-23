# -*- coding: utf-8 -*-
"""
pgvector 混合检索 — Postgres 侧实现（psycopg / pgvector / jieba 全守卫）

功能：
  * 建表 SQL：chunks 表含 parent_id / tenant_id / tags / created_at /
    index_version、vector 列、tsvector 生成列 + GIN 索引；
    zhparser 可用则用 zhparser 分词配置，否则 simple + 应用层预分词。
  * 单条 SQL 完成向量召回；关键词分支使用应用层 BM25（当前库没有 BM25 扩展），
    两路在 Python 中按加权 RRF 融合。
  * upsert 文档 API（配合 hybrid_rag.chunk_document 的 parent-child 分块）。
  * 迁移文件见 migrations/001_hybrid_rag.sql（与本模块 SQL 保持一致）。

依赖不可用时：模块可 import、可 py_compile；实例化 PgHybridStore 时才报错。
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import time
import logging
from typing import Any, Callable, Dict, List, Optional, Sequence

from .bm25 import BM25Index

# ── 三方守卫导入 ─────────────────────────────────────────────

try:
    import psycopg  # psycopg3
    _PSYCOPG_OK = True
except Exception:
    psycopg = None
    _PSYCOPG_OK = False

try:
    from pgvector.psycopg import register_vector
    _PGVECTOR_OK = True
except Exception:
    register_vector = None
    _PGVECTOR_OK = False

try:
    import jieba
    _JIEBA_OK = True
except Exception:
    jieba = None
    _JIEBA_OK = False


V2_EMBED_DIM = 1024
EMBED_DIM = int(os.environ.get("RAG_EMBED_DIM", str(V2_EMBED_DIM)))
logger = logging.getLogger(__name__)

# ── SQL 定义（与 migrations/001_hybrid_rag.sql 一致）─────────

SCHEMA_SQL_TEMPLATE = """
CREATE EXTENSION IF NOT EXISTS vector;

-- 文本检索配置：优先 zhparser，缺失时降级 simple（应用层预分词补偿）
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'zhparser') THEN
        IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'rag_zh') THEN
            CREATE TEXT SEARCH CONFIGURATION rag_zh (PARSER = zhparser);
            ALTER TEXT SEARCH CONFIGURATION rag_zh
                ADD MAPPING FOR n,v,a,i,e,l,j,x,q,t,m WITH simple;
        END IF;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS rag_documents (
    doc_id        TEXT PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    tenant_id     TEXT,
    tags          TEXT[] NOT NULL DEFAULT '{{}}',
    content       TEXT NOT NULL DEFAULT '',
    index_version INT  NOT NULL DEFAULT 1,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rag_chunks (
    chunk_id      TEXT PRIMARY KEY,
    doc_id        TEXT NOT NULL REFERENCES rag_documents(doc_id) ON DELETE CASCADE,
    parent_id     TEXT,                       -- parent-child：child 行指向 parent chunk_id
    is_parent     BOOLEAN NOT NULL DEFAULT FALSE,
    title         TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    section       TEXT NOT NULL DEFAULT '',   -- 小节标题（markdown heading），section 级命中评测用
    tenant_id     TEXT,
    tags          TEXT[] NOT NULL DEFAULT '{{}}',
    content       TEXT NOT NULL,
    content_tokens TEXT NOT NULL DEFAULT '',  -- 应用层预分词（simple 配置降级用）
    embedding     vector({dim}),
    index_version INT  NOT NULL DEFAULT 1,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- tsvector 生成列：zhparser 存在时建议改用 rag_zh 配置重建；simple 用预分词列
    tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('simple', coalesce(content_tokens, '')), 'B')
    ) STORED
);

CREATE INDEX IF NOT EXISTS idx_rag_chunks_tsv    ON rag_chunks USING GIN (tsv);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_tenant ON rag_chunks (tenant_id);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_parent ON rag_chunks (parent_id);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_tags   ON rag_chunks USING GIN (tags);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_vec    ON rag_chunks
    USING hnsw (embedding vector_cosine_ops);
"""

# 以下 SQL 为旧版 ts_rank 双路 CTE 实现，保留用于迁移对照与历史测试；
# 运行时 hybrid_search / versioned_hybrid_search 已改为「向量 SQL + Python BM25 + 加权 RRF」。
# 单条 SQL：向量路 + 全文路 双 CTE + 加权 RRF 融合（k 可传参）
# 关键词分支加最低分阈值 (kw_min_score)，避免低质量关键词结果稀释向量结果
# 向量分支用更小的 k_vec 给予更高权重，关键词分支用较大的 k_kw 降低权重
HYBRID_SEARCH_SQL = """
WITH vec AS (
    SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
           ROW_NUMBER() OVER (ORDER BY embedding <=> %(qvec)s::vector) AS rnk
    FROM rag_chunks
    WHERE embedding IS NOT NULL
      AND is_parent = FALSE
      AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
      AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
    ORDER BY embedding <=> %(qvec)s::vector
    LIMIT %(limit_each)s
),
kw AS (
    SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
           ROW_NUMBER() OVER (
               ORDER BY ts_rank(tsv, to_tsquery('simple', %(tsquery)s)) DESC
           ) AS rnk
    FROM rag_chunks
    WHERE tsv @@ to_tsquery('simple', %(tsquery)s)
      AND ts_rank(tsv, to_tsquery('simple', %(tsquery)s)) >= %(kw_min_score)s
      AND is_parent = FALSE
      AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
      AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
    LIMIT %(limit_each)s
),
fused AS (
    SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
           SUM(score) AS rrf_score
    FROM (
        -- 向量分支：k_vec=20 给予更高权重
        SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
               1.0 / (20 + rnk) AS score
        FROM vec
        UNION ALL
        -- 关键词分支：k_kw=60 给予较低权重
        SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
               1.0 / (60 + rnk) AS score
        FROM kw
    ) u
    GROUP BY chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at
)
SELECT chunk_id, parent_id, title, source, section, content, rrf_score, created_at
FROM fused
ORDER BY rrf_score DESC
LIMIT %(top_k)s;
"""

VECTOR_ONLY_SQL = """
SELECT chunk_id, parent_id, title, source, section, content, created_at,
       1 - (embedding <=> %(qvec)s::vector) AS score
FROM rag_chunks
WHERE embedding IS NOT NULL AND is_parent = FALSE
  AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
  AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
ORDER BY embedding <=> %(qvec)s::vector
LIMIT %(top_k)s;
"""

VERSIONED_VECTOR_ONLY_SQL = """
SELECT chunk_id, parent_id, title, source, section, content, created_at,
       1 - (embedding <=> %(qvec)s::vector) AS score
FROM rag_chunks_v2
WHERE index_version = %(index_version)s
  AND embedding IS NOT NULL AND is_parent = FALSE
  AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
  AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
ORDER BY embedding <=> %(qvec)s::vector
LIMIT %(top_k)s;
"""

KEYWORD_ONLY_SQL = """
SELECT chunk_id, parent_id, title, source, section, content, created_at,
       ts_rank(tsv, to_tsquery('simple', %(tsquery)s)) AS score
FROM rag_chunks
WHERE tsv @@ to_tsquery('simple', %(tsquery)s)
  AND ts_rank(tsv, to_tsquery('simple', %(tsquery)s)) >= %(kw_min_score)s
  AND is_parent = FALSE
  AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
  AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
ORDER BY score DESC
LIMIT %(top_k)s;
"""


# 版本化索引检索：只读指定版本，避免 shadow/active 之间串库。
VERSIONED_HYBRID_SEARCH_SQL = """
WITH vec AS (
    SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
           ROW_NUMBER() OVER (ORDER BY embedding <=> %(qvec)s::vector) AS rnk
    FROM rag_chunks_v2
    WHERE index_version = %(index_version)s AND embedding IS NOT NULL AND is_parent = FALSE
      AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
      AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
    ORDER BY embedding <=> %(qvec)s::vector LIMIT %(limit_each)s
), kw AS (
    SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
           ROW_NUMBER() OVER (
               ORDER BY ts_rank(tsv, to_tsquery('simple', %(tsquery)s)) DESC
           ) AS rnk
    FROM rag_chunks_v2
    WHERE index_version = %(index_version)s AND tsv @@ to_tsquery('simple', %(tsquery)s)
      AND ts_rank(tsv, to_tsquery('simple', %(tsquery)s)) >= %(kw_min_score)s
      AND is_parent = FALSE
      AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id = %(tenant_id)s)
      AND (%(tags)s::text[] IS NULL OR tags = '{}' OR tags && %(tags)s::text[])
    LIMIT %(limit_each)s
), fused AS (
    SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
           SUM(score) AS rrf_score
    FROM (
        -- Dense retrieval is the semantic baseline; sparse matches supplement it.
        SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
               1.0 / (20 + rnk) AS score
        FROM vec
        UNION ALL
        SELECT chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at,
               1.0 / (60 + rnk) AS score
        FROM kw
    ) u
    GROUP BY chunk_id, parent_id, title, source, section, content, tenant_id, tags, created_at
)
SELECT chunk_id, parent_id, title, source, section, content, rrf_score, created_at
FROM fused ORDER BY rrf_score DESC LIMIT %(top_k)s;
"""


# ── 纯函数：预分词 / tsquery 构造（无 DB 也可测）─────────────

# 中文停用词表（过滤高频虚词，保留名词/动词/形容词等实词）
_CHINESE_STOPWORDS = {
    "的", "了", "在", "是", "我", "你", "他", "她", "它", "们", "这", "那", "个", "么", "什么",
    "怎么", "如何", "为什么", "哪里", "哪儿", "谁", "啥", "咋", "咋样", "怎么样",
    "都", "也", "还", "就", "只", "才", "甚至", "已经", "正在", "一下", "一会", "会儿",
    "上", "下", "左", "右", "前", "后", "里", "外", "中", "内", "外面", "里面",
    "有", "没", "没有", "不", "没", "别", "不要", "不能", "不会", "不是", "没用",
    "要", "想", "需要", "应该", "可以", "能", "会", "必须", "得", "想要", "希望",
    "和", "与", "或", "或者", "以及", "跟", "给", "把", "被", "让", "使", "叫",
    "对", "关于", "对于", "至于", "按", "按照", "根据", "由于", "因为", "所以",
    "如果", "假如", "要是", "除非", "只有", "无论", "不管", "虽然", "尽管", "即使",
    "然后", "接着", "后来", "最后", "终于", "突然", "忽然", "竟然", "居然",
    "很", "非常", "特别", "极其", "十分", "太", "最", "更", "比较", "相对", "绝对",
    "这个", "那个", "这些", "那些", "这样", "那样", "这里", "那里", "哪里",
    "我们", "你们", "他们", "她们", "它们", "自己", "本人", "咱们",
    "一点", "一些", "一些", "一点点", "有点", "有几分", "稍微", "略微",
    "啊", "呀", "呢", "吧", "嘛", "哇", "呵", "哦", "呃", "嗯", "噢", "唉",
}

def _is_chinese_stopword(token: str) -> bool:
    """判断是否为中文停用词（单字或常用虚词）。"""
    if token in _CHINESE_STOPWORDS:
        return True
    # 单个汉字且不是常用实词（如"网"、"机"、"故"、"障"等保留）
    if len(token) == 1 and "\u4e00" <= token <= "\u9fff":
        # 保留常见技术/故障单字
        keep_single = {"网", "机", "故", "障", "修", "换", "坏", "烂", "卡", "慢", "热", "电", "池", "充", "屏", "幕", "摄", "像", "头", "卡", "顿", "死", "黑", "白", "花", "屏", "碎", "裂", "进", "水", "摔", "砸", "掉", "丢", "失", "找", "不", "到", "开", "关", "重", "启", "恢", "复", "出", "厂", "设", "置", "更", "新", "降", "级", "刷", "机", "解", "锁", "密", "码", "指", "纹", "面", "容", "账", "号", "登", "录", "退", "注", "销", "绑", "定", "解", "绑", "同", "步", "备份", "还原"}
        return token not in keep_single
    return False


def pretokenize(text: str) -> str:
    """中文预分词（jieba 优先，降级字符 bigram），供 simple 配置的 tsvector 用。"""
    if not text:
        return ""
    if _JIEBA_OK:
        tokens = [t.strip().lower() for t in jieba.cut(text) if t.strip()]
    else:
        tokens = []
        for run in re.findall(r"[一-鿿]+|[a-zA-Z0-9]+", text):
            if re.match(r"[a-zA-Z0-9]", run):
                tokens.append(run.lower())
            else:
                tokens.extend(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return " ".join(tokens)


def build_tsquery(query: str) -> str:
    """query → tsquery 字符串（OR 连接核心词，配合 kw_min_score 阈值过滤低质量匹配）。"""
    tokens = pretokenize(query).split()
    safe = [re.sub(r"[^0-9a-zA-Z一-鿿]", "", t) for t in tokens]
    safe = [t for t in safe if t and not _is_chinese_stopword(t)]
    if not safe:
        return "empty_query_no_match"
    
    # 去重保序
    seen = set()
    unique = []
    for t in safe:
        if t not in seen:
            seen.add(t)
            unique.append(t)
    
    # 使用 OR 连接，召回更宽；配合 kw_min_score 阈值过滤低质量匹配
    if len(unique) == 1:
        return unique[0]
    return " | ".join(unique)


def _vec_literal(vec: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(x):.7g}" for x in vec) + "]"


# ── 纯函数：BM25 分词 + 加权 RRF 融合（无 DB 也可测）──────────

RRF_K_VEC = 20
RRF_K_KW = 60


def _bm25_tokens(text: str) -> List[str]:
    """与 build_tsquery 一致的分词/清洗，供 BM25 计算词频和文档长度。"""
    out: List[str] = []
    for raw in pretokenize(text).split():
        token = re.sub(r"[^0-9a-zA-Z一-鿿]", "", raw)
        if token and not _is_chinese_stopword(token):
            out.append(token)
    return out


def _rrf_fuse_weighted(
    vector_results: Sequence[Dict[str, Any]],
    keyword_results: Sequence[Dict[str, Any]],
    *,
    top_k: int,
    k_vec: int = RRF_K_VEC,
    k_kw: int = RRF_K_KW,
) -> List[Dict[str, Any]]:
    """向量 + BM25 关键词的加权 RRF 融合。

    RRF(d) = 1/(k_vec + rank_vec) + 1/(k_kw + rank_kw)
    向量路 k_vec=20，关键词路 k_kw=60，因此向量路权重更高。
    只在一路出现的文档只累加该路得分。
    """
    scores: Dict[str, float] = {}
    payloads: Dict[str, Dict[str, Any]] = {}

    def _key(item: Dict[str, Any]) -> str:
        return str(item.get("id") or item.get("chunk_id") or
                   (item.get("title", ""), item.get("source", "")))

    for rank, item in enumerate(vector_results or [], start=1):
        key = _key(item)
        scores[key] = scores.get(key, 0.0) + 1.0 / (k_vec + rank)
        payloads.setdefault(key, item)

    for rank, item in enumerate(keyword_results or [], start=1):
        key = _key(item)
        scores[key] = scores.get(key, 0.0) + 1.0 / (k_kw + rank)
        payloads.setdefault(key, item)

    ranked = sorted(scores.keys(), key=lambda k: -scores[k])[:max(0, int(top_k))]
    results: List[Dict[str, Any]] = []
    for key in ranked:
        item = dict(payloads[key])
        rrf_score = round(scores[key], 6)
        item["score"] = rrf_score
        item["rrf_score"] = rrf_score
        results.append(item)
    return results


# ── Store 实现 ───────────────────────────────────────────────

class PgHybridStore:
    """Postgres 混合检索存储。

    Args:
        dsn: postgres 连接串（如 postgresql://user:pass@localhost:5432/rag）
        embed_fn: fn(text) -> List[float]，查询向量路需要；None 时向量路返回空
        embed_many_fn: fn(texts) -> List[List[float]]，导入时按批嵌入 child 块
        dim: 向量维度（须与建表一致）
    """

    def __init__(self, dsn: str,
                 embed_fn: Optional[Callable[[str], List[float]]] = None,
                 embed_many_fn: Optional[Callable[[Sequence[str]], List[List[float]]]] = None,
                 dim: int = EMBED_DIM):
        if not _PSYCOPG_OK:
            raise RuntimeError(
                "psycopg 未安装：pip install 'psycopg[binary]' pgvector")
        self.dsn = dsn
        self.embed_fn = embed_fn
        self.embed_many_fn = embed_many_fn
        self.dim = dim
        self._conn = None
        # Embedding 服务短暂失败时，不应让已经可用的关键词 RAG 一并不可用。
        # 失败后进入冷却期，避免重复请求风暴，并回退到 PostgreSQL 关键词检索。
        try:
            self._embedding_failure_cooldown = max(
                0.0, float(os.getenv("RAG_EMBEDDING_FAILURE_COOLDOWN_SECONDS", "60")))
        except (TypeError, ValueError):
            self._embedding_failure_cooldown = 60.0
        self._embedding_failed_until = 0.0
        self._embedding_failure_logged = False
        try:
            self._connect_timeout = max(
                1, int(float(os.getenv("PG_CONNECT_TIMEOUT", "5"))))
        except (TypeError, ValueError):
            self._connect_timeout = 5
        # BM25 参数：k1 控制词频饱和、b 控制文档长度归一化；标题词重复权重
        # 默认 2，与 tsv 中标题 A/正文 B 的加权意图一致。
        def _env_float(name: str, default: float) -> float:
            try:
                return float(os.getenv(name, str(default)))
            except (TypeError, ValueError):
                return default

        self._bm25_k1 = max(0.0, _env_float("RAG_BM25_K1", 1.5))
        self._bm25_b = min(1.0, max(0.0, _env_float("RAG_BM25_B", 0.75)))
        self._bm25_title_weight = max(
            1, int(_env_float("RAG_BM25_TITLE_WEIGHT", 2)))
        self._bm25_cache_ttl = max(
            0.0, _env_float("RAG_BM25_CACHE_TTL", 60.0))
        # key=(scope, tenant_id, tags_tuple) -> (built_at, BM25Index)
        # v2 index_version 不可变，缓存可跨请求复用；legacy 表用 TTL 失效。
        self._bm25_cache: Dict[Any, Any] = {}

    @classmethod
    def from_env(cls, embed_fn: Optional[Callable] = None,
                 embed_many_fn: Optional[Callable] = None) -> "PgHybridStore":
        dsn = (os.environ.get("PG_DSN")
               or os.environ.get("RAG_PG_DSN")
               or os.environ.get("DATABASE_URL")
               or "postgresql://postgres:postgres@localhost:5432/agent")
        if embed_fn is None:
            embed_fn = _default_embed_fn()
        return cls(dsn, embed_fn=embed_fn, embed_many_fn=embed_many_fn)

    # -- connection --

    def _connect(self):
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(
                self.dsn, autocommit=True, connect_timeout=self._connect_timeout)
            if _PGVECTOR_OK:
                try:
                    register_vector(self._conn)
                except Exception:
                    pass
        return self._conn

    def close(self):
        if self._conn is not None and not self._conn.closed:
            self._conn.close()

    # -- schema --

    def ensure_schema(self):
        """建表（幂等）。生产环境请走 migrations/001_hybrid_rag.sql。"""
        with self._connect().cursor() as cur:
            cur.execute(SCHEMA_SQL_TEMPLATE.format(dim=self.dim))
            # 存量库兼容：旧表没有 section 列时补列
            cur.execute(
                "ALTER TABLE rag_chunks "
                "ADD COLUMN IF NOT EXISTS section TEXT NOT NULL DEFAULT ''")
            cur.execute(
                "ALTER TABLE rag_documents "
                "ADD COLUMN IF NOT EXISTS corpus_hash TEXT NOT NULL DEFAULT ''")

    # -- write path --

    def upsert_document(self, doc_id: str, text: str,
                        title: str = "", source: str = "",
                        tenant_id: Optional[str] = None,
                        tags: Optional[List[str]] = None,
                        index_version: int = 1,
                        child_size: int = 300,
                        parent_size: int = 1200) -> Dict[str, int]:
        """文档 → parent/child 分块 → 嵌入 child → upsert。

        Returns: {"parents": n, "children": m}
        """
        from .hybrid_rag import chunk_document
        chunked = chunk_document(text, child_size=child_size,
                                 parent_size=parent_size, doc_id=doc_id)
        tags = tags or []
        children = list(chunked["children"])

        # 导入路径使用批量 embedding：避免每个 child 单独建立一次远程 HTTP
        # 请求；在 SiliconFlow 等远程服务下，这会把一次知识库重建从数十分钟
        # 降至按批次请求的耗时。向量必须在删除旧 chunk 前全部准备好，失败则
        # 保留原索引而不是静默写入没有 embedding 的半成品。
        child_embeddings: Dict[str, Optional[List[float]]] = {}
        if children and self.embed_many_fn is not None:
            try:
                vectors = self.embed_many_fn([child["text"] for child in children])
            except Exception as exc:
                raise RuntimeError(
                    f"failed to embed {len(children)} chunks for document {doc_id}") from exc
            if len(vectors) != len(children):
                raise RuntimeError(
                    f"embedding count mismatch for document {doc_id}: "
                    f"expected {len(children)}, got {len(vectors)}")
            child_embeddings = {
                child["child_id"]: vector
                for child, vector in zip(children, vectors)
            }

        # 小节标注：按字符偏移把每个 chunk 映射到所在 markdown 小节标题
        section_map = _section_for_chunk(text)  # chunk_start -> section title
        conn = self._connect()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO rag_documents
                    (doc_id, title, source, tenant_id, tags, content, index_version, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (doc_id) DO UPDATE SET
                    title = EXCLUDED.title, source = EXCLUDED.source,
                    tenant_id = EXCLUDED.tenant_id, tags = EXCLUDED.tags,
                    content = EXCLUDED.content,
                    index_version = EXCLUDED.index_version, updated_at = now()
                """,
                (doc_id, title, source, tenant_id, tags, text, index_version))
            # 重建该文档的 chunk（简单可靠：先删后插）
            cur.execute("DELETE FROM rag_chunks WHERE doc_id = %s", (doc_id,))

            for pid, parent in chunked["parents"].items():
                sec = section_map.get(parent.get("start", 0), "")
                self._insert_chunk(cur, pid, doc_id, None, True, title, source,
                                   sec, tenant_id, tags, parent["text"],
                                   embedding=None, index_version=index_version)
            for child in children:
                emb = child_embeddings.get(child["child_id"])
                if self.embed_many_fn is None and self.embed_fn is not None:
                    try:
                        emb = self.embed_fn(child["text"])
                    except Exception:
                        logger.warning("[pgvector] embedding failed while importing %s; "
                                       "writing this child without a vector", child["child_id"],
                                       exc_info=True)
                        emb = None
                sec = section_map.get(child.get("start", 0), "")
                self._insert_chunk(cur, child["child_id"], doc_id,
                                   child["parent_id"], False, title, source,
                                   sec, tenant_id, tags, child["text"],
                                   embedding=emb, index_version=index_version)
        if hasattr(self, "_bm25_cache"):
            self._bm25_cache.clear()
        return {"parents": len(chunked["parents"]),
                "children": len(chunked["children"])}

    @staticmethod
    def _insert_chunk(cur, chunk_id, doc_id, parent_id, is_parent, title,
                      source, section, tenant_id, tags, content, embedding,
                      index_version):
        emb_literal = _vec_literal(embedding) if embedding else None
        cur.execute(
            """
            INSERT INTO rag_chunks
                (chunk_id, doc_id, parent_id, is_parent, title, source, section,
                 tenant_id, tags, content, content_tokens, embedding, index_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s)
            ON CONFLICT (chunk_id) DO UPDATE SET
                content = EXCLUDED.content,
                content_tokens = EXCLUDED.content_tokens,
                section = EXCLUDED.section,
                embedding = EXCLUDED.embedding,
                index_version = EXCLUDED.index_version
            """,
            (chunk_id, doc_id, parent_id, is_parent, title, source, section,
             tenant_id, tags, content, pretokenize(content),
             emb_literal, index_version))

    # -- read path --

    def _query_embedding(self, query: str) -> Optional[List[float]]:
        """安全获取查询向量；失败时回退到 PostgreSQL 关键词检索。"""
        if self.embed_fn is None:
            return None
        now = time.monotonic()
        if now < self._embedding_failed_until:
            return None
        try:
            qvec = self.embed_fn(query)
            if not qvec:
                raise RuntimeError("embedding service returned an empty vector")
            self._embedding_failure_logged = False
            return list(qvec)
        except Exception as exc:
            # Evaluation can opt into fail-fast semantics.  Production keeps the
            # resilient keyword fallback, but a strict RAG evaluation must never
            # silently turn an embedding outage into a different retrieval system.
            strict = os.getenv("RAG_STRICT", "0").strip().lower() in {
                "1", "true", "yes", "on"
            }
            if strict:
                raise RuntimeError(
                    f"embedding unavailable in strict pgvector mode: {exc}"
                ) from exc
            self._embedding_failed_until = now + self._embedding_failure_cooldown
            if not self._embedding_failure_logged:
                logger.warning(
                    "[pgvector] embedding unavailable; using PostgreSQL keyword search "
                    "for %.1fs: %s", self._embedding_failure_cooldown, exc)
                self._embedding_failure_logged = True
            return None

    def _vector_search_qvec(self, qvec: Sequence[float], top_k: int,
                            tenant_id: Optional[str] = None,
                            tags: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        params = {"qvec": _vec_literal(qvec), "tenant_id": tenant_id,
                  "tags": tags, "top_k": max(0, int(top_k))}
        with self._connect().cursor() as cur:
            cur.execute(VECTOR_ONLY_SQL, params)
            rows = cur.fetchall()
        return [self._row_to_result(r, score_idx=7) for r in rows]

    def _load_bm25_index(self, *, version: Optional[str] = None,
                         tenant_id: Optional[str] = None,
                         tags: Optional[List[str]] = None) -> BM25Index:
        """加载并按缓存构建 BM25 语料索引。

        v2 的 index_version 是不可变版本，按 (version, tenant, tags) 缓存；
        legacy rag_chunks 可能被写入，使用 RAG_BM25_CACHE_TTL 控制刷新。
        """
        tags_tuple = tuple(sorted(str(t) for t in (tags or [])))
        cache_key = ("v2" if version else "legacy", version, tenant_id, tags_tuple)
        cache = getattr(self, "_bm25_cache", None)
        if cache is None:
            cache = {}
            self._bm25_cache = cache
        now = time.time()
        cached = cache.get(cache_key)
        ttl = float(getattr(self, "_bm25_cache_ttl", 60.0))
        if cached is not None:
            built_at, cached_index = cached
            if version is not None or (ttl > 0 and (now - built_at) < ttl):
                return cached_index

        if version:
            sql = """SELECT chunk_id,parent_id,title,source,section,content,created_at
                     FROM rag_chunks_v2
                     WHERE index_version=%(index_version)s AND is_parent=FALSE
                       AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id=%(tenant_id)s)
                       AND (%(tags)s::text[] IS NULL OR tags='{}' OR tags && %(tags)s::text[])"""
            params: Dict[str, Any] = {
                "index_version": version, "tenant_id": tenant_id,
                "tags": list(tags) if tags else None,
            }
        else:
            sql = """SELECT chunk_id,parent_id,title,source,section,content,created_at
                     FROM rag_chunks
                     WHERE is_parent=FALSE
                       AND (%(tenant_id)s::text IS NULL OR tenant_id IS NULL OR tenant_id=%(tenant_id)s)
                       AND (%(tags)s::text[] IS NULL OR tags='{}' OR tags && %(tags)s::text[])"""
            params = {
                "tenant_id": tenant_id,
                "tags": list(tags) if tags else None,
            }
        with self._connect().cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

        title_weight = max(1, int(getattr(self, "_bm25_title_weight", 2)))
        documents = []
        for row in rows:
            title = row[2] or ""
            content = row[5] or ""
            tokens = (_bm25_tokens(title) * title_weight) + _bm25_tokens(content)
            created = row[6]
            payload = {
                "id": row[0],
                "parent_id": row[1],
                "title": title,
                "source": row[3] or "",
                "section": row[4] or "",
                "content": content,
                "text": content,
                "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
            }
            documents.append((payload, tokens))

        index = BM25Index(
            documents,
            k1=float(getattr(self, "_bm25_k1", 1.5)),
            b=float(getattr(self, "_bm25_b", 0.75)),
        )
        cache[cache_key] = (now, index)
        logger.info(
            "[pgvector] BM25 index built: scope=%s chunks=%d k1=%.2f b=%.2f title_weight=%d",
            version or "legacy", index.doc_count,
            float(getattr(self, "_bm25_k1", 1.5)),
            float(getattr(self, "_bm25_b", 0.75)), title_weight,
        )
        return index

    def hybrid_search(self, query: str, top_k: int = 50,
                      tenant_id: Optional[str] = None,
                      tags: Optional[List[str]] = None,
                      rrf_k: int = 60,
                      kw_min_score: float = 0.01) -> List[Dict[str, Any]]:
        """向量召回 + BM25 关键词召回 + 加权 RRF 融合。

        向量路 RRF 常数 = rrf_k // 3（默认 20），关键词路 = rrf_k（默认 60），
        因此向量路权重更高；两路先各自取 max(top_k, 50) 个候选，再融合取 top_k。
        """
        qvec = self._query_embedding(query)
        if not qvec:
            return self.keyword_search(query, top_k=top_k,
                                       tenant_id=tenant_id, tags=tags,
                                       kw_min_score=kw_min_score)
        branch_k = max(top_k, 50)
        vector_hits = self._vector_search_qvec(
            qvec, branch_k, tenant_id=tenant_id, tags=tags)
        keyword_hits = self.keyword_search(
            query, top_k=branch_k, tenant_id=tenant_id, tags=tags,
            kw_min_score=kw_min_score)
        k_kw = max(1, int(rrf_k))
        k_vec = max(1, k_kw // 3)
        return _rrf_fuse_weighted(
            vector_hits, keyword_hits, top_k=top_k, k_vec=k_vec, k_kw=k_kw)

    def vector_search(self, query: str, top_k: int = 50,
                      tenant_id: Optional[str] = None,
                      tags: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """dense 单路（供 HybridRetriever 的 vector_search_fn 注入）。"""
        qvec = self._query_embedding(query)
        if not qvec:
            return []
        return self._vector_search_qvec(qvec, top_k, tenant_id=tenant_id, tags=tags)

    def keyword_search(self, query: str, top_k: int = 50,
                       tenant_id: Optional[str] = None,
                       tags: Optional[List[str]] = None,
                       kw_min_score: float = 0.01) -> List[Dict[str, Any]]:
        """BM25 关键词单路检索（替代 PostgreSQL ts_rank）。

        Args:
            kw_min_score: BM25 最低分阈值，低于该值的关键词结果不参与融合。
        """
        try:
            min_score = max(0.0, float(
                os.getenv("RAG_KW_MIN_SCORE", str(kw_min_score))))
        except (TypeError, ValueError):
            min_score = max(0.0, float(kw_min_score))
        index = self._load_bm25_index(
            version=None, tenant_id=tenant_id, tags=tags)
        hits = index.search(
            _bm25_tokens(query), top_k=top_k, min_score=min_score)
        results: List[Dict[str, Any]] = []
        for score, payload in hits:
            item = dict(payload)
            item["score"] = round(float(score), 6)
            results.append(item)
        return results

    def load_parent_map(self, tenant_id: Optional[str] = None) -> Dict[str, Dict]:
        """加载 parent 块映射，供 HybridRetriever(parent_map=...) 注入。"""
        sql = ("SELECT chunk_id, title, source, section, content FROM rag_chunks "
               "WHERE is_parent = TRUE")
        args: tuple = ()
        if tenant_id is not None:
            sql += " AND (tenant_id IS NULL OR tenant_id = %s)"
            args = (tenant_id,)
        with self._connect().cursor() as cur:
            cur.execute(sql, args)
            rows = cur.fetchall()
        return {r[0]: {"parent_id": r[0], "title": r[1],
                       "source": r[2], "section": r[3], "text": r[4]} for r in rows}


    # -- versioned index path ---------------------------------

    def _require_v2_dimension(self) -> None:
        """Fail before SQL when a client targets the fixed v2 vector column."""
        if self.dim != V2_EMBED_DIM:
            raise ValueError(
                f"versioned index requires {V2_EMBED_DIM}-dimension embeddings; got {self.dim}. "
                "Create a dedicated migration/table before using another dimension."
            )

    def create_index_version(self, index_version: str, *, corpus_hash: str = "",
                             embedding_model: str = "", status: str = "building",
                             chunking_config: Optional[Dict[str, Any]] = None,
                             notes: str = "") -> None:
        """Register an immutable index build before writing its chunks."""
        if not index_version or not re.match(r"^[A-Za-z0-9._-]+$", index_version):
            raise ValueError("index_version must contain only letters, digits, '.', '_' or '-'")
        if status not in {"building", "shadow", "active", "retired", "failed"}:
            raise ValueError(f"unsupported index status: {status}")
        self._require_v2_dimension()
        if status == "active":
            raise ValueError("create a version as building/shadow, then call activate_index_version()")
        with self._connect().cursor() as cur:
            cur.execute(
                """INSERT INTO rag_index_versions
                   (index_version, corpus_hash, embedding_model, embedding_dimensions,
                    chunking_config, status, notes)
                   VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s)
                   ON CONFLICT (index_version) DO NOTHING""",
                (index_version, corpus_hash, embedding_model, self.dim,
                 json.dumps(chunking_config or {}, ensure_ascii=False), status, notes),
            )
            if cur.rowcount != 1:
                raise ValueError(
                    f"index version already exists: {index_version}; choose a new immutable version name"
                )

    def get_active_index_version(self) -> Optional[str]:
        with self._connect().cursor() as cur:
            cur.execute("SELECT index_version FROM rag_index_versions "
                        "WHERE status='active' ORDER BY activated_at DESC NULLS LAST LIMIT 1")
            row = cur.fetchone()
        return row[0] if row else None

    def set_index_status(self, index_version: str, status: str) -> None:
        if status not in {"building", "shadow", "active", "retired", "failed"}:
            raise ValueError(f"unsupported index status: {status}")
        if status == "active":
            raise ValueError("activate_index_version() is required for an atomic active switch")
        transitions = {
            "building": {"shadow", "failed"},
            "shadow": {"retired", "failed"},
            "active": {"retired"},
            "retired": set(),
            "failed": set(),
        }
        conn = self._connect()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM rag_index_versions WHERE index_version=%s FOR UPDATE",
                            (index_version,))
                row = cur.fetchone()
                if not row:
                    raise ValueError(f"unknown index version: {index_version}")
                current = str(row[0])
                if status not in transitions.get(current, set()):
                    raise ValueError(f"invalid index status transition: {current} -> {status}")
                cur.execute("UPDATE rag_index_versions SET status=%s WHERE index_version=%s",
                            (status, index_version))

    def activate_index_version(self, index_version: str) -> None:
        """Atomically switch active version; previous active becomes retired."""
        self._require_v2_dimension()
        conn = self._connect()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT status, embedding_dimensions FROM rag_index_versions "
                            "WHERE index_version=%s FOR UPDATE", (index_version,))
                row = cur.fetchone()
                if not row:
                    raise ValueError(f"unknown index version: {index_version}")
                if str(row[0]) not in {"shadow", "retired"}:
                    raise ValueError(
                        f"only a complete shadow/retired index can be activated; current={row[0]}"
                    )
                if int(row[1]) != self.dim:
                    raise ValueError(f"embedding dimension mismatch: db={row[1]} client={self.dim}")
                cur.execute("UPDATE rag_index_versions SET status='retired' WHERE status='active'")
                cur.execute("UPDATE rag_index_versions SET status='active', activated_at=now() "
                            "WHERE index_version=%s", (index_version,))

    def upsert_versioned_document(self, index_version: str, doc_id: str, text: str,
                                  title: str = "", source: str = "",
                                  tenant_id: Optional[str] = None,
                                  tags: Optional[List[str]] = None,
                                  child_size: int = 300, parent_size: int = 1200) -> Dict[str, int]:
        """Write one document into v2 tables; old index remains untouched."""
        self._require_v2_dimension()
        from .hybrid_rag import chunk_document
        chunked = chunk_document(text, child_size=child_size, parent_size=parent_size, doc_id=doc_id)
        children = list(chunked["children"])
        vectors = []
        if children and self.embed_many_fn is not None:
            vectors = list(self.embed_many_fn([c["text"] for c in children]))
            if len(vectors) != len(children):
                raise RuntimeError(f"embedding count mismatch for {doc_id}: {len(vectors)} != {len(children)}")
        elif children and self.embed_fn is not None:
            vectors = [self.embed_fn(c["text"]) for c in children]
        if vectors and any(len(v) != self.dim for v in vectors if v):
            raise ValueError(f"embedding dimension mismatch for version {index_version}")
        section_map = _section_for_chunk(text)
        tags = tags or []
        conn = self._connect()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM rag_index_versions WHERE index_version=%s FOR UPDATE",
                            (index_version,))
                row = cur.fetchone()
                if not row:
                    raise ValueError(f"unknown index version: {index_version}")
                if str(row[0]) != "building":
                    raise ValueError(
                        f"cannot write index version {index_version} with status={row[0]}; "
                        "only a building version is writable"
                    )
                cur.execute("""INSERT INTO rag_documents_v2
                    (index_version,doc_id,title,source,tenant_id,tags,content,content_sha256,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now())
                    ON CONFLICT (index_version,doc_id) DO UPDATE SET
                      title=EXCLUDED.title,source=EXCLUDED.source,tenant_id=EXCLUDED.tenant_id,
                      tags=EXCLUDED.tags,content=EXCLUDED.content,
                      content_sha256=EXCLUDED.content_sha256,updated_at=now()""",
                    (index_version, doc_id, title, source, tenant_id, tags, text,
                     hashlib.sha256(text.encode("utf-8")).hexdigest()))
                cur.execute("DELETE FROM rag_chunks_v2 WHERE index_version=%s AND doc_id=%s",
                            (index_version, doc_id))
                for pid, parent in chunked["parents"].items():
                    self._insert_chunk_v2(cur, index_version, pid, doc_id, None, True, title, source,
                                          section_map.get(parent.get("start", 0), ""), tenant_id, tags,
                                          parent["text"], None)
                for child, vector in zip(children, vectors or [None] * len(children)):
                    self._insert_chunk_v2(cur, index_version, child["child_id"], doc_id,
                                          child["parent_id"], False, title, source,
                                          section_map.get(child.get("start", 0), ""), tenant_id, tags,
                                          child["text"], vector)
        if hasattr(self, "_bm25_cache"):
            self._bm25_cache.clear()
        return {"parents": len(chunked["parents"]), "children": len(children)}

    @staticmethod
    def _insert_chunk_v2(cur, index_version, chunk_id, doc_id, parent_id, is_parent,
                         title, source, section, tenant_id, tags, content, embedding):
        cur.execute("""INSERT INTO rag_chunks_v2
            (index_version,chunk_id,doc_id,parent_id,is_parent,title,source,section,tenant_id,tags,
             content,content_tokens,embedding)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)""",
            (index_version, chunk_id, doc_id, parent_id, is_parent, title, source, section,
             tenant_id, tags, content, pretokenize(content),
             _vec_literal(embedding) if embedding else None))

    def _versioned_vector_search_qvec(self, qvec: Sequence[float], top_k: int,
                                      index_version: str,
                                      tenant_id: Optional[str] = None,
                                      tags: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        params = {"qvec": _vec_literal(qvec), "index_version": index_version,
                  "tenant_id": tenant_id, "tags": tags,
                  "top_k": max(0, int(top_k))}
        with self._connect().cursor() as cur:
            cur.execute(VERSIONED_VECTOR_ONLY_SQL, params)
            rows = cur.fetchall()
        return [self._row_to_result(r, score_idx=7) for r in rows]

    def versioned_hybrid_search(self, query: str, top_k: int = 50,
                                index_version: Optional[str] = None,
                                tenant_id: Optional[str] = None,
                                tags: Optional[List[str]] = None, rrf_k: int = 60,
                                kw_min_score: float = 0.01) -> List[Dict[str, Any]]:
        """版本化索引：向量召回 + BM25 关键词召回 + 加权 RRF 融合。"""
        self._require_v2_dimension()
        version = index_version or self.get_active_index_version()
        if not version:
            return []
        qvec = self._query_embedding(query)
        if not qvec:
            return self.versioned_keyword_search(
                query, top_k, version, tenant_id, tags, kw_min_score=kw_min_score
            )
        try:
            kw_min_score = max(0.0, float(os.getenv("RAG_KW_MIN_SCORE", str(kw_min_score))))
        except (TypeError, ValueError):
            kw_min_score = max(0.0, float(kw_min_score))
        branch_k = max(top_k, 50)
        vector_hits = self._versioned_vector_search_qvec(
            qvec, branch_k, version, tenant_id=tenant_id, tags=tags)
        keyword_hits = self.versioned_keyword_search(
            query, top_k=branch_k, index_version=version,
            tenant_id=tenant_id, tags=tags, kw_min_score=kw_min_score)
        k_kw = max(1, int(rrf_k))
        k_vec = max(1, k_kw // 3)
        return _rrf_fuse_weighted(
            vector_hits, keyword_hits, top_k=top_k, k_vec=k_vec, k_kw=k_kw)

    def versioned_keyword_search(self, query: str, top_k: int = 50,
                                 index_version: Optional[str] = None,
                                 tenant_id: Optional[str] = None,
                                 tags: Optional[List[str]] = None,
                                 kw_min_score: float = 0.01) -> List[Dict[str, Any]]:
        """版本化索引的 BM25 关键词检索。"""
        self._require_v2_dimension()
        version = index_version or self.get_active_index_version()
        if not version:
            return []
        try:
            min_score = max(0.0, float(
                os.getenv("RAG_KW_MIN_SCORE", str(kw_min_score))))
        except (TypeError, ValueError):
            min_score = max(0.0, float(kw_min_score))
        index = self._load_bm25_index(
            version=version, tenant_id=tenant_id, tags=tags)
        hits = index.search(
            _bm25_tokens(query), top_k=top_k, min_score=min_score)
        results: List[Dict[str, Any]] = []
        for score, payload in hits:
            item = dict(payload)
            item["score"] = round(float(score), 6)
            results.append(item)
        return results

    def load_parent_map_versioned(self, index_version: Optional[str] = None,
                                  tenant_id: Optional[str] = None) -> Dict[str, Dict]:
        self._require_v2_dimension()
        version = index_version or self.get_active_index_version()
        if not version:
            return {}
        sql = "SELECT chunk_id,title,source,section,content FROM rag_chunks_v2 " \
              "WHERE index_version=%s AND is_parent=TRUE"
        args = [version]
        if tenant_id is not None:
            sql += " AND (tenant_id IS NULL OR tenant_id=%s)"
            args.append(tenant_id)
        with self._connect().cursor() as cur:
            cur.execute(sql, tuple(args)); rows = cur.fetchall()
        return {r[0]: {"parent_id": r[0], "title": r[1], "source": r[2],
                       "section": r[3], "text": r[4]} for r in rows}

    @staticmethod
    def _row_to_result(row, score_idx: int) -> Dict[str, Any]:
        created = row[7] if score_idx == 6 else row[6]
        return {
            "id": row[0],
            "parent_id": row[1],
            "title": row[2] or "",
            "source": row[3] or "",
            "section": row[4] or "",
            "content": row[5] or "",
            "text": row[5] or "",
            "score": round(float(row[score_idx] or 0.0), 6),
            "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
        }


def _section_for_chunk(text: str) -> Dict[int, str]:
    """按字符偏移建 小节标题 映射：chunk_start -> section title。

    用 markdown heading 切分；无 heading 的引言部分归 "（文档引言）"。
    返回 _SectionLookup 对象（支持 .get(offset)）。
    """
    try:
        from .knowledge_sections import parse_markdown_sections
    except ImportError:
        return _SectionLookup([])
    return _SectionLookup(parse_markdown_sections(text))


class _SectionLookup:
    """把 parse_markdown_sections 结果变成可查询的映射对象（支持 .get(offset)）。"""

    def __init__(self, sections: List[Dict]):
        self._sections = sections

    def get(self, offset: int, default: str = "") -> str:
        if not self._sections:
            return default
        off = int(offset or 0)
        title = default
        for sec in self._sections:
            if int(sec.get("start", 0)) <= off:
                title = str(sec.get("title") or default)
            else:
                break
        return title


def _default_embed_fn() -> Optional[Callable[[str], List[float]]]:
    """默认 embedding：优先统一 EmbeddingClient（OPENAI_*），降级 vector_rag。"""
    try:
        from .embedding_client import EmbeddingClient
        client = EmbeddingClient.from_env(strict=False)
        if client is not None:
            return client.embed_one
    except Exception:
        pass
    try:
        from .vector_rag import _get_embedding
        return lambda text: _get_embedding(text)
    except Exception:
        return None


if __name__ == "__main__":
    # 冒烟：仅打印 SQL 与分词结果，不连库
    print(build_tsquery("咋连WiFi 没声音"))
    print(json.dumps({"psycopg": _PSYCOPG_OK, "pgvector": _PGVECTOR_OK,
                      "jieba": _JIEBA_OK}))

