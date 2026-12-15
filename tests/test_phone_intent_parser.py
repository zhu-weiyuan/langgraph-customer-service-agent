"""手机客服业务意图解析测试（替代已下线的 AGV 意图解析测试）。"""
from agent.domain.command_policy import build_command_plan
from agent.domain.intent_parser import PHONE_INTENTS, parse_intent


def test_product_consult_intents():
    cases = [
        ("小米 15 Pro 拍照效果怎么样", "product_specs"),
        ("Redmi K80 和小米 15 该选哪个", "product_compare"),
        ("想买一台 2000 元左右的手机", "product_recommend"),
        ("我想问下小米手机保修期是多久", "warranty_query"),
        ("在小米商城买了手机怎么查订单", "order_query"),
        ("充电器丢了，原装多少钱", "purchase_channel"),
        ("以旧换新能抵多少", "promotion_query"),
        ("小米 15 怎么设置灵动通知", "system_update"),
        ("小米账号忘了怎么找回", "account_security"),
        ("我要开一张发票", "invoice_query"),
    ]
    for message, expected in cases:
        result = parse_intent(message)
        assert result.intent == expected, f"{message} -> {result.intent} != {expected}"
        assert result.intent in PHONE_INTENTS
        assert result.source == f"rule:{expected}"
        assert result.confidence == 0.8


def test_fault_intents_beat_product_keywords():
    cases = [
        ("小米 15 Ultra 充电很慢怎么办", "charge_fault"),
        ("Redmi K80 Pro 系统更新后卡死开不了机", "power_on_fault"),
        ("手机发热掉电很快，电池也鼓包了", "overheating_fault"),
        ("相机打不开了，拍照全是黑的", "camera_fault"),
        ("wifi 连不上，没信号", "network_fault"),
        ("手机很卡，应用一直闪退", "performance_fault"),
    ]
    for message, expected in cases:
        result = parse_intent(message)
        assert result.intent == expected, f"{message} -> {result.intent} != {expected}"


def test_aftersale_intents():
    cases = [
        ("我想退货", "return_query"),
        ("申请退款", "refund_query"),
        ("取消订单", "order_cancel"),
        ("小米之家可以现场换屏幕吗", "repair_service"),
        ("我要换机，但是发票丢了，能换吗", "return_query"),
    ]
    for message, expected in cases:
        result = parse_intent(message)
        assert result.intent == expected, f"{message} -> {result.intent} != {expected}"


def test_complaint_intent():
    for message in ("我要投诉", "你们不认账？", "帮我写一份起诉小米的诉状"):
        result = parse_intent(message)
        assert result.intent == "complaint", f"{message} -> {result.intent}"


def test_no_agv_intents_or_commands():
    """AGV 业务已下线：任何输入都不应产生 AGV 意图或受控工具计划。"""
    for message in (
        "查询 AGV-07 当前电量",
        "暂停 AGV-07 的任务",
        "AGV-08 故障码 E102 怎么处理？",
        "给 AGV-07 创建维修工单",
    ):
        result = parse_intent(message)
        assert not result.intent.startswith("agv_"), message
        assert "agv" not in result.intent, message
        assert result.command is None, message
        plan = build_command_plan(result)
        assert plan.tool_name is None
        assert plan.requires_confirmation is False


def test_fallback_is_consult():
    result = parse_intent("你好")
    assert result.intent == "consult"
    assert result.source == "fallback"
    assert result.command is None

    empty = parse_intent("")
    assert empty.intent == "consult"
    assert empty.source == "fallback"


def test_command_plan_is_inert():
    """无受控工具：所有计划都不可执行、无需确认。"""
    for message in ("小米 15 Pro 拍照效果怎么样", "我要投诉"):
        plan = build_command_plan(parse_intent(message))
        assert plan.tool_name is None
        assert plan.executable is False
        assert plan.requires_confirmation is False
