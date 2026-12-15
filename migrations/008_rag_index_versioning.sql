-- 008_rag_index_versioning.sql
-- 可回滚的 pgvector 知识索引版本：不改动旧 rag_documents/rag_chunks，
-- 新索引可先 shadow 导入和评测，通过后再原子切换 active 版本。

CREATE TABLE IF NOT EXISTS rag_index_versions (
    index_version       TEXT PRIMARY KEY,
    corpus_hash         TEXT NOT NULL DEFAULT '',
    embedding_model     TEXT NOT NULL DEFAULT '',
    embedding_dimensions INTEGER NOT NULL DEFAULT 1024 CHECK (embedding_dimensions > 0),
    chunking_config     JSONB NOT NULL DEFAULT '{}'::jsonb,
    status              TEXT NOT NULL DEFAULT 'building'
                        CHECK (status IN ('building', 'shadow', 'active', 'retired', 'failed')),
    notes               TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS rag_documents_v2 (
    index_version TEXT NOT NULL REFERENCES rag_index_versions(index_version) ON DELETE CASCADE,
    doc_id        TEXT NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    tenant_id     TEXT,
    tags          TEXT[] NOT NULL DEFAULT '{}',
    content       TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (index_version, doc_id)
);

-- 本项目运行中的 Qwen 8B embedding 会投影到 1024 维；如需改变维度，请新建表/迁移，
-- 不允许在已有 vector 列上直接混写不同维度的向量。
CREATE TABLE IF NOT EXISTS rag_chunks_v2 (
    index_version TEXT NOT NULL,
    chunk_id      TEXT NOT NULL,
    doc_id        TEXT NOT NULL,
    parent_id     TEXT,
    is_parent     BOOLEAN NOT NULL DEFAULT FALSE,
    title         TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT '',
    section       TEXT NOT NULL DEFAULT '',
    tenant_id     TEXT,
    tags          TEXT[] NOT NULL DEFAULT '{}',
    content       TEXT NOT NULL,
    content_tokens TEXT NOT NULL DEFAULT '',
    embedding     vector(1024),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('simple', coalesce(content_tokens, '')), 'B')
    ) STORED,
    PRIMARY KEY (index_version, chunk_id),
    FOREIGN KEY (index_version, doc_id)
        REFERENCES rag_documents_v2(index_version, doc_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_rag_index_versions_status
    ON rag_index_versions (status, activated_at DESC);
-- At most one active index. Activation retires the old index then switches atomically.
CREATE UNIQUE INDEX IF NOT EXISTS uq_rag_index_versions_one_active
    ON rag_index_versions ((status)) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_rag_chunks_v2_tsv
    ON rag_chunks_v2 USING GIN (tsv);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_v2_tenant_version
    ON rag_chunks_v2 (index_version, tenant_id);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_v2_parent_version
    ON rag_chunks_v2 (index_version, parent_id);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_v2_tags
    ON rag_chunks_v2 USING GIN (tags);
CREATE INDEX IF NOT EXISTS idx_rag_chunks_v2_vec
    ON rag_chunks_v2 USING hnsw (embedding vector_cosine_ops);

-- 旧库升级时没有 active 版本并不自动切流；由导入脚本在完整导入和评测后显式 activate。
