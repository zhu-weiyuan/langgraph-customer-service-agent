"""Breadcrumb-aware Markdown chunking for clean RAG rebuilds.

Why not plain stream splitting?  Catalog documents use ``## 机型名`` followed by
shared ``### 续航与充电`` sub-headings.  Cutting children at ``###`` alone produces
chunks like "典型容量：10080mAh" with NO phone model name — vector and keyword
retrieval then mix specs across different models.

This chunker:
* keeps Markdown heading boundaries hard;
* tracks the heading stack (breadcrumb) for every section;
* never groups two different H2 scopes (e.g. two phone models) into one parent;
* packs whole lines (especially Markdown table rows) without mid-row cuts;
* prefixes every child with ``【breadcrumb】`` so the model context travels with
  both its embedding text and its stored content.
"""
from __future__ import annotations

import re
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _pack_lines(text: str, max_chars: int) -> list[str]:
    """Pack whole lines into pieces <= max_chars where possible (rows kept intact)."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    pieces: list[str] = []
    current: list[str] = []
    cur_len = 0
    for line in lines:
        add = len(line) + (1 if current else 0)
        if current and cur_len + add > max_chars:
            pieces.append("\n".join(current))
            current = []
            cur_len = 0
        if len(line) > max_chars:
            # A single extremely long line: hard-split at sentence punctuation if possible.
            parts = re.split(r"(?<=[。！？；;])", line)
            buf = ""
            for part in parts:
                if buf and len(buf) + len(part) > max_chars:
                    pieces.append(buf)
                    buf = part
                else:
                    buf += part
            if current:
                current.append(buf)
                cur_len += len(buf) + 1
            else:
                current = [buf]
                cur_len = len(buf)
            continue
        current.append(line)
        cur_len += len(line) + (1 if len(current) > 1 else 0)
    if current:
        pieces.append("\n".join(current))
    return [p for p in pieces if p.strip()]


def chunk_markdown_breadcrumbs(
    text: str,
    *,
    child_size: int = 450,
    parent_size: int = 1500,
    doc_id: str = "doc",
) -> dict[str, Any]:
    """Chunk Markdown into parent/child chunks with breadcrumb context prefixes.

    Returns ``{"parents": {pid: {"parent_id", "text", "start", "section"}},
               "children": [{"child_id", "parent_id", "text", "start", "section", "body"}],
               "parent_map": {pid: parent_text}}``.
    """
    if child_size <= 0 or parent_size <= 0:
        raise ValueError("child_size/parent_size must be positive")
    if parent_size < child_size:
        parent_size = child_size

    stack: list[tuple[int, str]] = []
    sections: list[dict[str, Any]] = []
    cur_lines: list[str] = []
    cur_headings: list[tuple[int, str]] = []
    cur_start = 0
    pos = 0

    def flush_section() -> None:
        body = "\n".join(cur_lines).strip()
        if body:
            sections.append({
                "start": cur_start,
                "headings": list(cur_headings),
                "body": body,
            })

    for line in (text or "").splitlines():
        line_len = len(line) + 1
        m = _HEADING_RE.match(line)
        if m:
            flush_section()
            cur_lines = []
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            cur_headings = list(stack)
            cur_start = pos + line_len
        else:
            cur_lines.append(line)
        pos += line_len
    flush_section()

    if not sections and text and text.strip():
        body = text.strip()
        sections = [{"start": 0, "headings": [], "body": body}]

    def crumb_for(headings: list[tuple[int, str]]) -> str:
        titles = [t for lvl, t in headings if lvl >= 2]
        if not titles:
            h1 = [t for lvl, t in headings if lvl == 1]
            return h1[-1] if h1 else ""
        return " › ".join(titles)

    def top_scope_for(headings: list[tuple[int, str]]) -> str:
        h2 = [t for lvl, t in headings if lvl == 2]
        if h2:
            return h2[0]
        h1 = [t for lvl, t in headings if lvl == 1]
        return h1[-1] if h1 else ""

    # Group consecutive leaf sections by top H2 scope so parents never cross models.
    groups: list[dict[str, Any]] = []
    cur_group: dict[str, Any] | None = None
    for sec in sections:
        scope = top_scope_for(sec["headings"]) or "正文"
        body_len = len(sec["body"])
        if (cur_group is None or cur_group["scope"] != scope
                or (cur_group["body_len"] + body_len > parent_size and cur_group["parts"])):
            cur_group = {"scope": scope, "start": sec["start"], "body_len": 0, "parts": []}
            groups.append(cur_group)
        cur_group["parts"].append(sec)
        cur_group["body_len"] += body_len

    parents: dict[str, dict[str, Any]] = {}
    children: list[dict[str, Any]] = []
    for g_idx, group in enumerate(groups):
        parent_id = f"{doc_id}:p{g_idx}"
        parent_body = "\n\n".join(sec["body"] for sec in group["parts"])
        parent_text = f"【主题：{group['scope']}】\n{parent_body}"
        parents[parent_id] = {
            "parent_id": parent_id,
            "text": parent_text,
            "start": group["start"],
            "section": group["scope"],
        }

        # Split group parts into child pieces while preserving each piece's own breadcrumb.
        child_specs: list[tuple[str, str, int]] = []  # (crumb, body_piece, start)
        for sec in group["parts"]:
            crumb = crumb_for(sec["headings"]) or group["scope"]
            prefix_overhead = len(crumb) + 6
            pieces = _pack_lines(sec["body"], max(child_size - prefix_overhead, 120))
            for p in pieces:
                child_specs.append((crumb, p, sec["start"]))

        # Pack adjacent short pieces sharing the same breadcrumb up to child_size.
        merged_specs: list[tuple[str, str, int]] = []
        for crumb, body_piece, start in child_specs:
            if merged_specs:
                prev_crumb, prev_body, prev_start = merged_specs[-1]
                if prev_crumb == crumb and len(prev_body) + 1 + len(body_piece) <= max(child_size - len(crumb) - 6, 120):
                    merged_specs[-1] = (prev_crumb, prev_body + "\n" + body_piece, prev_start)
                    continue
            merged_specs.append((crumb, body_piece, start))

        for c_idx, (crumb, body_piece, start) in enumerate(merged_specs):
            child_text = f"【{crumb}】\n{body_piece}" if crumb else body_piece
            children.append({
                "child_id": f"{parent_id}:c{c_idx}",
                "parent_id": parent_id,
                "text": child_text,
                "start": start,
                "section": crumb,
                "body": body_piece,
            })

    return {
        "parents": parents,
        "children": children,
        "parent_map": {pid: p["text"] for pid, p in parents.items()},
    }
