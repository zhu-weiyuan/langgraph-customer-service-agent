#!/usr/bin/env python3
"""Clean full rebuild of the pgvector RAG index with breadcrumb-aware chunking.

Unlike incremental clone+append ingestion, this script:
1. Chunks the authoritative 33 knowledge/*.md files from scratch with model-safe
   breadcrumb prefixes (never merging across different H2 sections such as two phones).
2. Computes REAL embeddings for every child chunk via EmbeddingClient (no NULL
   vectors, no borrowed vectors from an old index).
3. Writes an isolated `building` v2 index version transactionally per document,
   refreshes legacy rag_chunks for graph FK integrity, and re-syncs KG evidence
   via ``sync_document_graph``.
4. Verifies SQL-level child vector non-null count == child count before moving the
   version to `shadow`.  It NEVER switches active on its own; use --activate.

Usage:
    python scripts/rebuild_clean_rag.py --build
    python scripts/rebuild_clean_rag.py --activate <index_version>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

# Keep remote embedding calls reliable and moderate in size (before client init).
os.environ["EMBEDDING_BATCH_SIZE"] = "16"
os.environ["EMBEDDING_TIMEOUT_SECONDS"] = "60"
os.environ["EMBEDDING_MAX_RETRIES"] = "5"

import psycopg

from agent.embedding_client import EmbeddingClient
from agent.knowledge_chunking import chunk_markdown_breadcrumbs
from agent.knowledge_graph import sync_document_graph
from agent.pgvector_hybrid import PgHybridStore, _vec_literal, pretokenize

STATE_FILE = Path(os.getenv("TEMP", "/tmp")) / "clean-rag-build.json"


def kb_files() -> list[Path]:
    files = [
        p for p in sorted((ROOT / "knowledge").glob("*.md"))
        if p.name != "README.md" and not p.name.startswith("_")
    ]
    return files


def _embed_batch(client: EmbeddingClient, texts: list[str]) -> list[list[float]]:
    for attempt in range(1, 5):
        try:
            vectors = list(client.embed(texts))
            if len(vectors) != len(texts) or any(not v for v in vectors):
                raise RuntimeError(f"invalid embedding response size={len(vectors)} expected={len(texts)}")
            return vectors
        except Exception as exc:  # noqa: BLE001
            if attempt == 4:
                raise
            wait = 2 ** attempt * 2
            print(f"  [embed retry {attempt}] {type(exc).__name__}: {str(exc)[:120]}; sleep {wait}s", flush=True)
            time.sleep(wait)
    return []


def _write_doc(
    dsn: str,
    store: PgHybridStore,
    *,
    index_version: str,
    doc_id: str,
    title: str,
    source: str,
    raw_text: str,
    chunked: dict,
    vectors: list[list[float]],
    corpus_hash: str,
    client_dim: int,
) -> None:
    children = list(chunked["children"])
    parents = chunked["parents"]
    tags = ["clean-kb"]
    conn = store._connect()
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM rag_index_versions WHERE index_version=%s FOR UPDATE", (index_version,))
            row = cur.fetchone()
            if not row or str(row[0]) != "building":
                raise RuntimeError(f"index version {index_version} is not in building state: {row}")

            cur.execute(
                """INSERT INTO rag_documents_v2
                    (index_version,doc_id,title,source,tenant_id,tags,content,content_sha256,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now())
                    ON CONFLICT (index_version,doc_id) DO UPDATE SET
                      title=EXCLUDED.title,source=EXCLUDED.source,content=EXCLUDED.content,
                      content_sha256=EXCLUDED.content_sha256,updated_at=now()""",
                (index_version, doc_id, title, source, None, tags, raw_text,
                 hashlib.sha256(raw_text.encode("utf-8")).hexdigest()),
            )
            cur.execute("DELETE FROM rag_chunks_v2 WHERE index_version=%s AND doc_id=%s", (index_version, doc_id))
            for pid, parent in parents.items():
                p_text = parent["text"] if isinstance(parent, dict) else str(parent)
                p_section = str(parent.get("scope") or title) if isinstance(parent, dict) else title
                PgHybridStore._insert_chunk_v2(
                    cur, index_version, pid, doc_id, None, True, title, source, p_section, None, tags, p_text, None
                )
            for child, vec in zip(children, vectors):
                PgHybridStore._insert_chunk_v2(
                    cur, index_version, child["child_id"], doc_id, child["parent_id"], False,
                    title, source, child.get("section") or title, None, tags, child["text"], vec,
                )

            # Keep legacy tables in sync for this doc so kg_evidence FKs stay valid
            # and any legacy fallback reader sees the same clean content.
            cur.execute(
                """INSERT INTO rag_documents
                    (doc_id,title,source,tenant_id,tags,content,index_version,corpus_hash,created_at,updated_at)
                    VALUES (%s,%s,%s,NULL,%s,%s,1,%s,now(),now())
                    ON CONFLICT (doc_id) DO UPDATE SET
                      title=EXCLUDED.title, source=EXCLUDED.source, content=EXCLUDED.content,
                      corpus_hash=EXCLUDED.corpus_hash, updated_at=now()""",
                (doc_id, title, source, tags, raw_text, corpus_hash),
            )
            cur.execute("DELETE FROM rag_chunks WHERE doc_id=%s", (doc_id,))
            for pid, parent in parents.items():
                p_text = parent["text"] if isinstance(parent, dict) else str(parent)
                cur.execute(
                    """INSERT INTO rag_chunks
                        (chunk_id,doc_id,parent_id,is_parent,title,source,tenant_id,tags,content,content_tokens,index_version,created_at,section,embedding)
                        VALUES (%s,%s,%s,TRUE,%s,%s,NULL,%s,%s,%s,1,now(),%s,NULL)
                        ON CONFLICT (chunk_id) DO NOTHING""",
                    (pid, doc_id, None, title, source, tags, p_text, pretokenize(p_text),
                     str(parent.get("scope") or title) if isinstance(parent, dict) else title),
                )
            for child, vec in zip(children, vectors):
                cur.execute(
                    """INSERT INTO rag_chunks
                        (chunk_id,doc_id,parent_id,is_parent,title,source,tenant_id,tags,content,content_tokens,index_version,created_at,section,embedding)
                        VALUES (%s,%s,%s,FALSE,%s,%s,NULL,%s,%s,%s,1,now(),%s,%s::vector)
                        ON CONFLICT (chunk_id) DO UPDATE SET
                          content=EXCLUDED.content, section=EXCLUDED.section, title=EXCLUDED.title""",
                    (child["child_id"], doc_id, child["parent_id"], title, source, tags,
                     child["text"], pretokenize(child["text"]), child.get("section") or title, _vec_literal(vec)),
                )
            sync_document_graph(
                cur, doc_id=doc_id,
                children=[{**c, "doc_id": doc_id} for c in children],
                tenant_id="public",
            )


def build(child_size: int, parent_size: int) -> None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL not set")

    client = EmbeddingClient.from_env(strict=True)
    if client is None:
        raise RuntimeError("EmbeddingClient could not be initialized from .env")
    dim = int(os.getenv("EMBEDDING_DIMENSIONS") or 1024)
    client_dim = int(getattr(client, "dimensions", None) or getattr(client, "dim", None) or dim)

    files = kb_files()
    prepared = []
    hasher = hashlib.sha256()
    for f in files:
        raw = f.read_text(encoding="utf-8")
        doc_id = f.stem
        first_h1 = next((ln[2:].strip() for ln in raw.splitlines() if ln.startswith("# ")), doc_id)
        chunked = chunk_markdown_breadcrumbs(raw, child_size=child_size, parent_size=parent_size, doc_id=doc_id)
        if not chunked["children"]:
            raise RuntimeError(f"no child chunks produced for {f.name}")
        prepared.append((f, doc_id, first_h1, raw, chunked))
        hasher.update(doc_id.encode("utf-8") + hashlib.sha256(raw.encode("utf-8")).digest())

    corpus_hash = hasher.hexdigest()
    version = f"phone-clean-{date.today():%Y%m%d}-{corpus_hash[:8]}"
    print(f"Build version={version} dim={client_dim} model={client.model} files={len(files)}", flush=True)

    store = PgHybridStore(dsn=dsn, embed_fn=client.embed_one, embed_many_fn=client.embed, dim=client_dim)
    with psycopg.connect(dsn) as conn:
        existing = conn.execute("SELECT status FROM rag_index_versions WHERE index_version=%s", (version,)).fetchone()
    if existing:
        if str(existing[0]) != "failed":
            raise RuntimeError(f"version {version} already exists with status={existing[0]}; refusing to overwrite non-failed version")
        with psycopg.connect(dsn) as conn:
            # Only failed immutable build artifacts are removed (never active/shadow/retired).
            conn.execute("DELETE FROM rag_documents_v2 WHERE index_version=%s", (version,))
            conn.execute("DELETE FROM rag_chunks_v2 WHERE index_version=%s", (version,))
            conn.execute("DELETE FROM rag_index_versions WHERE index_version=%s AND status='failed'", (version,))
            conn.commit()

    store.create_index_version(
        version,
        corpus_hash=corpus_hash,
        embedding_model=str(client.model),
        status="building",
        chunking_config={
            "strategy": "markdown_breadcrumb_context",
            "child_size": child_size,
            "parent_size": parent_size,
            "cross_h2_merge": False,
            "corpus": "knowledge/*.md (33 authoritative files, no cloned synthetic snapshots)",
        },
        notes="Full clean rebuild with per-model breadcrumb prefixes and real embeddings for 100% of child chunks.",
    )

    t0 = time.perf_counter()
    total_children = 0
    try:
        for idx, (f, doc_id, title, raw, chunked) in enumerate(prepared, start=1):
            ts = time.perf_counter()
            texts = [c["text"] for c in chunked["children"]]
            vecs = _embed_batch(client, texts)
            for v in vecs:
                if len(v) != client_dim:
                    raise RuntimeError(f"dim mismatch on {doc_id}: {len(v)} != {client_dim}")
            _write_doc(
                dsn, store, index_version=version, doc_id=doc_id, title=title, source=f.name,
                raw_text=raw, chunked=chunked, vectors=vecs, corpus_hash=corpus_hash, client_dim=client_dim,
            )
            total_children += len(texts)
            print(
                f"[{idx:02d}/{len(prepared)}] {doc_id}: children={len(texts)} parents={len(chunked['parents'])} "
                f"embedded_all=yes ({time.perf_counter() - ts:.1f}s, elapsed {time.perf_counter() - t0:.0f}s)",
                flush=True,
            )
    except Exception:
        try:
            store.set_index_status(version, "failed")
        except Exception:
            pass
        raise

    # Strict SQL gate: 0 NULL child vectors, exact document/chunk counts.
    with psycopg.connect(dsn) as conn:
        total_v2, vec_v2, null_v2 = conn.execute(
            """SELECT count(*), count(embedding), count(*) FILTER (WHERE embedding IS NULL)
               FROM rag_chunks_v2 WHERE index_version=%s AND NOT is_parent""", (version,)
        ).fetchone()
        doc_v2 = conn.execute(
            "SELECT count(*) FROM rag_documents_v2 WHERE index_version=%s", (version,)
        ).fetchone()[0]
        kg_counts = {
            "entities": conn.execute("SELECT count(*) FROM kg_entities").fetchone()[0],
            "relations": conn.execute("SELECT count(*) FROM kg_relations").fetchone()[0],
            "evidence": conn.execute("SELECT count(*) FROM kg_evidence").fetchone()[0],
        }
    assert doc_v2 == len(files), f"doc count mismatch {doc_v2} != {len(files)}"
    assert total_v2 == total_children and null_v2 == 0 and vec_v2 == total_v2, (
        f"vector completeness failed: total={total_v2} vec={vec_v2} null={null_v2} expected={total_children}"
    )
    store.set_index_status(version, "shadow")

    info = {
        "version": version,
        "corpus_hash": corpus_hash,
        "embedding_model": str(client.model),
        "embedding_dimensions": client_dim,
        "child_size": child_size,
        "parent_size": parent_size,
        "documents": doc_v2,
        "child_chunks": total_v2,
        "child_vectors_nonnull": vec_v2,
        "child_vectors_null": null_v2,
        "kg_counts": kg_counts,
        "build_seconds": round(time.perf_counter() - t0, 1),
    }
    STATE_FILE.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print("BUILD_OK " + json.dumps(info, ensure_ascii=False), flush=True)


def activate(version: str) -> None:
    dsn = os.environ["DATABASE_URL"]
    store = PgHybridStore(dsn=dsn, dim=int(os.getenv("EMBEDDING_DIMENSIONS") or 1024))
    with psycopg.connect(dsn) as conn:
        old_active = conn.execute("SELECT index_version FROM rag_index_versions WHERE status='active'").fetchone()
        total, vec = conn.execute(
            "SELECT count(*), count(embedding) FROM rag_chunks_v2 WHERE index_version=%s AND NOT is_parent", (version,)
        ).fetchone()
        if total == 0 or vec != total:
            raise RuntimeError(f"refuse to activate incomplete version {version}: total={total} vec={vec}")
    store.activate_index_version(version)
    with psycopg.connect(dsn) as conn:
        new_active = conn.execute("SELECT index_version FROM rag_index_versions WHERE status='active'").fetchone()[0]
    print(json.dumps({"old_active": old_active[0] if old_active else None, "new_active": new_active,
                      "rollback_command": f"python scripts/rebuild_clean_rag.py --activate {old_active[0] if old_active else ''}"}, ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--activate", default="")
    ap.add_argument("--child-size", type=int, default=450)
    ap.add_argument("--parent-size", type=int, default=1500)
    args = ap.parse_args()
    if args.build:
        build(args.child_size, args.parent_size)
    elif args.activate:
        activate(args.activate)
    else:
        ap.print_help()
