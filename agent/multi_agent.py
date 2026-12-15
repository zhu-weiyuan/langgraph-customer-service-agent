"""Deterministic, auditable coordination for complex customer-service turns.

This module is a *planner*, not an autonomous LLM swarm.  It selects bounded
specialist responsibilities from deterministic intent/message rules and emits a
JSON-serializable plan for the normal answer pipeline.  No specialist can call
a tool or perform a write through this module.

For experiments, ``shadow_mode=True`` returns the same plan as an audit record
but sets ``enabled`` to false.  Existing callers only attach enabled plans to
the reply prompt, so a shadow plan is recorded without changing the user reply.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from .domain.command_policy import missing_required_slots


_PLANNER_VERSION = "multi-agent-v1"
_PRODUCT_INTENTS = frozenset({
    "product_catalog", "product_compare", "product_recommend", "product_specs",
    "purchase_channel", "promotion_query",
})
_AFTER_SALES_INTENTS = frozenset({
    "order_query", "order_cancel", "refund_query", "return_query",
    "warranty_query", "repair_service", "invoice_query", "complaint",
})
_DEVICE_INTENTS = frozenset({
    "charge_fault", "power_on_fault", "overheating_fault", "network_fault",
    "camera_fault", "performance_fault", "system_update", "data_transfer",
})
_ACCOUNT_INTENTS = frozenset({"account_security", "privacy_security"})

# Secondary responsibility markers permit a compound turn to have more than
# one specialist even though the domain parser deliberately returns one primary
# intent.  These are routing hints only; they never authorize a tool action.
_SECONDARY_ROLE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("product_expert", ("型号", "参数", "配置", "价格", "购买", "小米", "redmi")),
    ("after_sales_expert", ("订单", "物流", "退款", "退货", "换货", "保修", "维修", "投诉", "发票")),
    ("device_troubleshooting_expert", (
        "发热", "发烫", "充电", "开不了机", "黑屏", "没信号", "卡顿", "相机", "系统", "数据迁移",
    )),
    ("account_security_expert", ("账号", "密码", "登录", "隐私", "权限", "找回")),
)


def _step(agent: str, action: str, rationale: str, output: str) -> dict[str, str]:
    """Create a compact, JSON-safe and testable planning step."""
    return {"agent": agent, "action": action, "rationale": rationale, "output": output}


def _is_complex_request(text: str, is_write: bool) -> bool:
    """Return whether the bounded coordinator adds value for this turn."""
    markers = ("同时", "并且", "另外", "先", "然后", "原因", "排查", "根因", "多个", "所有", "批量")
    secondary_role_count = sum(
        any(marker in text.casefold() for marker in role_markers)
        for _, role_markers in _SECONDARY_ROLE_MARKERS
    )
    return bool(
        len(text) > 100
        or sum(text.count(marker) for marker in markers) >= 2
        or text.count("？") + text.count("?") >= 2
        or secondary_role_count >= 2
        or is_write
    )


def _primary_specialist(domain_intent: str) -> str | None:
    """Map the deterministic domain intent to one accountable specialist."""
    if domain_intent in _PRODUCT_INTENTS:
        return "product_expert"
    if domain_intent in _AFTER_SALES_INTENTS:
        return "after_sales_expert"
    if domain_intent in _DEVICE_INTENTS:
        return "device_troubleshooting_expert"
    if domain_intent in _ACCOUNT_INTENTS:
        return "account_security_expert"
    return None


def _specialists_for(text: str, domain_intent: str) -> list[str]:
    """Return de-duplicated specialists in a stable, explainable order."""
    selected: list[str] = []
    primary = _primary_specialist(domain_intent)
    if primary:
        selected.append(primary)
    folded = text.casefold()
    for agent, markers in _SECONDARY_ROLE_MARKERS:
        if agent not in selected and any(marker in folded for marker in markers):
            selected.append(agent)
    return selected


def _specialist_step(agent: str, domain_intent: str) -> dict[str, str]:
    """Describe a responsibility, never an autonomous execution command."""
    definitions = {
        "product_expert": (
            "核对产品目录、型号和公开参数",
            "避免把不在证据中的型号参数、价格或上市信息当作事实",
            "产品事实、适用范围和待确认项",
        ),
        "after_sales_expert": (
            "核对订单、退换、保修、维修和发票政策",
            "明确政策前提，并提示以订单页和官方售后记录为准",
            "售后路径、所需凭证和时效边界",
        ),
        "device_troubleshooting_expert": (
            "按安全优先级整理设备故障排查步骤",
            "遇到鼓包、进液、异常发热等风险时优先停止使用并建议官方检修",
            "安全排查步骤、升级条件和风险提示",
        ),
        "account_security_expert": (
            "给出账号、密码和隐私问题的安全处理建议",
            "不索要密码、验证码、身份证完整号码或其他敏感凭据",
            "最小化信息收集后的账号安全处理路径",
        ),
    }
    action, rationale, output = definitions[agent]
    return _step(agent, action, rationale, output)


def _audit_metadata(text: str, domain_intent: str, *, shadow_mode: bool) -> dict[str, Any]:
    """Provide reproducible audit metadata without retaining user message text."""
    return {
        "planner_version": _PLANNER_VERSION,
        "domain_intent": str(domain_intent or "consult"),
        "message_sha256": sha256(text.encode("utf-8")).hexdigest(),
        "mode": "shadow" if shadow_mode else "active",
        "side_effects": False,
    }


def _disabled_plan(text: str, domain_intent: str, *, shadow_mode: bool) -> dict[str, Any]:
    """Return one stable shape for simple turns and shadow observations."""
    return {
        "enabled": False,
        "record_only": bool(shadow_mode),
        "shadow_mode": bool(shadow_mode),
        "task_type": "simple",
        "steps": [],
        "evidence": [],
        "requires_confirmation": False,
        "safety_issues": [],
        "audit": _audit_metadata(text, domain_intent, shadow_mode=shadow_mode),
    }


def build_multi_agent_plan(
    *,
    message: str,
    domain_intent: str,
    slots: dict[str, Any] | None,
    command_plan: dict[str, Any] | None,
    shadow_mode: bool = False,
) -> dict[str, Any]:
    """Build a bounded specialist plan without executing anything.

    ``shadow_mode`` is deliberately fail-closed: the returned plan retains all
    proposed steps for observability, but ``enabled`` is false so the current
    reply pipeline will not inject or act on it.  A write plan is always marked
    ``prepare_required`` and ``requires_confirmation`` even when an unsafe
    caller omitted that flag.
    """
    text = str(message or "").strip()
    intent = str(domain_intent or "consult")
    normalized_slots = dict(slots or {})
    normalized_command = dict(command_plan or {})
    tool_name = str(normalized_command.get("tool_name") or "")
    is_write = normalized_command.get("risk") == "write" or bool(
        normalized_command.get("requires_confirmation")
    )

    if not _is_complex_request(text, is_write):
        return _disabled_plan(text, intent, shadow_mode=shadow_mode)

    steps: list[dict[str, str]] = [
        _step("triage", "拆分问题并确认用户目标", "先区分可回答信息、需要补充的信息和受控操作", "问题清单与回答顺序"),
        _step("knowledge_retrieval", "检索知识库与图谱证据", "所有具体事实应有可追溯证据", "候选证据及其来源"),
    ]
    for specialist in _specialists_for(text, intent):
        steps.append(_specialist_step(specialist, intent))

    safety: list[str] = []
    missing_slots = missing_required_slots(intent, normalized_slots)
    if is_write:
        # Defensive invariant: this local copy cannot be used to weaken the
        # policy supplied by the command planner or by a future executor.
        normalized_command["requires_confirmation"] = True
        steps.append(_step(
            "safety_gate", "生成 prepare 阶段并要求用户明确确认", "写操作不可由规划器、模型或专家角色直接执行", "仅 prepare 结果；尚未执行",
        ))
        safety.append("写操作必须沿用 prepare→confirm，不能由模型、规划器或专家角色直接执行")
    if tool_name and (not normalized_slots or missing_slots):
        detail = f"（缺少：{', '.join(missing_slots)}）" if missing_slots else ""
        safety.append(f"工具参数尚未完整提取{detail}，回答中不得声称操作已执行")

    # The verifier must precede composition: the response coordinator may use
    # evidence that survives validation only, rather than trusting retrieval.
    steps.extend([
        _step("evidence_verifier", "核验主张与检索证据是否一致", "剔除无来源、冲突、过期或证据不足的主张", "已核验证据、置信边界和缺口"),
        _step("response_orchestrator", "基于已核验证据编排最终回复", "先回答用户目标，再给可执行步骤、边界和必要追问", "带不确定性说明的最终答复草案"),
    ])

    return {
        # Active plans preserve the historical contract used by nodes.py.
        # Shadow plans are still returned and auditable, but are not injected
        # into the user-facing prompt because enabled is false.
        "enabled": not shadow_mode,
        "record_only": bool(shadow_mode),
        "shadow_mode": bool(shadow_mode),
        "task_type": "complex_support",
        "steps": steps,
        "evidence": ["hybrid_rag", "knowledge_graph"] if intent != "chat" else [],
        "requires_confirmation": bool(normalized_command.get("requires_confirmation")),
        "write_protocol": "prepare→confirm" if is_write else "not_applicable",
        "safety_issues": safety,
        "audit": _audit_metadata(text, intent, shadow_mode=shadow_mode),
    }


def build_shadow_multi_agent_record(**kwargs: Any) -> dict[str, Any]:
    """Build a record-only plan suitable for shadow evaluation dashboards.

    The helper intentionally has no I/O.  A caller may persist the returned
    JSON object in its existing observability sink; doing so remains outside
    the planner and therefore cannot alter a reply or trigger an operation.
    """
    kwargs["shadow_mode"] = True
    return build_multi_agent_plan(**kwargs)


__all__ = ["build_multi_agent_plan", "build_shadow_multi_agent_record"]
