"""Policy for converting intent results into safe tool plans.

AGV/AMR controlled tools were removed with the AGV business line.  The policy
layer stays as a generic, auditable gate: any future tool plan must declare
risk and confirmation requirements, and writes can never be auto-executed.
"""
from __future__ import annotations

from .domain_schema import CommandPlan, IntentResult

# 当前版本无受控工具；保留映射结构以便未来业务（如 AGV 恢复）直接扩展。
_REQUIRED: dict[str, tuple[str, ...]] = {}

_WRITE_INTENTS: frozenset[str] = frozenset()


def missing_required_slots(intent: str, slots: dict[str, str] | None) -> tuple[str, ...]:
    """Return required command slots that are absent or blank.

    Both the command-policy layer and the multi-agent coordinator use this
    helper so a coordinator can never describe an incomplete write as ready.
    """
    values = slots or {}
    return tuple(key for key in _REQUIRED.get(intent, ()) if not str(values.get(key) or "").strip())


def build_command_plan(result: IntentResult) -> CommandPlan:
    """Create a non-executing plan; writes always require a fresh confirmation."""
    if not result.command:
        return CommandPlan(reason="该消息不对应受控业务工具")
    missing = list(missing_required_slots(result.intent, result.slots))
    if missing:
        return CommandPlan(tool_name=result.command, arguments=result.slots,
                           risk="write" if result.intent in _WRITE_INTENTS else "read",
                           requires_confirmation=True,
                           reason=f"缺少必要参数：{', '.join(missing)}")
    if result.intent in _WRITE_INTENTS:
        return CommandPlan(tool_name=result.command, arguments=result.slots,
                           risk="write", requires_confirmation=True,
                           reason="写操作必须由已登录用户明确确认")
    return CommandPlan(tool_name=result.command, arguments=result.slots,
                       risk="read", requires_confirmation=False,
                       reason="只读查询可安全执行")
