from __future__ import annotations

from agent.multi_agent import build_multi_agent_plan, build_shadow_multi_agent_record


def _plan(tool_name: str | None = None, *, risk: str = "read", requires_confirmation: bool = False):
    return {
        "tool_name": tool_name,
        "risk": risk,
        "requires_confirmation": requires_confirmation,
    }


def _agents(result: dict) -> list[str]:
    return [step["agent"] for step in result["steps"]]


def test_simple_faq_skips_coordination():
    result = build_multi_agent_plan(
        message="怎么修改登录密码？",
        domain_intent="account_security",
        slots={},
        command_plan=_plan(),
    )
    assert result["enabled"] is False
    assert result["steps"] == []
    assert result["audit"]["side_effects"] is False


def test_complex_phone_request_uses_auditable_specialists():
    result = build_multi_agent_plan(
        message="手机发热掉电很快，电池也鼓包了，先判断还能不能用，再给排查步骤和处理建议？",
        domain_intent="overheating_fault",
        slots={},
        command_plan=_plan(),
    )
    assert result["enabled"] is True
    assert result["task_type"] == "complex_support"
    assert {"triage", "knowledge_retrieval", "device_troubleshooting_expert"} <= set(_agents(result))
    assert result["evidence"] == ["hybrid_rag", "knowledge_graph"]
    assert _agents(result).index("evidence_verifier") < _agents(result).index("response_orchestrator")
    assert result["audit"]["message_sha256"]
    assert len(result["audit"]["message_sha256"]) == 64


def test_compound_request_routes_all_relevant_specialists_in_stable_order():
    result = build_multi_agent_plan(
        message="我的 Redmi 手机充电发烫，同时订单还没发货，另外我想确认保修和退款政策，请分别说明原因和处理步骤？",
        domain_intent="charge_fault",
        slots={},
        command_plan=_plan(),
    )
    agents = _agents(result)
    assert agents[:2] == ["triage", "knowledge_retrieval"]
    assert "device_troubleshooting_expert" in agents
    assert "after_sales_expert" in agents
    assert "product_expert" in agents
    assert agents[-2:] == ["evidence_verifier", "response_orchestrator"]


def test_account_specialist_uses_minimum_information_safety_boundary():
    result = build_multi_agent_plan(
        message="我忘了小米账号密码并且怀疑隐私泄露，先帮我判断风险然后给找回和安全处理步骤？",
        domain_intent="account_security",
        slots={},
        command_plan=_plan(),
    )
    step = next(step for step in result["steps"] if step["agent"] == "account_security_expert")
    assert "不索要密码" in step["rationale"]


def test_write_plan_never_loses_confirmation_requirement():
    command_plan = _plan("future_write_tool", risk="write", requires_confirmation=False)
    result = build_multi_agent_plan(
        message="帮我执行一个受控写操作，然后告诉我结果。",
        domain_intent="consult",
        slots={},
        command_plan=command_plan,
    )
    assert result["enabled"] is True
    assert result["requires_confirmation"] is True
    assert result["write_protocol"] == "prepare→confirm"
    assert "prepare→confirm" in "\n".join(result["safety_issues"])
    assert "safety_gate" in _agents(result)
    assert next(step for step in result["steps"] if step["agent"] == "safety_gate")["output"] == "仅 prepare 结果；尚未执行"
    # The planner uses a copy, so it does not mutate caller-owned state.
    assert command_plan["requires_confirmation"] is False


def test_incomplete_tool_never_claims_execution():
    result = build_multi_agent_plan(
        message="请同时查询订单状态和物流进度，然后给我处理建议。",
        domain_intent="order_query",
        slots={},
        command_plan=_plan("order_lookup"),
    )
    assert result["enabled"] is True
    assert any("不得声称操作已执行" in item for item in result["safety_issues"])
    assert not any("已执行" in step["output"] and "尚未执行" not in step["output"] for step in result["steps"])


def test_shadow_mode_keeps_plan_for_audit_but_disables_reply_effects():
    result = build_multi_agent_plan(
        message="手机黑屏，同时订单物流没有更新，请排查原因并告诉我售后处理方式？",
        domain_intent="power_on_fault",
        slots={},
        command_plan=_plan(),
        shadow_mode=True,
    )
    assert result["enabled"] is False
    assert result["record_only"] is True
    assert result["shadow_mode"] is True
    assert result["audit"]["mode"] == "shadow"
    assert "evidence_verifier" in _agents(result)
    assert "response_orchestrator" in _agents(result)


def test_shadow_helper_is_record_only_and_deterministic():
    kwargs = {
        "message": "手机发热，而且账号也登录不上，请分步骤处理并说明原因？",
        "domain_intent": "overheating_fault",
        "slots": {},
        "command_plan": _plan(),
    }
    first = build_shadow_multi_agent_record(**kwargs)
    second = build_shadow_multi_agent_record(**kwargs)
    assert first == second
    assert first["enabled"] is False
    assert first["record_only"] is True
    assert {"device_troubleshooting_expert", "account_security_expert"} <= set(_agents(first))
