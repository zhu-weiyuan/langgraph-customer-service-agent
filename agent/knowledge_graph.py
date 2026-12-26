"""Small, conservative Graph-RAG augmentation layer.

The graph never invents facts: every returned hit is joined to a source RAG
chunk.  Extraction is intentionally rule-based and runs at ingest time; online
requests only resolve aliases and expand one or two hops in PostgreSQL.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

logger = logging.getLogger("agent.knowledge_graph")

ENTITY_ALIASES: dict[str, tuple[str, ...]] = {
    # 手机型号
    "小米15": ("小米15", "小米 15", "xiaomi 15", "mi 15"),
    "小米15 Pro": ("小米15 Pro", "小米 15 Pro", "xiaomi 15 pro", "mi 15 pro"),
    "小米15 Ultra": ("小米15 Ultra", "小米 15 Ultra", "xiaomi 15 ultra", "mi 15 ultra"),
    "小米 MIX Fold 4": ("MIX Fold 4", "mix fold 4", "折叠屏"),
    "小米 Civi 5 Pro": ("Civi 5 Pro", "civi 5 pro"),
    "小米 Civi 4 Pro": ("Civi 4 Pro", "civi 4 pro"),
    "Redmi K80 Pro": ("Redmi K80 Pro", "K80 Pro", "k80 pro"),
    "Redmi K80 Ultra": ("Redmi K80 Ultra", "K80 Ultra", "k80 ultra"),
    "Redmi Turbo 4": ("Redmi Turbo 4", "Turbo 4", "turbo 4"),
    "Redmi Note 14 Pro+": ("Note 14 Pro+", "note 14 pro+"),
    "Redmi Note 14 Pro": ("Note 14 Pro", "note 14 pro"),
    "Redmi Note 14 5G": ("Note 14 5G", "note 14 5g"),
    "Redmi 14R 5G": ("Redmi 14R 5G", "14R 5G", "14r 5g"),
    # 核心组件/功能
    "骁龙8Gen3": ("骁龙8Gen3", "骁龙 8 Gen 3", "8Gen3", "Snapdragon 8 Gen 3"),
    "天玑9400": ("天玑9400", "天玑 9400", "Dimensity 9400"),
    "天玑8400": ("天玑8400", "天玑 8400", "Dimensity 8400"),
    "莱卡镜头": ("莱卡镜头", "莱卡", "Leica"),
    "澎湃OS": ("澎湃OS", "HyperOS", "小米系统"),
    "小米云服务": ("小米云服务", "小米云", "云服务"),
    "小米账号": ("小米账号", "小米ID", "Mi Account"),
    "查找手机": ("查找手机", "找手机", "定位手机"),
    "以旧换新": ("以旧换新", "折价换新", "回收"),
    "分期免息": ("分期免息", "免息分期", "花呗分期", "白条分期"),
    "Care+": ("Care+", "care plus", "延保"),
    # 通用概念
    "保修": ("保修", "维修", "售后"),
    "退换货": ("退换货", "退货", "换货", "退款"),
    "发票": ("发票", "开票"),
    "WiFi": ("wifi", "wi-fi", "无线网络", "无线连接"),
    "蓝牙": ("蓝牙",),
    "电池": ("电池", "电量", "续航", "mAh"),
    "充电": ("充电", "快充", "有线充电", "无线充电"),
    "屏幕": ("屏幕", "显示屏", "AMOLED", "LTPO"),
    "相机": ("相机", "摄像头", "拍照", "摄影"),
    "处理器": ("处理器", "芯片", "CPU", "SoC"),
    "内存": ("内存", "RAM", "运存"),
    "存储": ("存储", "ROM", "闪存", "UFS"),
}

PHONE_MODEL_ENTITIES = frozenset({
    "小米15", "小米15 Pro", "小米15 Ultra",
    "小米 MIX Fold 4", "小米 Civi 5 Pro", "小米 Civi 4 Pro",
    "Redmi K80 Pro", "Redmi K80 Ultra", "Redmi Turbo 4",
    "Redmi Note 14 Pro+", "Redmi Note 14 Pro", "Redmi Note 14 5G",
    "Redmi 14R 5G",
})


def _load_catalog_model_aliases() -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
    """Build dynamic model aliases from data/phone_catalog.json (read-only, optional)."""
    import json
    from pathlib import Path

    aliases_by_canonical: dict[str, tuple[str, ...]] = {}
    lookup: dict[str, str] = {}
    path = Path(__file__).resolve().parents[1] / "data" / "phone_catalog.json"
    try:
        models = json.loads(path.read_text(encoding="utf-8")).get("models", [])
    except Exception:
        models = []
    for item in models:
        name = str(item.get("model_name") or "").strip()
        if not name:
            continue
        if name.startswith("Xiaomi "):
            rest = name[len("Xiaomi "):]
            brands = ("Xiaomi", "xiaomi", "小米")
        elif name.startswith("REDMI "):
            rest = name[len("REDMI "):]
            brands = ("REDMI", "Redmi", "redmi", "红米")
        else:
            rest = name
            brands = (name,)
        names = {name}
        for b in brands:
            names.add(f"{b} {rest}")
            names.add(f"{b}{rest}")
            names.add(f"{b}{rest.replace(' ', '')}")
        # Series tokens like "Note 18 Pro Max" / "K90 至尊版" / "Turbo 5" are distinctive.
        if rest and rest[0].isascii() and rest[0].isalpha() and not rest.startswith("R"):
            names.add(rest)
            names.add(rest.replace(" ", ""))
        ordered = tuple(sorted(names, key=len, reverse=True))
        aliases_by_canonical[name] = ordered
        for alias in names:
            lookup[re.sub(r"\s+", "", alias).lower()] = name
    return aliases_by_canonical, lookup


_CATALOG_MODEL_ALIASES, _CATALOG_ALIAS_LOOKUP = _load_catalog_model_aliases()
_ALL_MODEL_ENTITIES = frozenset(PHONE_MODEL_ENTITIES) | frozenset(_CATALOG_MODEL_ALIASES.keys())

# Fallback for phone models outside the catalog snapshot, e.g. "小米16 Pro" or "Note 16".
_DYNAMIC_MODEL_FALLBACK_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:"
    r"(?:小米|xiaomi)\s*\d{1,2}[a-z]?(?:\s*(?:ultra|pro\s*max|pro|max|plus|t\s*pro|t|fold|flip))*"
    r"|(?:redmi|红米)\s*(?:k\s*\d{2,3}|note\s*\d{1,2}|turbo\s*\d)(?:\s*(?:至尊版|焕新版|pro\s*max|pro\s*\+?|max|ultra|5g))*"
    r")(?:\+)?(?![a-z])"
)


def _canonical_dynamic_model(raw: str) -> str:
    compact = re.sub(r"\s+", " ", str(raw or "").strip())
    key = re.sub(r"\s+", "", compact).lower()
    if key in _CATALOG_ALIAS_LOOKUP:
        return _CATALOG_ALIAS_LOOKUP[key]
    low = compact.lower()
    if low.startswith("xiaomi"):
        rest = compact[6:].lstrip()
        compact = f"小米{rest}"
    elif low.startswith("小米"):
        compact = f"小米{compact[2:].lstrip()}"
    elif low.startswith("redmi"):
        compact = f"REDMI {compact[5:].lstrip()}"
    elif low.startswith("红米"):
        compact = f"REDMI {compact[2:].lstrip()}"
    return compact


def _is_model_entity(name: str) -> bool:
    if name in _ALL_MODEL_ENTITIES:
        return True
    return bool(_DYNAMIC_MODEL_FALLBACK_RE.fullmatch(str(name or "").strip()))


def _dynamic_model_candidates(lowered: str) -> list[tuple[int, int, str]]:
    candidates: list[tuple[int, int, str]] = []
    for canonical, aliases in _CATALOG_MODEL_ALIASES.items():
        for alias in aliases:
            needle = alias.lower()
            start = lowered.find(needle)
            while start != -1:
                candidates.append((start, start + len(needle), canonical))
                start = lowered.find(needle, start + 1)
    for m in _DYNAMIC_MODEL_FALLBACK_RE.finditer(lowered):
        canon = _canonical_dynamic_model(m.group(0))
        candidates.append((m.start(), m.end(), canon))
    return candidates

# Predicates are only attached when the direction is obvious: a phone model
# points to its attribute/component. Generic co-occurrence stays ``related_to``.
ATTRIBUTE_PREDICATES: dict[str, str] = {
    "骁龙8Gen3": "has_chip",
    "天玑9400": "has_chip",
    "天玑8400": "has_chip",
    "处理器": "has_chip",
    "屏幕": "has_screen",
    "相机": "has_camera",
    "莱卡镜头": "has_camera",
    "电池": "has_battery",
    "充电": "charges_with",
    "内存": "has_memory",
    "存储": "has_storage",
    "澎湃OS": "runs",
    "小米云服务": "supports",
    "小米账号": "supports",
    "查找手机": "supports",
    "WiFi": "supports",
    "蓝牙": "supports",
    "以旧换新": "supports",
    "分期免息": "supports",
    "保修": "related_to",
    "退换货": "related_to",
    "发票": "related_to",
    "Care+": "related_to",
}


def normalize_entity(value: str) -> str:
    """Normalize an entity name while preserving the canonical display form.

    Spaces are ignored for matching only. Returning the stripped-lowercase
    value for a known multi-word alias (e.g. ``小米15ultra``) breaks the
    ``subject in entities`` check in ``sync_document_graph`` and silently drops
    every relation involving that entity.
    """
    raw = str(value or "")
    key = re.sub(r"\s+", "", raw).lower()
    for canonical, aliases in ENTITY_ALIASES.items():
        if key == re.sub(r"\s+", "", canonical).lower():
            return canonical
        if key in {re.sub(r"\s+", "", alias).lower() for alias in aliases}:
            return canonical
    if key in _CATALOG_ALIAS_LOOKUP:
        return _CATALOG_ALIAS_LOOKUP[key]
    if _DYNAMIC_MODEL_FALLBACK_RE.fullmatch(str(value or "").strip()):
        return _canonical_dynamic_model(str(value))
    return key


def extract_entities(text: str) -> list[str]:
    """Resolve known aliases with longest non-overlapping spans.

    Longest-first span selection prevents ``小米 15 Ultra`` from also emitting
    the shorter ``小米15`` entity. Results keep their first appearance order,
    which makes relation orientation stable and readable.
    """
    raw = str(text or "")
    lowered = raw.lower()
    if not lowered:
        return []

    candidates: list[tuple[int, int, str]] = []
    for canonical, aliases in ENTITY_ALIASES.items():
        for alias in aliases:
            needle = str(alias or "").lower()
            if not needle:
                continue
            start = lowered.find(needle)
            while start != -1:
                candidates.append((start, start + len(needle), canonical))
                start = lowered.find(needle, start + 1)
    candidates.extend(_dynamic_model_candidates(lowered))

    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected: list[tuple[int, str]] = []
    seen: set[str] = set()
    last_end = -1
    for start, end, canonical in candidates:
        if start < last_end:
            continue
        last_end = max(last_end, end)
        if canonical in seen:
            continue
        seen.add(canonical)
        selected.append((start, canonical))
    selected.sort(key=lambda item: item[0])
    return [canonical for _, canonical in selected]


def entity_id(tenant_id: str, canonical_name: str) -> str:
    """Return a deterministic entity key scoped to one tenant."""
    raw = f"{tenant_id}\0{canonical_name}".encode()
    return "ent-" + hashlib.sha256(raw).hexdigest()[:32]


def relation_id(tenant_id: str, subject: str, predicate: str, object_: str) -> str:
    raw = f"{tenant_id}\0{subject}\0{predicate}\0{object_}".encode()
    return "rel-" + hashlib.sha256(raw).hexdigest()[:32]


def entity_aliases(canonical_name: str) -> list[str]:
    """Return normalized, stable aliases kept with a graph entity."""
    aliases = (
        ENTITY_ALIASES.get(canonical_name)
        or _CATALOG_MODEL_ALIASES.get(canonical_name)
        or (canonical_name,)
    )
    return list(dict.fromkeys([canonical_name, *aliases]))


def build_document_graph_records(
    children: Iterable[Mapping[str, Any]], *, tenant_id: str = "public", doc_id: str = ""
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Extract deterministic graph records from already-created child chunks.

    This is intentionally pure: ingestion tests can verify graph extraction without
    a running PostgreSQL instance.  Only child chunks become evidence, so every
    online graph hit remains traceable to a real retrieval chunk.
    """
    scoped_tenant = str(tenant_id or "public")
    entities: dict[str, dict[str, Any]] = {}
    relations: list[dict[str, Any]] = []
    for child in children:
        text = str(child.get("text") or child.get("content") or "")
        chunk_id = str(child.get("child_id") or child.get("chunk_id") or child.get("id") or "")
        if not text.strip() or not chunk_id:
            continue
        parent_id = str(child.get("parent_id") or "")
        child_doc_id = str(child.get("doc_id") or doc_id or "")
        for name in extract_entities(text):
            entities[name] = {
                "entity_id": entity_id(scoped_tenant, name),
                "tenant_id": scoped_tenant,
                "canonical_name": name,
                "aliases": entity_aliases(name),
            }
        relations.extend(extract_relations(
            text,
            tenant_id=scoped_tenant,
            chunk_id=chunk_id,
            parent_id=parent_id,
            doc_id=child_doc_id,
        ))
    return entities, relations


def sync_document_graph(cur: Any, *, doc_id: str, children: Iterable[Mapping[str, Any]],
                        tenant_id: str = "public") -> dict[str, int]:
    """Replace one document's graph evidence while preserving shared facts.

    ``rag_chunks`` are rebuilt before this function is called.  The child IDs in
    ``children`` therefore refer to the current index, and foreign keys prevent
    graph evidence from ever pointing at deleted or invented content.
    """
    scoped_tenant = str(tenant_id or "public")
    child_rows = list(children)
    entities, relations = build_document_graph_records(
        child_rows, tenant_id=scoped_tenant, doc_id=doc_id)

    # Deleting only the document evidence is safe: a relation can be supported by
    # multiple documents and must survive when another source still cites it.
    cur.execute("DELETE FROM kg_evidence WHERE tenant_id = %s AND doc_id = %s",
                (scoped_tenant, doc_id))

    for entity in entities.values():
        cur.execute(
            """
            INSERT INTO kg_entities (entity_id, tenant_id, entity_type, canonical_name, aliases)
            VALUES (%s, %s, 'concept', %s, %s)
            ON CONFLICT (tenant_id, canonical_name) DO UPDATE SET
                aliases = EXCLUDED.aliases
            """,
            (entity["entity_id"], scoped_tenant, entity["canonical_name"], entity["aliases"]),
        )

    for relation in relations:
        subject = normalize_entity(str(relation["subject"]))
        object_ = normalize_entity(str(relation["object"]))

        # 防御性检查：只入库 entities dict 中存在的实体对，避免外键冲突
        if subject not in entities or object_ not in entities:
            logger.debug(f"Skip relation: {subject} --{relation['predicate']}--> {object_} (entity not in doc entities)")
            continue

        # Use the ACTUAL stored relation_id: ON CONFLICT on (tenant, subject_id,
        # predicate, object_id) may keep a pre-existing relation_id that differs
        # from a freshly hashed one when aliases normalized to the same triple.
        cur.execute(
            """
            INSERT INTO kg_relations
                (relation_id, tenant_id, subject_id, predicate, object_id, confidence)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, subject_id, predicate, object_id) DO UPDATE SET
                confidence = GREATEST(kg_relations.confidence, EXCLUDED.confidence)
            RETURNING relation_id
            """,
            (relation["relation_id"], scoped_tenant,
             entity_id(scoped_tenant, subject), relation["predicate"],
             entity_id(scoped_tenant, object_), relation["confidence"]),
        )
        row = cur.fetchone()
        stored_rid = str(row[0]) if row and row[0] else str(relation["relation_id"])
        cur.execute(
            """
            INSERT INTO kg_evidence
                (tenant_id, relation_id, chunk_id, parent_id, doc_id, quote)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (relation_id, chunk_id) DO UPDATE SET
                tenant_id = EXCLUDED.tenant_id, parent_id = EXCLUDED.parent_id,
                doc_id = EXCLUDED.doc_id, quote = EXCLUDED.quote
            """,
            (scoped_tenant, stored_rid, relation["chunk_id"],
             relation["parent_id"] or None, relation["doc_id"] or doc_id,
             relation["quote"]),
        )

    # Avoid unbounded stale graph records after a KB document is rebuilt or
    # removed.  Relations/entries still referenced by any document are retained.
    cur.execute(
        "DELETE FROM kg_relations r WHERE r.tenant_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM kg_evidence e WHERE e.relation_id = r.relation_id)",
        (scoped_tenant,),
    )
    cur.execute(
        "DELETE FROM kg_entities e WHERE e.tenant_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM kg_relations r "
        "WHERE r.subject_id = e.entity_id OR r.object_id = e.entity_id)",
        (scoped_tenant,),
    )
    return {"entities": len(entities), "relations": len(relations), "evidence": len(relations)}


_SENTENCE_SPLIT_RE = re.compile(r"[\n。！？!?；;]+")
_CLAUSE_SPLIT_RE = re.compile(r"[，,]+")


def _iter_text_segments(text: str) -> Iterable[str]:
    """Split a chunk into table rows or short clauses.

    Table rows are kept intact so a phone model stays connected to its columns.
    Ordinary prose is split at commas/semicolons because distant co-occurrence
    in one long sentence is not evidence of a semantic relation.
    """
    for sentence in _SENTENCE_SPLIT_RE.split(str(text or "")):
        sentence = sentence.strip()
        if not sentence:
            continue
        has_model = any(name in PHONE_MODEL_ENTITIES for name in extract_entities(sentence))
        parts = [sentence] if ("|" in sentence or has_model) else _CLAUSE_SPLIT_RE.split(sentence)
        for part in parts:
            segment = part.strip()
            if segment:
                yield segment


def _segment_pairs(entities: Sequence[str]) -> list[tuple[str, str, str, float]]:
    subjects = [name for name in entities if _is_model_entity(name)]
    others = [name for name in entities if not _is_model_entity(name)]
    pairs: list[tuple[str, str, str, float]] = []
    if subjects:
        # Only model -> attribute/component is asserted with a specific predicate.
        for subject in subjects:
            for obj in others:
                predicate = ATTRIBUTE_PREDICATES.get(obj)
                if predicate:
                    pairs.append((subject, predicate, obj, 0.75))
        return pairs

    # Without a phone model, do not guess directional predicates such as
    # "battery has_*". ``related_to`` is symmetric, so emit one canonical
    # orientation per unordered pair to avoid duplicate reverse edges.
    for index, left in enumerate(entities):
        for right in entities[index + 1:]:
            if left == right:
                continue
            subject, obj = sorted((left, right))
            pairs.append((subject, "related_to", obj, 0.55))
    return pairs


def extract_relations(text: str, *, tenant_id: str = "public", chunk_id: str = "", parent_id: str = "", doc_id: str = "") -> list[dict[str, Any]]:
    """Extract conservative, sentence-local relations from one chunk.

    - A phone model can point to screen/chip/memory/storage/battery/camera/system.
    - Two non-model entities only get ``related_to`` when they co-occur in the
      same sentence or table row.
    - The quote is the exact supporting segment, not the entire chunk.
    """
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    tag_match = re.match(r"^\s*【([^】]+)】", text or "")
    ctx_models: list[str] = []
    if tag_match:
        ctx_models = [
            e for e in extract_entities(tag_match.group(1)) if _is_model_entity(e)
        ]
    for segment in _iter_text_segments(text):
        if tag_match and segment.startswith("【"):
            continue
        entities = extract_entities(segment)
        if ctx_models:
            # Breadcrumb-prefixed chunks are self-contained statements about the
            # model named in 【...】; table rows inside the chunk inherit that model.
            entities = list(dict.fromkeys([*ctx_models, *entities]))
        if len(entities) < 2:
            continue
        for subject, predicate, obj, confidence in _segment_pairs(entities):
            subj_n = normalize_entity(subject)
            obj_n = normalize_entity(obj)
            key = (subj_n, predicate, obj_n)
            if subj_n == obj_n or key in seen:
                continue
            seen.add(key)
            rid = relation_id(tenant_id, subj_n, predicate, obj_n)
            out.append({"relation_id": rid, "tenant_id": tenant_id,
                        "subject": subj_n, "predicate": predicate, "object": obj_n,
                        "chunk_id": chunk_id, "parent_id": parent_id, "doc_id": doc_id,
                        "quote": segment[:800], "confidence": confidence})
    return out


def merge_evidence(base_hits: Sequence[Mapping[str, Any]], graph_hits: Sequence[Mapping[str, Any]], *, limit: int = 8) -> list[dict[str, Any]]:
    """Merge and deduplicate by source chunk, preserving graph provenance.

    Graph expansion is a supplement, not a replacement: direct retrieval hits
    keep their original order and score scale, while graph-only chunks are
    appended after them and can fill the remaining slots.  This avoids mixing
    the graph prior score with rerank/RRF scores from unrelated scales.
    """
    merged: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []

    def _key(hit: Mapping[str, Any]) -> str:
        return str(
            hit.get("id") or hit.get("chunk_id") or hit.get("source")
            or hashlib.sha1(str(hit).encode()).hexdigest()
        )

    for item in base_hits or []:
        hit = dict(item)
        key = _key(hit)
        if key not in merged:
            merged[key] = hit
            ordered.append(hit)

    for item in graph_hits or []:
        hit = dict(item)
        key = _key(hit)
        if key in merged:
            current = merged[key]
            if hit.get("graph_evidence"):
                current["graph_evidence"] = hit["graph_evidence"]
            current["text"] = current.get("text") or hit.get("text") or hit.get("content", "")
            continue
        hit["graph_supplement"] = True
        merged[key] = hit
        ordered.append(hit)

    return ordered[: max(1, int(limit))]


class PostgresKnowledgeGraph:
    """Read-only online graph expansion; unavailable DB cleanly returns []."""
    def expand(self, query: str, *, tenant_id: str = "default", max_hops: int = 2, limit: int = 8) -> list[dict[str, Any]]:
        entities = extract_entities(query)
        if not entities:
            return []
        try:
            from .runtime_db import connection
            with connection() as conn:
                rows = conn.execute(
                    """
                    WITH RECURSIVE seed AS (
                      SELECT entity_id, tenant_id, canonical_name
                      FROM kg_entities
                      WHERE tenant_id IN ('public', %s)
                        AND (canonical_name = ANY(%s) OR aliases && %s)
                    ), walk(entity_id, tenant_id, depth) AS (
                      SELECT entity_id, tenant_id, 0 FROM seed
                      UNION
                      SELECT
                        CASE WHEN r.subject_id = w.entity_id THEN r.object_id ELSE r.subject_id END,
                        w.tenant_id,
                        w.depth + 1
                      FROM walk w
                      JOIN kg_relations r
                        ON r.tenant_id = w.tenant_id
                       AND (r.subject_id = w.entity_id OR r.object_id = w.entity_id)
                      WHERE w.depth < %s
                    )
                    SELECT DISTINCT c.chunk_id AS chunk_id, c.parent_id AS parent_id,
                           c.doc_id AS doc_id, c.title AS title, c.source AS source,
                           c.section AS section, c.content AS content,
                           r.relation_id AS relation_id,
                           se.canonical_name AS subject_name,
                           oe.canonical_name AS object_name,
                           r.predicate AS predicate, e.quote AS quote
                    FROM walk w
                    JOIN kg_entities se
                      ON se.entity_id = w.entity_id
                     AND se.tenant_id = w.tenant_id
                    JOIN kg_relations r
                      ON r.tenant_id = w.tenant_id
                     AND (r.subject_id = w.entity_id OR r.object_id = w.entity_id)
                    JOIN kg_entities oe
                      ON oe.entity_id = CASE WHEN r.subject_id = w.entity_id THEN r.object_id ELSE r.subject_id END
                     AND oe.tenant_id = r.tenant_id
                    JOIN kg_evidence e
                      ON e.relation_id = r.relation_id
                     AND e.tenant_id = r.tenant_id
                    JOIN rag_chunks c
                      ON c.chunk_id = e.chunk_id
                    WHERE (c.tenant_id IS NULL OR c.tenant_id = r.tenant_id)
                      AND (c.tenant_id IS NULL OR c.tenant_id IN ('public', %s))
                    LIMIT %s
                    """,
                    (tenant_id, entities, entities, max(1, min(2, max_hops)), tenant_id, limit),
                ).fetchall()
            return _rows_to_hits(rows)
        except Exception:
            logger.info("Graph-RAG unavailable; using hybrid RAG fallback", exc_info=True)
            return []

    def expand_step(
        self,
        frontier_names: Sequence[str],
        *,
        tenant_id: str = "default",
        limit: int = 40,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Expand ONE hop from the given frontier entity names (supervisor stepping).

        Unlike legacy ``expand`` (a single fixed recursive CTE), this performs a
        bounded single-hop join from ``frontier_names`` and returns only chunks with
        persisted ``kg_evidence`` provenance, preferring fresh content from the
        currently active v2 index.  Also returns neighboring canonical entity names
        for the supervisor's next hop frontier.  Never raises on DB outages.
        """
        names = [str(n).strip() for n in frontier_names if str(n or "").strip()]
        if not names:
            return [], []
        try:
            from .runtime_db import connection
            with connection() as conn:
                rows = conn.execute(
                    """
                    WITH seed AS (
                      SELECT entity_id, tenant_id, canonical_name
                      FROM kg_entities
                      WHERE tenant_id IN ('public', %s)
                        AND (canonical_name = ANY(%s) OR aliases && %s)
                    )
                    SELECT DISTINCT c.chunk_id AS chunk_id,
                           COALESCE(c2.parent_id, c.parent_id) AS parent_id,
                           COALESCE(c2.doc_id, c.doc_id) AS doc_id,
                           COALESCE(c2.title, c.title) AS title,
                           COALESCE(c2.source, c.source) AS source,
                           COALESCE(c2.section, c.section) AS section,
                           COALESCE(c2.content, c.content) AS content,
                           r.relation_id AS relation_id,
                           se.canonical_name AS subject_name,
                           oe.canonical_name AS object_name,
                           r.predicate AS predicate, e.quote AS quote,
                           r.confidence AS confidence
                    FROM seed s
                    JOIN kg_relations r
                      ON r.tenant_id = s.tenant_id
                     AND (r.subject_id = s.entity_id OR r.object_id = s.entity_id)
                    JOIN kg_entities se
                      ON se.entity_id = r.subject_id
                     AND se.tenant_id = r.tenant_id
                    JOIN kg_entities oe
                      ON oe.entity_id = r.object_id
                     AND oe.tenant_id = r.tenant_id
                    JOIN kg_evidence e
                      ON e.relation_id = r.relation_id
                     AND e.tenant_id = r.tenant_id
                    JOIN rag_chunks c
                      ON c.chunk_id = e.chunk_id
                    LEFT JOIN rag_chunks_v2 c2
                      ON c2.chunk_id = e.chunk_id
                     AND c2.index_version = (
                         SELECT index_version FROM rag_index_versions
                         WHERE status = 'active' ORDER BY activated_at DESC LIMIT 1
                     )
                    WHERE (c.tenant_id IS NULL OR c.tenant_id = r.tenant_id)
                      AND (c.tenant_id IS NULL OR c.tenant_id IN ('public', %s))
                    ORDER BY r.confidence DESC, r.relation_id
                    LIMIT %s
                    """,
                    (tenant_id, names, names, tenant_id, max(1, int(limit))),
                ).fetchall()
            hits = _rows_to_hits(rows)
            frontier_set = set(names)
            neighbors: list[str] = []
            for row in rows:
                for key in ("subject_name", "object_name"):
                    value = str(row.get(key) or "").strip()
                    if value and value not in frontier_set and value not in neighbors:
                        neighbors.append(value)
            return hits, neighbors
        except Exception:
            logger.info("Graph-RAG step unavailable", exc_info=True)
            return [], []


def _rows_to_hits(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalize dict rows from ``runtime_db`` into grounded graph RAG hits.

    ``runtime_db.connection`` deliberately uses psycopg's ``dict_row`` factory.
    Keeping this conversion separate makes that contract explicit and prevents a
    database error from being swallowed as a misleading "no graph evidence".
    """
    hits: list[dict[str, Any]] = []
    for row in rows:
        content = str(row.get("content") or "")
        if not content:
            continue
        hits.append({
            "id": row.get("chunk_id"),
            "parent_id": row.get("parent_id"),
            "doc_id": row.get("doc_id"),
            "title": row.get("title") or "",
            "source": row.get("source") or "",
            "section": row.get("section") or "",
            "content": content,
            "text": content,
            # Graph traversal augments, rather than replaces, normal hybrid
            # retrieval.  Its lower prior score prevents it from crowding out
            # directly relevant vector/keyword hits.
            "score": 0.35,
            "graph_evidence": {
                "relation_id": row.get("relation_id"),
                "subject": row.get("subject_name") or "",
                "object": row.get("object_name") or "",
                "predicate": row.get("predicate") or "related_to",
                "quote": row.get("quote") or "",
            },
        })
    return hits


def augment_hits(query: str, base_hits: Sequence[Mapping[str, Any]], *, tenant_id: str = "default", store: Any = None, limit: int = 8) -> list[dict[str, Any]]:
    store = store or PostgresKnowledgeGraph()
    graph_hits = store.expand(query, tenant_id=tenant_id, max_hops=2, limit=limit)
    return merge_evidence(base_hits, graph_hits, limit=limit)
