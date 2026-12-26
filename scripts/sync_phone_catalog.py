#!/usr/bin/env python3
"""Idempotently sync data/phone_catalog.json into PostgreSQL and RAG.

What it does:
1. Validates dataset invariants (26 base + 5 special editions for this snapshot).
2. Applies migrations/009_phone_catalog.sql (never touches existing RAG tables).
3. Upserts phone_models and phone_variants in one transaction.
4. With --with-rag: clones the current active v2 index into a new immutable build
   (preserving existing embeddings), adds the 31 structured model knowledge
   sections with keyword tokens (NULL embeddings if no embedder is configured),
   and atomically activates the new version only after all writes succeed.

DSN resolution order: --dsn > DATABASE_URL/POSTGRES_DSN/PGVECTOR_DSN env >
running docker container (--docker-container, default langgraph-postgres).
Container credentials are read via `docker inspect` in memory and never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402


def load_dataset() -> dict[str, Any]:
    payload = json.loads((ROOT / "data" / "phone_catalog.json").read_text(encoding="utf-8"))
    models = payload["models"]
    base = [m for m in models if m["catalog_kind"] == "base"]
    special = [m for m in models if m["catalog_kind"] == "special_edition"]
    ids = [m["model_id"] for m in models]
    assert len(base) == 26 and len(special) == 5, f"unexpected base/special count: {len(base)}/{len(special)}"
    assert len(ids) == len(set(ids)), "duplicate model_id"
    assert len({m['model_name'] for m in models}) == len(models), "duplicate model_name"
    for m in models:
        assert m["soc"] and "见官方" not in m["soc"], f"missing SoC: {m['model_id']}"
        assert m["battery_mah"] and m["battery_mah"] >= 4000, f"invalid battery: {m['model_id']}"
        assert m["official_spec_url"] or m["source_status"] != "official_specs_page"
    return payload


def resolve_dsn(args: argparse.Namespace) -> str:
    if args.dsn:
        return args.dsn
    dotenv: dict[str, str] = {}
    env_path = ROOT / ".env"
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                dotenv[k.strip()] = v.strip().strip('"').strip("'")
    for key in ("DATABASE_URL", "POSTGRES_DSN", "PGVECTOR_DSN", "PG_DSN"):
        if os.environ.get(key, "").strip():
            return os.environ[key].strip()
        if dotenv.get(key, "").strip():
            return dotenv[key].strip()
    container = args.docker_container
    raw = subprocess.check_output(["docker", "inspect", container], text=True, encoding="utf-8")
    info = json.loads(raw)[0]
    env = {}
    for kv in info.get("Config", {}).get("Env", []):
        if "=" in kv:
            k, v = kv.split("=", 1)
            env[k] = v
    user = env.get("POSTGRES_USER", "postgres")
    password = env.get("POSTGRES_PASSWORD", "")
    db = env.get("POSTGRES_DB", user)
    ports = (info.get("NetworkSettings", {}).get("Ports") or {}).get("5432/tcp") or []
    host_port = str(ports[0]["HostPort"]) if ports and ports[0].get("HostPort") else "5432"
    auth = f"{quote_plus(user)}:{quote_plus(password)}" if password else quote_plus(user)
    return f"postgresql://{auth}@127.0.0.1:{host_port}/{quote_plus(db)}"


MODEL_COLUMNS = [
    "model_id", "parent_model_id", "catalog_kind", "brand", "model_name", "series", "series_position",
    "aliases", "market", "network", "channel_type", "listing_type", "release_date", "release_date_text",
    "date_precision", "release_sort_date", "in_window", "form_factor", "soc", "ram_storage_summary",
    "display_summary", "refresh_rate_hz", "battery_mah", "wired_charge_w", "wireless_charge_w",
    "camera_summary", "protection_rating", "weight_g", "thickness_mm", "os_version", "highlights",
    "target_scenarios", "official_snapshot_price_cny", "price_snapshot_note", "price_source_url",
    "price_observed_at", "official_spec_url", "source_status", "source_urls", "notes", "spec_excerpt",
    "content_sha256",
]
JSONB_COLS = {"aliases", "highlights", "target_scenarios", "source_urls"}


def upsert_phone_tables(dsn: str, payload: dict[str, Any]) -> tuple[int, int]:
    sql = (ROOT / "migrations" / "009_phone_catalog.sql").read_text(encoding="utf-8-sig")
    models = sorted(payload["models"], key=lambda m: 1 if m["parent_model_id"] else 0)

    updates = ", ".join(f"{c}=EXCLUDED.{c}" for c in MODEL_COLUMNS if c != "model_id") + ", updated_at=now()"
    model_sql = f"INSERT INTO phone_models ({', '.join(MODEL_COLUMNS)}) VALUES ({', '.join(['%s'] * len(MODEL_COLUMNS))}) ON CONFLICT (model_id) DO UPDATE SET {updates}"
    vcols = [
        "variant_id", "model_id", "edition_name", "ram_gb", "storage_gb", "storage_label",
        "msrp_price_cny", "launch_deal_price_cny", "latest_verified_price_cny", "price_observed_at",
        "is_special_edition", "price_note", "source_url",
    ]
    vupdates = ", ".join(f"{c}=EXCLUDED.{c}" for c in vcols if c != "variant_id") + ", updated_at=now()"
    variant_sql = f"INSERT INTO phone_variants ({', '.join(vcols)}) VALUES ({', '.join(['%s'] * len(vcols))}) ON CONFLICT (variant_id) DO UPDATE SET {vupdates}"

    model_rows = []
    v_rows = []
    for m in models:
        values = []
        for c in MODEL_COLUMNS:
            if c == "content_sha256":
                digest = hashlib.sha256(json.dumps(m, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
                values.append(digest)
            elif c in JSONB_COLS:
                values.append(json.dumps(m.get(c) or [], ensure_ascii=False))
            else:
                values.append(m.get(c))
        model_rows.append(tuple(values))
        for v in m.get("variants") or []:
            v_row = dict(v, model_id=m["model_id"])
            v_rows.append(tuple(v_row.get(c) for c in vcols))

    with psycopg.connect(dsn, connect_timeout=10) as conn:
        with conn.transaction():
            conn.execute(sql)
            with conn.cursor() as cur:
                cur.executemany(model_sql, model_rows)
                cur.executemany(variant_sql, v_rows)
    return len(model_rows), len(v_rows)


def _markdown_sections() -> list[tuple[str, str, str, list[str]]]:
    """Return [(doc_id_suffix, title, section_text, tags)] from generated knowledge markdown."""
    text = (ROOT / "knowledge" / "xiaomi-redmi-models-last-year.md").read_text(encoding="utf-8")
    out = []
    header, *blocks = text.split("\n## ")
    out.append(("overview", "小米与红米近一年机型知识库总览（2025-12-25 至 2026-12-25）", header.strip(), ["手机机型", "近一年机型", "选购总览"]))
    for b in blocks:
        body = "## " + b.strip()
        title_line = b.split("\n", 1)[0].strip()
        title = title_line.split("（")[0].strip()
        doc_id = hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
        tags = ["手机机型", "近一年机型", "小米" if "Xiaomi" in title else "红米", title]
        out.append((f"model-{doc_id}", f"{title}｜官方参数与价格口径（近一年）", body, tags))
    return out


def sync_rag_version(dsn: str, store_dim: int | None = None) -> dict[str, Any]:
    from agent.pgvector_hybrid import PgHybridStore

    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=10) as conn:
        ver_row = conn.execute("SELECT * FROM rag_index_versions WHERE status='active' ORDER BY activated_at DESC LIMIT 1").fetchone()
        old_ver = ver_row["index_version"] if ver_row else None
        dim = int(ver_row["embedding_dimensions"]) if ver_row else int(store_dim or 1024)
        emb_model = str(ver_row["embedding_model"]) if ver_row else "keyword-only"
        chunk_cfg = ver_row["chunking_config"] if ver_row else {}

    sections = _markdown_sections()
    corpus_hash = hashlib.sha256("".join(text for _, _, text, _ in sections).encode("utf-8")).hexdigest()
    new_ver = f"phone-catalog-20261225-{corpus_hash[:10]}"

    store = PgHybridStore(dsn, embed_fn=None, dim=dim)
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=10) as conn:
        exists = conn.execute("SELECT status FROM rag_index_versions WHERE index_version=%s", (new_ver,)).fetchone()

    if exists and exists["status"] == "active":
        return {"index_version": new_ver, "action": "already_active", "documents_added": len(sections)}

    if not exists:
        chunk_cfg_json = json.dumps(chunk_cfg if isinstance(chunk_cfg, dict) else {}, ensure_ascii=False)
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            with conn.transaction():
                conn.execute(
                    """INSERT INTO rag_index_versions
                       (index_version, corpus_hash, embedding_model, embedding_dimensions,
                        chunking_config, status, notes)
                       VALUES (%s,%s,%s,%s,%s::jsonb,'building',%s)""",
                    (new_ver, corpus_hash, emb_model, dim, chunk_cfg_json,
                     f"Clone active snapshot {old_ver or 'none'} + 31 structured Xiaomi/REDMI model docs; new docs keyword-indexed with NULL embeddings until real embedding service is available."),
                )
                if old_ver:
                    # Clone existing documents and chunks (including vectors) into the new immutable version.
                    conn.execute(
                        """INSERT INTO rag_documents_v2
                           (index_version, doc_id, title, source, tenant_id, tags, content, content_sha256, created_at, updated_at)
                           SELECT %s, doc_id, title, source, tenant_id, tags, content, content_sha256, created_at, updated_at
                           FROM rag_documents_v2 WHERE index_version=%s""",
                        (new_ver, old_ver),
                    )
                    conn.execute(
                        """INSERT INTO rag_chunks_v2
                           (index_version, chunk_id, doc_id, parent_id, is_parent, title, source, section,
                            tenant_id, tags, content, content_tokens, embedding, created_at)
                           SELECT %s, chunk_id, doc_id, parent_id, is_parent, title, source, section,
                                  tenant_id, tags, content, content_tokens, embedding, created_at
                           FROM rag_chunks_v2 WHERE index_version=%s""",
                        (new_ver, old_ver),
                    )
    elif exists and exists["status"] != "building":
        # An interrupted prior attempt left shadow/retired/failed version with same hash; build a fresh name.
        import time
        new_ver = f"{new_ver}-{int(time.time()) % 100000}"
        store.create_index_version(new_ver, corpus_hash=corpus_hash, embedding_model=emb_model,
                                   status="building", chunking_config=chunk_cfg if isinstance(chunk_cfg, dict) else {},
                                   notes="Retry build for phone catalog knowledge update")

    for suffix, title, body, tags in sections:
        store.upsert_versioned_document(
            new_ver, f"phone_catalog_2026:{suffix}", body,
            title=title, source="knowledge/xiaomi-redmi-models-last-year.md",
            tags=tags, child_size=320, parent_size=1200,
        )

    # Compute corpus hash over all document hashes in the new version.
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        rows = conn.execute("SELECT content_sha256 FROM rag_documents_v2 WHERE index_version=%s ORDER BY doc_id", (new_ver,)).fetchall()
        full_hash = hashlib.sha256("".join(r[0] for r in rows).encode("utf-8")).hexdigest()
        conn.execute("UPDATE rag_index_versions SET corpus_hash=%s WHERE index_version=%s", (full_hash, new_ver))
        conn.commit()

    store.set_index_status(new_ver, "shadow")
    store.activate_index_version(new_ver)
    hits = store.versioned_keyword_search("REDMI K100 电池 无线充", top_k=5, index_version=new_ver)
    return {"index_version": new_ver, "previous_active": old_ver, "action": "activated",
            "documents_added": len(sections), "total_documents": len(rows), "probe_titles": [h["title"] for h in hits[:3]]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default="", help="PostgreSQL DSN (never printed)")
    parser.add_argument("--docker-container", default="langgraph-postgres", help="Fallback Postgres docker container name")
    parser.add_argument("--with-rag", action="store_true", help="Clone active v2 RAG snapshot, append model docs, activate new version")
    parser.add_argument("--dry-run", action="store_true", help="Validate dataset and report counts only")
    args = parser.parse_args()

    payload = load_dataset()
    variants = sum(len(m.get("variants") or []) for m in payload["models"])
    print(json.dumps({"validation": "ok", "base_models": 26, "special_editions": 5, "variants": variants,
                      "window": [payload["window_start"], payload["window_end"]]}, ensure_ascii=False))
    if args.dry_run:
        return
    dsn = resolve_dsn(args)
    mc, vc = upsert_phone_tables(dsn, payload)
    print(json.dumps({"phone_tables_upserted": True, "models": mc, "variants": vc}, ensure_ascii=False))
    if args.with_rag:
        print(json.dumps(sync_rag_version(dsn), ensure_ascii=False))


if __name__ == "__main__":
    main()
