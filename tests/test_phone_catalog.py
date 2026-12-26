"""Unit and optional DB integration tests for the structured phone catalog."""
from __future__ import annotations

import re

import pytest

from agent import phone_catalog as pc
from agent import rag_backend


@pytest.fixture(scope="module")
def snapshot_models():
    return pc.load_snapshot_items()


def test_dataset_shape_and_window(snapshot_models):
    base = [m for m in snapshot_models if m["catalog_kind"] == "base"]
    special = [m for m in snapshot_models if m["catalog_kind"] == "special_edition"]
    assert len(base) == 26
    assert len(special) == 5
    assert len({m["model_name"] for m in snapshot_models}) == len(snapshot_models)
    assert sum(len(m["variants"]) for m in snapshot_models) == 87
    for m in snapshot_models:
        if m["release_date"]:
            assert "2025-12-25" <= m["release_date"] <= "2026-12-25"
        assert m["battery_mah"] and m["battery_mah"] >= 4000
        assert "英寸" in m["display_summary"]
        assert m["soc"] and "见官方" not in m["soc"]


def test_storage_labels_and_battery_consistency(snapshot_models):
    for m in snapshot_models:
        for v in m["variants"]:
            if v["storage_gb"] is not None and v["storage_gb"] < 1024:
                assert "0TB" not in v["storage_label"], (m["model_id"], v)
                assert "TB" not in v["storage_label"]
            if v["storage_gb"] == 1024:
                assert "1TB" in v["storage_label"]
        for hl in m["highlights"]:
            for mah in re.findall(r"(\d{4,5})mAh", hl):
                assert int(mah) == m["battery_mah"], (m["model_id"], hl, m["battery_mah"])


def test_pure_filters(snapshot_models):
    only_4g, n4 = pc.filter_models(snapshot_models, network="4G")
    assert n4 == 1 and only_4g[0]["model_id"] == "redmi-17c"

    special, ns = pc.filter_models(snapshot_models, catalog_kind="special_edition")
    assert ns == 5 and all(m["catalog_kind"] == "special_edition" for m in special)

    wireless, nw = pc.filter_models(snapshot_models, wireless_only=True, catalog_kind="base")
    ids = {m["model_id"] for m in wireless}
    assert "redmi-k100" not in ids and "redmi-k100-pro" in ids and nw == len(ids)

    k90u, _ = pc.filter_models(snapshot_models, q="K90至尊")
    assert k90u and k90u[0]["model_id"] == "redmi-k90-ultra"

    budget, nb = pc.filter_models(snapshot_models, brand="REDMI", max_price=2000, sort="price_asc")
    assert nb > 0
    prices = [m["reference_price_cny"] for m in budget]
    assert prices == sorted(prices)
    assert all(p <= 2000 for p in prices)


def test_chat_evidence_triggers_only_for_relevant_queries():
    k100_hits = pc.build_chat_evidence_hits("REDMI K100 支持无线充电吗", max_items=2)
    assert k100_hits
    assert "K100" in k100_hits[0]["title"]
    assert "未列入无线充电配置" in k100_hits[0]["text"]
    assert k100_hits[0]["score"] >= 0.9 and k100_hits[0]["title"] and k100_hits[0]["source"]

    assert pc.build_chat_evidence_hits("手机连不上 Wi-Fi 怎么办") == []

    budget_hits = pc.build_chat_evidence_hits("2000元以内推荐哪款红米大电池手机", max_items=2)
    assert budget_hits and all("REDMI" in h["text"] for h in budget_hits)


def test_rag_backend_prepends_catalog_only_on_relevant(monkeypatch):
    sentinel = [{"title": "WiFi troubleshooting", "text": "reset wifi", "content": "reset wifi", "source": "kb", "score": 0.5}]
    monkeypatch.setattr(rag_backend, "retrieve_with_backend", lambda *a, **kw: list(sentinel))
    monkeypatch.setattr(rag_backend, "select_backend", lambda: "tfidf")

    merged = rag_backend.retrieve("K100 电池多少毫安，支持无线充吗", top_k=3)
    assert merged[0]["catalog_supplement"] is True
    assert any(x.get("title") == "WiFi troubleshooting" for x in merged)

    wifi = rag_backend.retrieve("手机连不上 Wi-Fi 怎么办", top_k=3)
    assert wifi == sentinel


@pytest.mark.integration
def test_db_integration_when_configured():
    pytest.importorskip("psycopg")
    from dotenv import load_dotenv
    load_dotenv(pc.ROOT / ".env")
    items = pc._load_db_items()
    if items is None:
        pytest.skip("DATABASE_URL not configured or database unreachable")
    db_items = pc._load_db_items()
    assert db_items and len(db_items) == 31
    assert all("variants" in m for m in db_items)
