# -*- coding: utf-8 -*-
"""Pure guards for the immutable pgvector v2 index workflow."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.pgvector_hybrid import (  # noqa: E402
    V2_EMBED_DIM,
    VERSIONED_HYBRID_SEARCH_SQL,
    PgHybridStore,
)


def _store(dim: int) -> PgHybridStore:
    """Avoid opening PostgreSQL: these guards must fail before any I/O."""
    store = PgHybridStore.__new__(PgHybridStore)
    store.dim = dim
    return store


def test_v2_index_dimension_guard_fails_before_database_io():
    store = _store(4096)
    with pytest.raises(ValueError, match="1024-dimension"):
        store.create_index_version("mobile-20260831")


def test_v2_rejects_direct_active_creation_before_database_io():
    store = _store(V2_EMBED_DIM)
    with pytest.raises(ValueError, match="activate_index_version"):
        store.create_index_version("mobile-20260831", status="active")


def test_v2_rejects_non_atomic_active_status_update_before_database_io():
    store = _store(V2_EMBED_DIM)
    with pytest.raises(ValueError, match="activate_index_version"):
        store.set_index_status("mobile-20260831", "active")


def test_versioned_hybrid_sql_filters_each_retrieval_branch():
    # Both vector and keyword CTEs must scope to the requested index.  A
    # filter only on the fused result would leak candidates from shadow builds.
    assert VERSIONED_HYBRID_SEARCH_SQL.count("index_version = %(index_version)s") == 2
    assert "rag_chunks_v2" in VERSIONED_HYBRID_SEARCH_SQL


def test_migration_enforces_at_most_one_active_index():
    migration = (ROOT / "migrations" / "008_rag_index_versioning.sql").read_text(encoding="utf-8")
    assert "uq_rag_index_versions_one_active" in migration
    assert "WHERE status = 'active'" in migration
