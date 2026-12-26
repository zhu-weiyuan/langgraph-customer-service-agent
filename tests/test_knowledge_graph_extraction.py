from __future__ import annotations

from agent.knowledge_graph import extract_entities, extract_relations, normalize_entity


def _triples(text: str) -> set[tuple[str, str, str]]:
    return {
        (item["subject"], item["predicate"], item["object"])
        for item in extract_relations(text, tenant_id="public", chunk_id="c1", doc_id="d1")
    }


def test_extract_entities_uses_longest_non_overlapping_model_alias():
    entities = extract_entities("小米 15 Ultra 和 小米 15 Pro 对比，普通小米 15 也支持。")
    assert entities == ["小米15 Ultra", "小米15 Pro", "小米15"]


def test_normalize_entity_preserves_multipart_canonical_names():
    assert normalize_entity("小米15 Ultra") == "小米15 Ultra"
    assert normalize_entity("小米 15 Ultra") == "小米15 Ultra"
    assert normalize_entity("redmi k80 pro") == "Redmi K80 Pro"
    assert normalize_entity("  WiFi ") == "WiFi"


def test_extract_relations_model_points_to_attributes_not_components_to_components():
    text = "小米 15 Ultra 搭载骁龙 8 Gen 3，配备 6.73 英寸屏幕，电池 5410mAh。"
    triples = _triples(text)

    assert ("小米15 Ultra", "has_chip", "骁龙8Gen3") in triples
    assert ("小米15 Ultra", "has_screen", "屏幕") in triples
    assert ("小米15 Ultra", "has_battery", "电池") in triples
    assert not any(
        predicate == "has_battery" and subject != "小米15 Ultra"
        for subject, predicate, _ in triples
    )


def test_extract_relations_does_not_cross_clause_or_sentence_boundaries():
    text = (
        "设置→电池→查看电池健康度。\n"
        "WiFi 环境下更新，保持 50% 以上电量。"
    )
    triples = _triples(text)

    assert not any(
        {subject, obj} == {"WiFi", "电池"}
        for subject, _, obj in triples
    )
    assert ("电池", "related_to", "保修") not in triples


def test_non_model_pairs_use_one_canonical_related_to_direction():
    triples = _triples("电池和充电需要一起检查，充电与电池都会影响续航。")
    related = {(subject, obj) for subject, predicate, obj in triples if predicate == "related_to"}
    assert ("充电", "电池") in related
    assert ("电池", "充电") not in related


def test_relation_quote_is_the_supporting_segment_not_the_whole_chunk():
    text = "小米 15 Ultra 搭载骁龙 8 Gen 3。\n另一段只讲退换货政策，与屏幕无关。"
    relations = extract_relations(text, tenant_id="public", chunk_id="c1", doc_id="d1")
    relation = next(r for r in relations if (r["subject"], r["predicate"], r["object"]) == (
        "小米15 Ultra", "has_chip", "骁龙8Gen3"
    ))
    assert relation["quote"] == "小米 15 Ultra 搭载骁龙 8 Gen 3"
