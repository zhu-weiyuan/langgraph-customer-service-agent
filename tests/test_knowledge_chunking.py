from __future__ import annotations

from agent.knowledge_chunking import chunk_markdown_breadcrumbs
from agent.knowledge_graph import extract_entities, extract_relations, normalize_entity

SAMPLE = """# 小米 / REDMI 近一年机型知识库

## REDMI Note 18 Pro Max（基础机型）
### 续航与充电
| 项目 | 参数 |
| 电池容量 | 典型值 10080mAh |
| 有线充电 | 支持 120W 有线快充 |

### 处理器与移动平台
搭载第五代骁龙 8 至尊版移动平台。

## Xiaomi 17 Ultra（基础机型）
### 续航与充电
电池典型值 6800mAh，支持 90W 有线充电。
"""


def test_chunk_breadcrumbs_keep_model_context_and_never_cross_h2():
    out = chunk_markdown_breadcrumbs(SAMPLE, child_size=120, parent_size=300, doc_id="cat")
    children = out["children"]
    assert children
    # No parent contains two different phone models
    for p in out["parents"].values():
        assert not ("REDMI Note 18 Pro Max" in p["text"] and "Xiaomi 17 Ultra" in p["text"])

    note_batt = [c for c in children if "10080mAh" in c["text"]]
    assert note_batt and all("REDMI Note 18 Pro Max" in c["text"] for c in note_batt)
    assert all("续航与充电" in c["section"] for c in note_batt)


def test_table_rows_stay_intact_not_cut_mid_row():
    out = chunk_markdown_breadcrumbs(SAMPLE, child_size=90, parent_size=200, doc_id="cat")
    for c in out["children"]:
        for row in c["text"].splitlines():
            assert not (row.startswith("|") and row.count("|") < 3)


def test_dynamic_entities_and_relations_cover_new_models():
    text = "【REDMI Note 18 Pro Max（基础机型） › 续航与充电】\n| 电池容量 | 典型值 10080mAh |"
    ents = extract_entities(text)
    assert "REDMI Note 18 Pro Max" in ents
    assert normalize_entity("红米Note18ProMax") == "REDMI Note 18 Pro Max"
    assert "REDMI Note 18 Pro Max" in extract_entities("红米Note18ProMax 电池")
    assert extract_entities("红米Note 17 Pro 焕新版多少钱")[:1] == ["REDMI Note 17 Pro 焕新版"]

    rels = extract_relations(text, chunk_id="c1", parent_id="p1", doc_id="d")
    triples = {(r["subject"], r["predicate"], r["object"]) for r in rels}
    assert ("REDMI Note 18 Pro Max", "has_battery", "电池") in triples


def test_relation_id_is_canonical_across_aliases():
    from agent.knowledge_graph import extract_relations
    a = extract_relations("红米Note 18 Pro 电池容量 10080mAh", chunk_id="c1")
    b = extract_relations("REDMI Note 18 Pro 电池容量 10080mAh", chunk_id="c1")
    ids_a = {(r["subject"], r["predicate"], r["object"]): r["relation_id"] for r in a}
    ids_b = {(r["subject"], r["predicate"], r["object"]): r["relation_id"] for r in b}
    common = set(ids_a) & set(ids_b)
    assert common and all(ids_a[k] == ids_b[k] for k in common)
