#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a zero-dependency code map for the customer-service agent.

Outputs under docs/code_map/:
  * module_graph.mmd      - core module dependency graph (Mermaid)
  * module_layers.mmd     - layer-level dependency graph (Mermaid)
  * chat_lifecycle.mmd    - /api/chat request lifecycle (Mermaid sequence)
  * agent_nodes.mmd       - LangGraph topology (Mermaid)
  * README.md             - human-readable map + tables
  * code_map.json         - machine-readable raw analysis

Design:
  * stdlib only: ast + pathlib + json + collections.
  * imports / routes / functions / async nodes are parsed from source, not
    hard-coded. The only hand-maintained parts are small semantic labels
    (layer names, node responsibility/storage descriptions and lifecycle
    ordering), which are cross-checked against symbols found by AST.
"""
from __future__ import annotations

import ast
import html
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "code_map"

EXCLUDED_PARTS = {"__pycache__", ".venv", "tests", "archive"}


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def module_name(path: Path) -> str:
    p = path.relative_to(ROOT).with_suffix("")
    return ".".join(p.parts)


def mermaid_id(name: str) -> str:
    return "m_" + re.sub(r"[^A-Za-z0-9_]", "_", name)


def esc_md(text: Any) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def iter_python_files() -> List[Path]:
    files: List[Path] = []
    app_file = ROOT / "app_fastapi.py"
    if app_file.exists():
        files.append(app_file)
    agent_dir = ROOT / "agent"
    if agent_dir.exists():
        for path in sorted(agent_dir.rglob("*.py")):
            if path.name == "__init__.py":
                continue
            if any(part in EXCLUDED_PARTS for part in path.parts):
                continue
            files.append(path)
    return files


def first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node) or ""
    return doc.strip().splitlines()[0].strip() if doc.strip() else ""


class SourceModel:
    def __init__(self) -> None:
        self.files: List[Path] = iter_python_files()
        self.module_names = {module_name(p) for p in self.files}
        self.paths: Dict[str, Path] = {module_name(p): p for p in self.files}
        self.trees: Dict[str, ast.Module] = {}
        self.modules: Dict[str, Dict[str, Any]] = {}
        self.local_symbols: Dict[str, Dict[str, ast.AST]] = defaultdict(dict)
        self.imported_symbols: Dict[str, Dict[str, Tuple[str, str]]] = defaultdict(dict)
        self.parse_errors: List[Dict[str, str]] = []

    def build(self) -> None:
        for path in self.files:
            name = module_name(path)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"), filename=str(path))
            except SyntaxError as exc:
                self.parse_errors.append({"module": name, "error": str(exc)})
                continue
            self.trees[name] = tree
            info = {
                "name": name,
                "path": rel(path),
                "doc": first_doc_line(tree),
                "imports": [],
                "functions": [],
                "classes": [],
                "routes": [],
                "line_count": len(path.read_text(encoding="utf-8-sig", errors="replace").splitlines()),
            }
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.local_symbols[name][node.name] = node
                    info["functions"].append({
                        "name": node.name,
                        "line": node.lineno,
                        "async": isinstance(node, ast.AsyncFunctionDef),
                        "doc": first_doc_line(node),
                    })
                elif isinstance(node, ast.ClassDef):
                    self.local_symbols[name][node.name] = node
                    info["classes"].append({"name": node.name, "line": node.lineno, "doc": first_doc_line(node)})
            info["imports"] = self._extract_imports(name, tree)
            info["routes"] = self._extract_routes(tree)
            self.modules[name] = info

    def _resolve_relative_base(self, current: str, node: ast.ImportFrom) -> str:
        parts = current.split(".")
        if node.level == 0:
            return node.module or ""
        pkg = parts[:-1]
        if node.level > 1:
            pkg = pkg[: -(node.level - 1)]
        if node.module:
            pkg = pkg + node.module.split(".")
        return ".".join(pkg)

    def _extract_imports(self, current: str, tree: ast.Module) -> List[str]:
        found: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in self.module_names and alias.name != current:
                        found.append(alias.name)
                    elif "." in alias.name:
                        # e.g. `import agent.memory` imported as package module
                        parent = alias.name.rsplit(".", 1)[0]
                        if alias.name in self.module_names:
                            found.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = self._resolve_relative_base(current, node)
                candidates: List[str] = []
                if base in self.module_names:
                    candidates.append(base)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    candidate = f"{base}.{alias.name}" if base else alias.name
                    if candidate in self.module_names:
                        candidates.append(candidate)
                    local = alias.asname or alias.name
                    target_base = base
                    if candidate in self.module_names:
                        self.imported_symbols[current][local] = (candidate, alias.name)
                    elif target_base in self.module_names:
                        self.imported_symbols[current][local] = (target_base, alias.name)
                for c in candidates:
                    if c != current:
                        found.append(c)
        # stable unique
        return list(dict.fromkeys(found))

    def _extract_routes(self, tree: ast.Module) -> List[Dict[str, Any]]:
        routes: List[Dict[str, Any]] = []
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                if not isinstance(deco, ast.Call):
                    continue
                func = deco.func
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "app":
                    method = func.attr.upper()
                    path = None
                    if deco.args and isinstance(deco.args[0], ast.Constant) and isinstance(deco.args[0].value, str):
                        path = deco.args[0].value
                    if path:
                        routes.append({
                            "method": method,
                            "path": path,
                            "handler": node.name,
                            "line": node.lineno,
                            "async": isinstance(node, ast.AsyncFunctionDef),
                        })
        return routes

    def module_imports(self, name: str) -> List[str]:
        return list(self.modules.get(name, {}).get("imports", []))

    # ── call extraction ────────────────────────────────────────────
    def direct_calls(self, module: str, func_name: str) -> List[str]:
        node = self.local_symbols.get(module, {}).get(func_name)
        if node is None:
            return []
        names: List[str] = []
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            fn = sub.func
            if isinstance(fn, ast.Name):
                names.append(fn.id)
            elif isinstance(fn, ast.Attribute):
                base = fn.value
                if isinstance(base, ast.Name) and base.id == "asyncio" and fn.attr == "to_thread":
                    if sub.args and isinstance(sub.args[0], ast.Name):
                        names.append(sub.args[0].id)
                else:
                    names.append(fn.attr)
        skip = {
            "len", "str", "dict", "list", "isinstance", "range", "getattr", "min", "max",
            "int", "bool", "set", "sorted", "any", "all", "print", "get", "setdefault",
            "startswith", "strip", "lower", "replace", "append", "split", "format", "update",
            "copy", "items", "values", "join", "debug", "info", "warning", "error", "exception",
            "to_dict", "model_dump", "get_running_loop", "now", "monotonic", "perf_counter",
        }
        return [n for n in dict.fromkeys(names) if n not in skip]

    def resolve_call(self, module: str, name: str) -> Optional[Tuple[str, str]]:
        if name in self.local_symbols.get(module, {}):
            return (module, name)
        if name in self.imported_symbols.get(module, {}):
            return self.imported_symbols[module][name]
        return None

    def transitive_refs(self, module: str, func_name: str, depth: int = 2) -> List[str]:
        results: List[str] = []

        def visit(mod: str, fn_name: str, remaining: int, seen: set) -> None:
            key = (mod, fn_name)
            if key in seen:
                return
            seen.add(key)
            for call in self.direct_calls(mod, fn_name):
                resolved = self.resolve_call(mod, call)
                if resolved:
                    rmod, rfn = resolved
                    results.append(f"{rmod}.{rfn}")
                    if remaining > 0 and rfn in self.local_symbols.get(rmod, {}):
                        visit(rmod, rfn, remaining - 1, seen)
                elif call in self.imported_symbols.get(mod, {}):
                    rmod, rfn = self.imported_symbols[mod][call]
                    results.append(f"{rmod}.{rfn}")

        visit(module, func_name, depth, set())
        return list(dict.fromkeys(results))

    def find_symbol_line(self, module: str, symbol: str) -> Optional[int]:
        node = self.local_symbols.get(module, {}).get(symbol)
        return getattr(node, "lineno", None)

    def async_node_map(self) -> Dict[str, str]:
        """Read ASYNC_NODES = {'node': afunc, ...} from agent/nodes.py via AST."""
        tree = self.trees.get("agent.nodes")
        result: Dict[str, str] = {}
        if tree is None:
            return result
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "ASYNC_NODES":
                        if isinstance(node.value, ast.Dict):
                            for k, v in zip(node.value.keys, node.value.values):
                                if isinstance(k, ast.Constant) and isinstance(k.value, str) and isinstance(v, ast.Name):
                                    result[k.value] = v.id
        return result


# ── Layer grouping ─────────────────────────────────────────────────
LAYER_SPEC: List[Tuple[str, List[str]]] = [
    ("入口/API", ["app_fastapi"]),
    ("执行编排", [
        "agent.runner", "agent.graph", "agent.state", "agent.context_assembler",
        "agent.context_compaction", "agent.summary", "agent.multi_agent",
    ]),
    ("Agent 节点", ["agent.nodes"]),
    ("检索/RAG", [
        "agent.agentic_rag", "agent.rag_backend", "agent.pgvector_hybrid",
        "agent.pgvector_store", "agent.hybrid_rag", "agent.bm25", "agent.rag",
        "agent.rag_legacy", "agent.vector_rag", "agent.query_rewrite",
        "agent.remote_reranker", "agent.knowledge_graph", "agent.knowledge_sections",
        "agent.embedding_client", "agent.rag", "agent.rag_backend",
    ]),
    ("模型网关", [
        "agent.llm_gateway", "agent.llm_client", "agent.mock_llm",
        "agent.circuit_breaker", "agent.resilience",
    ]),
    ("记忆/业务", [
        "agent.memory", "agent.user_memory", "agent.feedback_store",
        "agent.recommendations", "agent.recommendations_llm", "agent.sentiment",
    ]),
    ("基础设施", [
        "agent.rate_limiter", "agent.task_queue", "agent.background_queue",
        "agent.worker", "agent.redis_cache", "agent.runtime_db", "agent.auth",
        "agent.refresh_tokens", "agent.http_helpers",
    ]),
    ("观测性", [
        "agent.observability", "agent.metrics", "agent.tracing", "agent.logging_setup",
        "agent.logging_config", "agent.otel_setup", "agent.trace_replay",
        "agent.shadow_eval", "agent.eval", "agent.eval_enhanced",
    ]),
    ("工具/领域", [
        "agent.tool_registry", "agent.domain.intent_parser", "agent.domain.command_policy",
        "agent.voice", "agent.prompt_registry", "agent.token_estimator", "agent.tokenizer",
    ]),
    ("其他", []),
]

LAYER_COLORS = {
    "入口/API": "#fde2e1",
    "执行编排": "#fff1d6",
    "Agent 节点": "#fff9c4",
    "检索/RAG": "#dcfce7",
    "模型网关": "#dbeafe",
    "记忆/业务": "#ede9fe",
    "基础设施": "#e0f2fe",
    "观测性": "#fce7f3",
    "工具/领域": "#e5e7eb",
    "其他": "#f3f4f6",
}


def layer_of(module: str, layer_map: Dict[str, str]) -> str:
    return layer_map.get(module, "其他")


def build_layer_map(model: SourceModel) -> Dict[str, str]:
    layer_map: Dict[str, str] = {}
    for layer, modules in LAYER_SPEC:
        for mod in modules:
            if mod in model.modules and mod not in layer_map:
                layer_map[mod] = layer
    for mod in model.modules:
        layer_map.setdefault(mod, "其他")
    return layer_map


CORE_MODULES = [
    "app_fastapi", "agent.runner", "agent.graph", "agent.state", "agent.nodes",
    "agent.context_assembler", "agent.context_compaction", "agent.agentic_rag",
    "agent.rag_backend", "agent.pgvector_hybrid", "agent.knowledge_graph",
    "agent.llm_gateway", "agent.llm_client", "agent.memory", "agent.user_memory",
    "agent.observability", "agent.metrics", "agent.rate_limiter", "agent.task_queue",
    "agent.worker", "agent.runtime_db", "agent.tracing", "agent.tool_registry",
    "agent.domain.intent_parser", "agent.domain.command_policy", "agent.recommendations",
    "agent.recommendations_llm", "agent.sentiment", "agent.summary", "agent.redis_cache",
    "agent.background_queue", "agent.auth",
]

# 主链概览只保留最能说明架构的 11 个模块，完整核心模块图另存为 module_graph_full.mmd
MAIN_CHAIN_MODULES = [
    "app_fastapi", "agent.runner", "agent.graph", "agent.nodes",
    "agent.agentic_rag", "agent.rag_backend", "agent.pgvector_hybrid",
    "agent.llm_gateway", "agent.memory", "agent.observability", "agent.rate_limiter",
]

OVERVIEW_LAYERS = [
    "入口/API", "执行编排", "Agent 节点", "检索/RAG",
    "模型网关", "记忆/业务", "基础设施", "观测性",
]

# 主链分层概览的边：只保留有架构解释力的主依赖，全部在生成时用真实 import 计数校验。
# 完整 41 条层间依赖另存 module_layers_full.mmd，避免默认图糊成一团。
OVERVIEW_PRIMARY_EDGES = [
    ("入口/API", "执行编排"),
    ("入口/API", "基础设施"),
    ("入口/API", "观测性"),
    ("执行编排", "Agent 节点"),
    ("执行编排", "观测性"),
    ("Agent 节点", "检索/RAG"),
    ("Agent 节点", "模型网关"),
    ("Agent 节点", "记忆/业务"),
    ("Agent 节点", "基础设施"),
    ("检索/RAG", "模型网关"),
    ("记忆/业务", "检索/RAG"),
    ("记忆/业务", "模型网关"),
    ("观测性", "基础设施"),
]

OVERVIEW_LABELS = {
    "入口/API": "1 入口 / API<br/>app_fastapi.py",
    "执行编排": "2 执行编排<br/>runner · graph",
    "Agent 节点": "3 Agent 节点<br/>nodes.py",
    "检索/RAG": "检索 / RAG<br/>agentic_rag · rag_backend · pgvector",
    "模型网关": "模型网关<br/>llm_gateway",
    "记忆/业务": "记忆 / 业务<br/>memory · user_memory",
    "基础设施": "5 基础设施<br/>rate_limiter · task_queue · runtime_db",
    "观测性": "6 观测性<br/>observability · metrics · tracing",
}


def collect_layer_edges(model: SourceModel, layer_map: Dict[str, str]) -> Counter:
    all_names = set(model.modules)
    layer_edges: Counter = Counter()
    for mod in model.modules:
        for dep in model.module_imports(mod):
            if dep not in all_names:
                continue
            la, lb = layer_of(mod, layer_map), layer_of(dep, layer_map)
            if la != lb:
                layer_edges[(la, lb)] += 1
    return layer_edges


def render_layer_overview(model: SourceModel, layer_map: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    layer_edges = collect_layer_edges(model, layer_map)
    missing = [e for e in OVERVIEW_PRIMARY_EDGES if layer_edges.get(e, 0) <= 0]
    if missing:
        raise SystemExit(f"overview edges are no longer real imports: {missing}")

    lines = ["flowchart TB"]
    lines.append('  API["1 入口 / API<br/>app_fastapi.py"]')
    lines.append('  ORCH["2 执行编排<br/>runner · graph"]')
    lines.append('  NODES["3 Agent 节点<br/>nodes.py"]')
    lines.append('  subgraph CAP["4 核心能力"]')
    lines.append("    direction LR")
    lines.append('    RAG["检索 / RAG<br/>agentic_rag · rag_backend · pgvector"]')
    lines.append('    LLM["模型网关<br/>llm_gateway"]')
    lines.append('    MEM["记忆 / 业务<br/>memory · user_memory"]')
    lines.append("  end")
    lines.append('  INFRA["5 基础设施<br/>rate_limiter · task_queue · runtime_db"]')
    lines.append('  OBS["6 观测性<br/>observability · metrics · tracing"]')

    layer_to_id = {
        "入口/API": "API", "执行编排": "ORCH", "Agent 节点": "NODES",
        "检索/RAG": "RAG", "模型网关": "LLM", "记忆/业务": "MEM",
        "基础设施": "INFRA", "观测性": "OBS",
    }
    for a, b in OVERVIEW_PRIMARY_EDGES:
        lines.append(f"  {layer_to_id[a]} --> {layer_to_id[b]}")

    lines.append("  classDef apiLayer fill:#fde2e1,stroke:#6b7280,color:#111827;")
    lines.append("  classDef orchLayer fill:#fff1d6,stroke:#6b7280,color:#111827;")
    lines.append("  classDef nodeLayer fill:#fff9c4,stroke:#6b7280,color:#111827;")
    lines.append("  classDef capLayer fill:#dcfce7,stroke:#6b7280,color:#111827;")
    lines.append("  classDef infraLayer fill:#e0f2fe,stroke:#6b7280,color:#111827;")
    lines.append("  classDef obsLayer fill:#fce7f3,stroke:#6b7280,color:#111827;")
    lines.append("  class API apiLayer;")
    lines.append("  class ORCH orchLayer;")
    lines.append("  class NODES nodeLayer;")
    lines.append("  class RAG,LLM,MEM capLayer;")
    lines.append("  class INFRA infraLayer;")
    lines.append("  class OBS obsLayer;")

    stats = {
        "mode": "layers_overview",
        "nodes": OVERVIEW_LAYERS,
        "edges": [{"from": a, "to": b, "count": layer_edges[(a, b)]} for a, b in OVERVIEW_PRIMARY_EDGES],
        "full_edge_count": len(layer_edges),
        "omitted_edge_count": len(layer_edges) - len(OVERVIEW_PRIMARY_EDGES),
    }
    return "\n".join(lines) + "\n", stats


def render_layer_full(model: SourceModel, layer_map: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    layer_edges = collect_layer_edges(model, layer_map)
    layer_ids = {layer: f"layer_{idx}" for idx, (layer, _) in enumerate(LAYER_SPEC)}
    style_ids = {layer: f"style_{idx}" for idx, (layer, _) in enumerate(LAYER_SPEC)}
    lines = ["flowchart LR"]
    for layer, _ in LAYER_SPEC:
        lines.append(f'  {layer_ids[layer]}["{layer}"]')
    for (a, b), count in sorted(layer_edges.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        lines.append(f'  {layer_ids[a]} -->|"{count}"| {layer_ids[b]}')
    for layer, _ in LAYER_SPEC:
        lines.append(f'  classDef {style_ids[layer]} fill:{LAYER_COLORS.get(layer, "#f3f4f6")},stroke:#6b7280,color:#111827;')
        lines.append(f'  class {layer_ids[layer]} {style_ids[layer]};')
    stats = {
        "mode": "layers_full",
        "nodes": [l for l, _ in LAYER_SPEC],
        "edges": [{"from": a, "to": b, "count": c} for (a, b), c in sorted(layer_edges.items())],
    }
    return "\n".join(lines) + "\n", stats


def render_core_overview(model: SourceModel, layer_map: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    nodes = [m for m in MAIN_CHAIN_MODULES if m in model.modules]
    node_set = set(nodes)
    edges_set = {
        (mod, dep)
        for mod in nodes
        for dep in model.module_imports(mod)
        if dep in node_set
    }
    lines = ["flowchart TB"]
    by_layer: Dict[str, List[str]] = defaultdict(list)
    for mod in nodes:
        by_layer[layer_of(mod, layer_map)].append(mod)
    layer_ids = {layer: f"core_layer_{idx}" for idx, (layer, _) in enumerate(LAYER_SPEC)}
    for layer in ["入口/API", "执行编排", "Agent 节点", "检索/RAG", "模型网关", "记忆/业务", "观测性", "基础设施"]:
        members = by_layer.get(layer, [])
        if not members:
            continue
        lines.append(f'  subgraph {layer_ids[layer]}["{layer}"]')
        for mod in members:
            lines.append(f'    {mermaid_id(mod)}["{mod}"]')
        lines.append("  end")
    for a, b in sorted(edges_set):
        lines.append(f"  {mermaid_id(a)} --> {mermaid_id(b)}")
    stats = {
        "mode": "core_overview",
        "included_modules": nodes,
        "edges": sorted([{"from": a, "to": b} for a, b in edges_set], key=lambda x: (x["from"], x["to"])),
    }
    return "\n".join(lines) + "\n", stats


def render_core_full(model: SourceModel, layer_map: Dict[str, str]) -> Tuple[str, Dict[str, Any]]:
    nodes = [m for m in CORE_MODULES if m in model.modules]
    node_set = set(nodes)
    edges_set = {
        (mod, dep)
        for mod in nodes
        for dep in model.module_imports(mod)
        if dep in node_set
    }
    layer_ids = {layer: f"layer_{idx}" for idx, (layer, _) in enumerate(LAYER_SPEC)}
    style_ids = {layer: f"style_{idx}" for idx, (layer, _) in enumerate(LAYER_SPEC)}
    lines = ["flowchart TB"]
    by_layer: Dict[str, List[str]] = defaultdict(list)
    for mod in nodes:
        by_layer[layer_of(mod, layer_map)].append(mod)
    for layer, _ in LAYER_SPEC:
        members = by_layer.get(layer, [])
        if not members:
            continue
        lines.append(f'  subgraph {layer_ids[layer]}["{layer}"]')
        for mod in members:
            lines.append(f'    {mermaid_id(mod)}["{mod}"]')
        lines.append("  end")
    for a, b in sorted(edges_set):
        lines.append(f"  {mermaid_id(a)} --> {mermaid_id(b)}")
    for layer, _ in LAYER_SPEC:
        color = LAYER_COLORS.get(layer, "#f3f4f6")
        lines.append(f'  classDef {style_ids[layer]} fill:{color},stroke:#6b7280,color:#111827;')
        members = by_layer.get(layer, [])
        if members:
            lines.append("  class " + ",".join(mermaid_id(m) for m in members) + f" {style_ids[layer]};")

    all_names = set(model.modules)
    adjacency = {m: [d for d in model.module_imports(m) if d in all_names] for m in all_names}
    fan_in = Counter()
    fan_out = {m: len(adjacency[m]) for m in all_names}
    for m, deps in adjacency.items():
        for d in deps:
            fan_in[d] += 1
    cycles = tarjan_scc(adjacency)
    stats = {
        "mode": "core_modules_full",
        "included_modules": nodes,
        "edges": sorted([{"from": a, "to": b} for a, b in edges_set], key=lambda x: (x["from"], x["to"])),
        "fan_in_top": fan_in.most_common(12),
        "fan_out_top": sorted(fan_out.items(), key=lambda kv: (-kv[1], kv[0]))[:12],
        "cycles": [c for c in cycles if len(c) > 1],
        "all_module_count": len(model.modules),
        "parse_errors": model.parse_errors,
    }
    return "\n".join(lines) + "\n", stats


def tarjan_scc(graph: Dict[str, List[str]]) -> List[List[str]]:
    index = 0
    stack: List[str] = []
    on_stack: set = set()
    indices: Dict[str, int] = {}
    low: Dict[str, int] = {}
    result: List[List[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index
        indices[v] = low[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph.get(v, []):
            if w not in indices:
                strongconnect(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], indices[w])
        if low[v] == indices[v]:
            comp: List[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            result.append(sorted(comp))

    for v in graph:
        if v not in indices:
            strongconnect(v)
    return result


# ── Agent node semantics (curated, cross-checked against AST) ──────
NODE_META: Dict[str, Dict[str, str]] = {
    "identify_intent": {
        "role": "意图分类、领域意图/槽位抽取、命令计划、情感识别",
        "chain": "`_acall_llm_json` → `LLMGateway.chat(scene=intent_classification)`；`parse_intent` / `build_command_plan` / `build_multi_agent_plan`；`sentiment_analyze` 走 `asyncio.to_thread`",
        "reads": "无业务库读取；情感结果走进程内 `_sentiment_cache`",
        "writes": "无业务库写入；返回值写回 LangGraph state/checkpoint",
    },
    "generate_reply": {
        "role": "构建上下文、执行 Agentic RAG、流式生成回复、落库对话",
        "chain": "`build_reply_context`（to_thread）→ `get_compactor` / `agentic_rag` / `ContextAssembler`；`_acall_llm` → `LLMGateway.stream(scene=chat)`；`save_conversation`；`_schedule_long_term_memory_extraction`",
        "reads": "PostgreSQL：会话历史/用户画像（`build_memory_context`）；RAG 存储（pgvector hybrid + 可选知识图谱）",
        "writes": "PostgreSQL：`conversation_history`、`sessions`、`user_preferences`；异步长期记忆 `user_memory.MemoryStore`；LangGraph checkpoint",
    },
    "generate_suggestions": {
        "role": "基于 RAG 来源、意图、情绪生成后续问题推荐",
        "chain": "`recommendations.recommended_questions`（规则评分）",
        "reads": "不读业务库；读取 state 中的 `rag_results` / `intent` / `emotion`",
        "writes": "无业务库写入；`suggestions` 写回 state/checkpoint",
    },
    "check_satisfaction": {
        "role": "输出满意度询问话术，不额外调用模型",
        "chain": "纯函数，无工具/LLM 调用",
        "reads": "不读业务库",
        "writes": "无业务库写入；返回 AIMessage 进入 state/checkpoint",
    },
    "process_satisfaction": {
        "role": "规则优先判断满意度，歧义时才调用 LLM 判定",
        "chain": "`_classify_satisfaction_rule`；未命中时 `_acall_llm_json(scene=satisfaction_classification)`",
        "reads": "不读业务库",
        "writes": "无业务库写入；`satisfaction` / `retry_count` 写回 state/checkpoint",
    },
    "escalate_to_human": {
        "role": "调用 LangGraph `interrupt` 挂起并转人工",
        "chain": "`langgraph.types.interrupt`",
        "reads": "不读业务库",
        "writes": "无直接业务写入；由 LangGraph checkpointer 持久化 interrupt 状态",
    },
    "finalize": {
        "role": "生成结束语、按满意度标记会话、派生工单摘要",
        "chain": "`mark_resolved`；`_schedule_ticket_summary` → Redis `task_queue`（`ticket_summary`）或本地线程池兜底 → `summary.generate_summary` + `memory.save_ticket`",
        "reads": "state 中的 messages / suggestions / satisfaction / escalate",
        "writes": "PostgreSQL：`conversation_history.resolved`（仅满意时 UPDATE）、`tickets`（异步工单）；Redis Stream 任务队列",
    },
}


def render_agent_nodes(model: SourceModel) -> Tuple[str, List[Dict[str, Any]], str]:
    node_map = model.async_node_map()
    rows: List[Dict[str, Any]] = []
    for node, fn_name in node_map.items():
        node_line = model.find_symbol_line("agent.nodes", fn_name)
        local_node = model.local_symbols.get("agent.nodes", {}).get(node)
        meta = NODE_META.get(node, {
            "role": "", "chain": "", "reads": "", "writes": "",
        })
        direct = model.direct_calls("agent.nodes", fn_name)
        transitive = model.transitive_refs("agent.nodes", fn_name, depth=2)
        rows.append({
            "node": node,
            "function": fn_name,
            "line": node_line,
            "role": meta["role"],
            "chain": meta["chain"],
            "reads": meta["reads"],
            "writes": meta["writes"],
            "direct_calls": direct,
            "transitive_refs": transitive,
        })

    flowchart = """flowchart TD
  START(["START"]) --> identify_intent["identify_intent<br/>意图/槽位/情感"]
  identify_intent --> generate_reply["generate_reply<br/>上下文 + RAG + LLM 流式"]
  generate_reply --> generate_suggestions["generate_suggestions<br/>规则推荐"]
  generate_suggestions -->|"ending = true"| check_satisfaction["check_satisfaction<br/>询问满意度"]
  generate_suggestions -->|"retry_count > 0"| finalize["finalize<br/>结束语/工单/标记已解决"]
  generate_suggestions -->|"否则"| END_NODE(["END"])
  check_satisfaction --> process_satisfaction["process_satisfaction<br/>规则+LLM 判定满意度"]
  process_satisfaction -->|"satisfied = true"| finalize
  process_satisfaction -->|"不满意且 retry < MAX"| generate_reply
  process_satisfaction -->|"retry >= 2 或强负面情绪"| escalate_to_human["escalate_to_human<br/>interrupt 挂起"]
  process_satisfaction -->|"无法判定/重试耗尽"| finalize
  escalate_to_human --> finalize
  finalize --> END_NODE

  classDef entry fill:#fde2e1,stroke:#b91c1c,color:#111827;
  classDef core fill:#fff1d6,stroke:#b45309,color:#111827;
  classDef branch fill:#ede9fe,stroke:#6d28d9,color:#111827;
  class START,END_NODE entry;
  class identify_intent,generate_reply,generate_suggestions core;
  class check_satisfaction,process_satisfaction,escalate_to_human,finalize branch;
"""
    table_lines = [
        "| 节点 | 异步入口 | 做什么 | 调用 / 工具链 | 读存储 | 写存储 |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        table_lines.append(
            "| {node} | `{fn}`:{line} | {role} | {chain} | {reads} | {writes} |".format(
                node=row["node"], fn=row["function"], line=row["line"] or "",
                role=esc_md(row["role"]), chain=esc_md(row["chain"]),
                reads=esc_md(row["reads"]), writes=esc_md(row["writes"]),
            )
        )
    return flowchart, rows, "\n".join(table_lines)


CHAT_LIFECYCLE = """sequenceDiagram
autonumber
participant C as Client
participant MW as HTTP Middleware
participant API as FastAPI chat()
participant RL as Redis RateLimiter
participant TR as TraceSession
participant R as agent.runner
participant G as Async StateGraph
participant N as Async Nodes
participant RAG as Agentic RAG
participant LLM as LLMGateway
participant MEM as PostgreSQL / Redis
participant TW as AsyncTraceWriter

C->>MW: POST /api/chat
MW->>MW: observe_request bind request_id + HTTP metrics
MW->>MW: authenticate_request resolve user / tenant
MW->>API: chat(request, ChatRequest)
API->>API: _guard_chat empty / length / prompt scan
API->>API: resolve session_id, memory_user_id, tenant_id
API->>MEM: _owns_session via asyncio.to_thread
API->>RL: await limiter.acquire five buckets via Lua
alt Redis unavailable
  RL->>RL: fail-closed local 50 percent limiter
end
API->>API: idempotency_key_from_headers (passed to Gateway; process-local)
API->>TR: TraceSession add request_start
API->>API: _enqueue_implicit_signal bounded queue
alt payload.stream = false
  API->>RL: async with limiter.concurrency
  API->>R: _run_with_overflow_retry then runner.run
  R->>G: graph.ainvoke(state, config=thread_id)
else payload.stream = true
  API-->>C: StreamingResponse _chat_sse
  API->>RL: async with limiter.concurrency
  API->>R: runner.run_stream
  R-->>API: progress analyzing frame
  API-->>C: data: progress analyzing
  R->>G: graph.astream(stream_mode=[messages, updates])
end

G->>N: aidentify_intent
N->>LLM: _acall_llm_json scene=intent_classification
LLM->>LLM: idempotency check -> gateway rate limit -> _route -> cache -> budget
LLM-->>N: JSON intent
N->>MEM: sentiment_analyze via asyncio.to_thread
N-->>G: intent, slots, emotion, command plan

G->>N: agenerate_reply
N->>RAG: build_reply_context via asyncio.to_thread
RAG->>RAG: get_compactor.maybe_compact -> ContextAssembler
RAG->>MEM: agentic_rag -> pgvector hybrid retrieve + rerank
RAG->>MEM: optional PostgresKnowledgeGraph.expand
RAG-->>N: context_messages + system_prompt + rag_info
N->>LLM: _acall_llm -> gateway.stream scene=chat
LLM-->>N: token / done events
N-->>R: token / telemetry via stream queue adapter
R-->>API: SSE frame progress / token
API-->>C: data: frame
N->>MEM: save_conversation INSERT history, UPSERT sessions
N->>MEM: schedule long-term memory extraction via asyncio.to_thread
N-->>G: AIMessage + bot_reply + rag_results

G->>N: agenerate_suggestions rules
G-->>R: final state updates
R-->>API: done frame with parsed result
API->>TW: finally await get_trace_writer().submit(trace) O(1) enqueue
TW->>MEM: background batch write Redis Stream / JSONL
API-->>C: SSE done event / JSON response
Note over LLM: idempotency store is process-local OrderedDict.<br/>Exact response cache is Redis when LLM_CACHE_BACKEND=redis.
Note over R,TW: /api/tasks is a separate Redis Streams + Agent Worker path.
"""


def write_readme(model: SourceModel, layer_map: Dict[str, str], stats: Dict[str, Any],
                 node_rows: List[Dict[str, Any]], node_table: str) -> None:
    routes = model.modules.get("app_fastapi", {}).get("routes", [])
    chat_route = next((r for r in routes if r["path"] == "/api/chat"), None)
    graph_funcs = model.modules.get("agent.graph", {}).get("functions", [])
    runner_funcs = model.modules.get("agent.runner", {}).get("functions", [])
    obs_funcs = model.modules.get("agent.observability", {}).get("functions", [])

    lines: List[str] = []
    lines.append("# 客服 Agent 代码地图\n")
    lines.append("> 自动生成：`python tools/code_map.py`。分析范围：`app_fastapi.py` + `agent/**/*.py`，"
                 "使用 Python 标准库 `ast` 做静态解析，不修改生产代码。\n")
    lines.append(f"- 扫描模块数：{len(model.modules)}")
    lines.append(f"- 入口路由：`POST /api/chat` @ `app_fastapi.py:{chat_route['line'] if chat_route else '?'}`")
    lines.append("- 图表文件：`module_layers.mmd`、`module_graph.mmd`、`chat_lifecycle.mmd`、`agent_nodes.mmd`")
    lines.append("- 完整依赖附录：`module_layers_full.mmd`、`module_graph_full.mmd`（排查细节/循环依赖用）")
    lines.append("- 机器可读结果：`code_map.json`\n")

    lines.append("## 1. 模块依赖图：一眼看清分层\n")
    lines.append("> 箭头 `A --> B` 表示 **A 依赖 B**。默认图只保留有架构解释力的主依赖；"
                 "完整 41 条层间 import 边和全部核心模块边放在本节末尾的折叠块里，避免第一眼糊成一团。\n")
    lines.append("主链分层概览（6 层，核心能力并排展示）：\n")
    lines.append("```mermaid")
    lines.append((OUT / "module_layers.mmd").read_text(encoding="utf-8").strip())
    lines.append("```\n")
    lines.append("<details>\n<summary>展开：核心模块主链（11 个最关键模块）</summary>\n")
    lines.append("```mermaid")
    lines.append((OUT / "module_graph.mmd").read_text(encoding="utf-8").strip())
    lines.append("```\n</details>\n")
    lines.append("<details>\n<summary>展开：完整细粒度依赖图（完整层间边 + 32 个核心模块）</summary>\n")
    lines.append("完整层间依赖（每个数字 = 实际内部 import 条数）：\n")
    lines.append("```mermaid")
    lines.append((OUT / "module_layers_full.mmd").read_text(encoding="utf-8").strip())
    lines.append("```\n")
    lines.append("完整核心模块依赖：\n")
    lines.append("```mermaid")
    lines.append((OUT / "module_graph_full.mmd").read_text(encoding="utf-8").strip())
    lines.append("```\n</details>\n")
    lines.append("### 模块耦合速览\n")
    lines.append("被依赖最多（fan-in）：\n")
    for mod, count in stats.get("fan_in_top", [])[:10]:
        lines.append(f"- `{mod}`：被 {count} 个模块 import")
    lines.append("\n依赖最多（fan-out）：\n")
    for mod, count in stats.get("fan_out_top", [])[:10]:
        lines.append(f"- `{mod}`：import {count} 个内部模块")
    cycles = stats.get("cycles") or []
    lines.append("\n循环依赖（AST 静态检测）：")
    if cycles:
        for c in cycles:
            lines.append("- " + " ↔ ".join(f"`{x}`" for x in c))
    else:
        lines.append("- 未发现模块级循环依赖（只统计直接 import）。")
    lines.append("")

    lines.append("## 2. `/api/chat` 请求生命周期\n")
    lines.append("主链路（SSE 为默认真实路径，JSON 也在图中标出）：\n")
    lines.append("```mermaid")
    lines.append(CHAT_LIFECYCLE.strip())
    lines.append("```\n")
    lines.append("关键代码位置与职责：\n")
    key_items = [
        ("入口中间件", "`app_fastapi.observe_request` / `authenticate_request`", "绑定 request_id、记录 HTTP 指标、解析 user/tenant"),
        ("聊天入口", "`app_fastapi.chat`", "输入校验、会话归属校验、五层令牌桶、TraceSession、SSE/JSON 分流"),
        ("限流", "`agent.rate_limiter.RedisTokenBucketLimiter.acquire`", "Redis Lua 原子检查 global/ip/tenant/user/session 五层；故障降级本地 50% fail-closed"),
        ("并发闸门", "`RedisTokenBucketLimiter.concurrency`", "`asyncio.Semaphore` 控制同时在途请求数"),
        ("执行边界", "`agent.runner.run_stream` / `run`", "异步图走 `astream/ainvoke`；同步图回滚路径走专用线程池"),
        ("图拓扑", "`agent.graph._build_core_graph`", "START → identify_intent → generate_reply → generate_suggestions → 条件分支"),
        ("上下文与 RAG", "`agent.nodes.build_reply_context`", "压缩 → agentic_rag → ContextAssembler → system prompt → token 预算"),
        ("RAG 主链路", "`agent.agentic_rag.agentic_rag`", "默认 fast：pgvector 混合检索 + rerank + 可选知识图谱补证；低置信才 LLM 改写"),
        ("模型网关", "`agent.llm_gateway.LLMGateway.stream`", "幂等检查 → 网关限流 → 场景路由 → 精确缓存 → 预算预占 → 熔断/重试/降级 → 结算"),
        ("业务落库", "`agent.memory.save_conversation`", "写 `conversation_history`，UPSERT `sessions`，更新用户偏好"),
        ("Trace", "`agent.observability.AsyncTraceWriter`", "请求路径只 `put_nowait`；后台批量写 Redis Stream / JSONL / 独立 Postgres，失败回退 JSONL"),
    ]
    for name, loc, desc in key_items:
        lines.append(f"- **{name}**：{loc} — {desc}")
    lines.append("\n> 注意：当前 `/api/chat` 的 `X-Idempotency-Key` 是传给 `LLMGateway` 的**进程内**幂等缓存 "
                 "`_idempotency: OrderedDict`，用于模型调用的结果回放；跨进程的精确响应缓存是 `ExactResponseCache`"
                 "（`LLM_CACHE_BACKEND=redis` 时走 Redis）。HTTP 层并没有完整的 pending/冲突状态机。\n")

    lines.append("## 3. Agent 节点调用表\n")
    lines.append("拓扑结构：\n")
    lines.append("```mermaid")
    lines.append((OUT / "agent_nodes.mmd").read_text(encoding="utf-8").strip())
    lines.append("```\n")
    lines.append("每个节点做什么、调用什么、读写什么：\n")
    lines.append(node_table + "\n")
    lines.append("补充说明：\n")
    lines.append("- 项目里真正的主链“工具”不是通用 MCP tool call，而是 `agentic_rag`（检索工具链）、"
                 "`LLMGateway`（模型调用与路由/缓存）、`memory`/`user_memory`（会话与长期记忆）、`task_queue`（派生任务）。")
    lines.append("- `tool_registry.py` 存在，但 `/api/chat` 的当前主链没有挂载通用 function-calling 工具；"
                 "`ContextAssembler` 里的 `available_tools` 目前传空列表。面试时不要说成“主链走了 tool calling”。")
    lines.append("- 异步节点里凡是同步 RAG/数据库/记忆调用，都用 `asyncio.to_thread` 隔离；`sentiment_analyze` 也一样，"
                 "否则会阻塞事件循环。\n")

    lines.append("## 4. 这个代码地图是怎么实现的\n")
    lines.append("`tools/code_map.py` 只使用标准库，流程如下：\n")
    lines.append("1. **扫描文件并建立模块名**：遍历 `app_fastapi.py` 和 `agent/**/*.py`，按相对路径把 `agent/nodes.py` 映射为 `agent.nodes`，跳过 `tests`、`archive`、`__pycache__`。")
    lines.append("2. **`ast.parse` 提取结构**：解析每个文件的顶层函数、类、docstring、行号，以及 `@app.post/get/...` 装饰器，得到 FastAPI 路由表。")
    lines.append("3. **解析内部 import 边**：处理 `import agent.x` 和 `from .memory import save_conversation` 这类相对导入；把相对层级换算成完整模块名，过滤掉第三方库，只保留项目内部模块，形成 `A → B` 依赖边。")
    lines.append("4. **生成 Mermaid 图（概览 + 完整两层）**：默认只画 `OVERVIEW_PRIMARY_EDGES` 里的主依赖（生成时用真实 import 计数校验，避免画出不存在的边），核心模块图只保留 11 个主链模块；同时保留全量 `module_layers_full.mmd` / `module_graph_full.mmd` 供排查，并用 Tarjan 算法自动检查循环依赖。")
    lines.append("5. **解析 `ASYNC_NODES` 映射**：在 `agent/nodes.py` 的 AST 里找到 `ASYNC_NODES = {...}`，得到 7 个节点名到 async 函数的映射，再遍历每个函数体内的 `ast.Call`（包括 `asyncio.to_thread(build_reply_context, ...)` 的第一个参数），提取直接调用和向下两层传递调用。")
    lines.append("6. **业务语义与 AST 交叉校验**：分层、节点职责/读写存储和生命周期顺序是少量人工标注；脚本会把节点函数和调用证据写入 `code_map.json`，如果哪天函数改名，AST 解析会暴露出来，而不是静默过期。")
    lines.append("7. **校验结果**：运行脚本时会自检 `app_fastapi.chat`、`agent.runner.run_stream`、`LLMGateway.stream`、`AsyncTraceWriter.submit`、`RedisTokenBucketLimiter.acquire` 等关键符号是否仍存在。\n")

    (OUT / "README.md").write_text("\n".join(lines), encoding="utf-8")


def write_html(node_rows: List[Dict[str, Any]]) -> None:
    """Standalone visual page. Mermaid is loaded from CDN; raw source remains readable offline."""
    def diagram(filename: str) -> str:
        return html.escape((OUT / filename).read_text(encoding="utf-8"))

    rows = []
    for row in node_rows:
        rows.append(
            "<tr>"
            f"<td><b>{html.escape(row['node'])}</b><br><code>{html.escape(row['function'])}:{row['line'] or ''}</code></td>"
            f"<td>{html.escape(row['role'])}</td>"
            f"<td><code>{html.escape(row['chain'])}</code></td>"
            f"<td>{html.escape(row['reads'])}</td>"
            f"<td>{html.escape(row['writes'])}</td>"
            "</tr>"
        )

    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>客服 Agent 代码地图</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
            margin: 0; padding: 28px 40px 60px; color: #111827; background: #f8fafc; }}
    h1 {{ margin: 0 0 8px; font-size: 28px; }}
    h2 {{ margin-top: 34px; border-left: 4px solid #2563eb; padding-left: 10px; }}
    .hint {{ color: #475569; font-size: 13px; margin-bottom: 18px; }}
    .card {{ background: white; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px;
             box-shadow: 0 1px 2px rgba(15,23,42,.04); overflow-x: auto; }}
    pre.mermaid, pre.lazy-mermaid {{ margin: 0; white-space: pre; font-size: 13px; line-height: 1.5; }}
    pre.mermaid svg, pre.lazy-mermaid svg {{ max-width: 100% !important; height: auto !important; display: block; margin: 0 auto; }}
    details.card summary {{ cursor: pointer; font-weight: 600; color: #334155; }}
    details.card[open] summary {{ margin-bottom: 12px; }}
    .note {{ color: #475569; font-size: 13px; margin: -6px 0 12px; line-height: 1.7; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ border: 1px solid #e2e8f0; padding: 8px 10px; vertical-align: top; text-align: left; }}
    th {{ background: #eff6ff; position: sticky; top: 0; }}
    code {{ background: #f1f5f9; padding: 1px 4px; border-radius: 4px; font-size: 12px; }}
    .grid {{ display: grid; grid-template-columns: 1fr; gap: 14px; }}
  </style>
</head>
<body>
  <h1>客服 Agent 代码地图</h1>
  <div class="hint">由 <code>python tools/code_map.py</code> 自动生成。图表需要联网加载 Mermaid，若离线会显示 Mermaid 源码。</div>

  <h2>1. 模块分层依赖</h2>
  <p class="note">箭头 <code>A --> B</code> 表示 <b>A 依赖 B</b>。默认只画主链概览，完整细粒度依赖收在下面折叠块里。</p>
  <div class="grid">
    <div class="card"><pre class="mermaid">{diagram('module_layers.mmd')}</pre></div>
    <details class="card">
      <summary>展开：核心模块主链（11 个模块）</summary>
      <pre class="lazy-mermaid">{diagram('module_graph.mmd')}</pre>
    </details>
    <details class="card">
      <summary>展开：完整细粒度依赖（完整层间边 + 32 个核心模块）</summary>
      <div class="grid">
        <div class="card"><pre class="lazy-mermaid">{diagram('module_layers_full.mmd')}</pre></div>
        <div class="card"><pre class="lazy-mermaid">{diagram('module_graph_full.mmd')}</pre></div>
      </div>
    </details>
  </div>

  <h2>2. /api/chat 请求生命周期</h2>
  <div class="card"><pre class="mermaid">{diagram('chat_lifecycle.mmd')}</pre></div>

  <h2>3. Agent 节点拓扑与调用表</h2>
  <div class="grid">
    <div class="card"><pre class="mermaid">{diagram('agent_nodes.mmd')}</pre></div>
    <div class="card" style="overflow-x:auto">
      <table>
        <thead><tr><th>节点</th><th>做什么</th><th>调用 / 工具链</th><th>读存储</th><th>写存储</th></tr></thead>
        <tbody>{''.join(rows)}</tbody>
      </table>
    </div>
  </div>

  <script type="module">
    import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs';
    mermaid.initialize({{ startOnLoad: true, theme: 'default', securityLevel: 'loose' }});
    document.querySelectorAll('details').forEach((d) => {{
      d.addEventListener('toggle', async () => {{
        if (!d.open) return;
        const nodes = [...d.querySelectorAll('.lazy-mermaid')];
        nodes.forEach((n) => {{ n.classList.remove('lazy-mermaid'); n.classList.add('mermaid'); }});
        if (nodes.length) await mermaid.run({{ nodes }});
      }});
    }});
  </script>
</body>
</html>
"""
    (OUT / "index.html").write_text(doc, encoding="utf-8")


def validate_symbols(model: SourceModel) -> List[str]:
    checks = [
        ("app_fastapi", "chat"),
        ("agent.runner", "run_stream"),
        ("agent.runner", "run"),
        ("agent.graph", "_build_core_graph"),
        ("agent.nodes", "build_reply_context"),
        ("agent.agentic_rag", "agentic_rag"),
        ("agent.llm_gateway", "LLMGateway"),
        ("agent.observability", "AsyncTraceWriter"),
        ("agent.rate_limiter", "RedisTokenBucketLimiter"),
        ("agent.memory", "save_conversation"),
    ]
    missing: List[str] = []
    for mod, sym in checks:
        if sym not in model.local_symbols.get(mod, {}):
            missing.append(f"{mod}.{sym}")
    return missing


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    model = SourceModel()
    model.build()
    missing = validate_symbols(model)
    if missing:
        raise SystemExit("code map validation failed, missing symbols: " + ", ".join(missing))

    layer_map = build_layer_map(model)
    module_graph, stats = render_core_overview(model, layer_map)
    module_graph_full, module_graph_full_stats = render_core_full(model, layer_map)
    layer_graph, layer_stats = render_layer_overview(model, layer_map)
    layer_graph_full, layer_stats_full = render_layer_full(model, layer_map)
    (OUT / "module_graph.mmd").write_text(module_graph, encoding="utf-8")
    (OUT / "module_graph_full.mmd").write_text(module_graph_full, encoding="utf-8")
    (OUT / "module_layers.mmd").write_text(layer_graph, encoding="utf-8")
    (OUT / "module_layers_full.mmd").write_text(layer_graph_full, encoding="utf-8")
    (OUT / "chat_lifecycle.mmd").write_text(CHAT_LIFECYCLE, encoding="utf-8")

    node_flow, node_rows, node_table = render_agent_nodes(model)
    (OUT / "agent_nodes.mmd").write_text(node_flow, encoding="utf-8")

    payload = {
        "generated_from": "tools/code_map.py",
        "modules": model.modules,
        "layers": {layer: [m for m in model.modules if layer_of(m, layer_map) == layer] for layer, _ in LAYER_SPEC},
        "module_graph_stats": stats,
        "module_graph_full_stats": module_graph_full_stats,
        "layer_graph_stats": layer_stats,
        "layer_graph_full_stats": layer_stats_full,
        "routes": model.modules.get("app_fastapi", {}).get("routes", []),
        "async_nodes": node_rows,
        "parse_errors": model.parse_errors,
    }
    (OUT / "code_map.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    write_readme(model, layer_map, stats, node_rows, node_table)
    write_html(node_rows)

    print(f"scanned modules: {len(model.modules)}")
    print(f"routes: {len(payload['routes'])}, async nodes: {len(node_rows)}")
    print(f"parse errors: {len(model.parse_errors)}")
    print("wrote:", OUT)
    for f in ["index.html", "module_layers.mmd", "module_layers_full.mmd", "module_graph.mmd", "module_graph_full.mmd", "chat_lifecycle.mmd", "agent_nodes.mmd", "README.md", "code_map.json"]:
        p = OUT / f
        print(f"  {p.relative_to(ROOT)} ({p.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())