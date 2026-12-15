# -*- coding: utf-8 -*-
"""Unit tests for model+field ranking boost."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.rag_backend import (
    _normalize_model_name,
    _extract_param_fields,
    _model_field_boost,
)


def _item(title, content, section=""):
    return {"title": title, "content": content, "section": section, "source": "product-info"}


def test_normalize_xiaomi15ultra():
    assert _normalize_model_name("小米15Ultra电池多大") == "小米 15 Ultra"


def test_normalize_redmi_k80_ultra():
    assert _normalize_model_name("Redmi K80 Ultra 的电池容量、处理器和防水信息一起说下") == "Redmi K80 Ultra"


def test_normalize_xiaomi15():
    assert _normalize_model_name("小米15的屏幕怎么样") == "小米 15"


def test_extract_param_fields():
    fields = _extract_param_fields("Redmi K80 Ultra 的电池容量、处理器和防水信息")
    assert "电池" in fields
    assert "处理器" in fields
    assert "防水" in fields


def test_model_field_boost_hits_detailed_block():
    query = "小米15Ultra电池多大"
    detailed = _item("小米 15 Ultra 详细参数", "电池：5410mAh，90W 有线快充，80W 无线快充")
    catalog = _item("小米手机产品线总览", "小米 15 Ultra | 6.73寸 | 5410mAh")
    assert _model_field_boost(query, detailed) > _model_field_boost(query, catalog)


def test_model_field_boost_uses_pgvector_section_heading():
    # pgvector rows expose the source name as title and the model heading as section.
    query = "\u5c0f\u7c7315 Pro\u7535\u6c60\u5bb9\u91cf\u662f\u591a\u5c11\uff1f"
    detailed = _item("product-info", "\u7535\u6c60\uff1a6100mAh", section="\u5c0f\u7c73 15 Pro \u8be6\u7ec6\u53c2\u6570")
    generic = _item("product-info", "| \u5c0f\u7c73 15 Pro | 6100mAh", section="\u5c0f\u7c73\u54c1\u724c\u5728\u552e\u4e3b\u529b\u673a\u578b\uff082025\u5e74\uff09")
    assert _model_field_boost(query, detailed) > _model_field_boost(query, generic)
    assert _model_field_boost(query, detailed) >= 1.2

def test_model_field_boost_zero_for_unrelated():
    query = "怎么申请退货"
    item = _item("退货政策", "7 天无理由退货")
    assert _model_field_boost(query, item) == 0.0
