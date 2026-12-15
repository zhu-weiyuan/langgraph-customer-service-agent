"""手机客服业务意图解析（确定性规则，无 LLM 依赖）。

AGV/AMR 相关内容已下线（当前版本不做 AGV 业务）。本模块把用户消息分类到
手机客服业务意图（与 agent/recommendations.INTENT_DEFAULT_RECOMMENDATIONS 的
key 一一对齐），供推荐系统、RAG 策略与多智能体协调使用。

设计原则：
- 纯确定性正则规则，可离线评测、可审计
- 故障类意图优先于产品咨询类（"充电慢" 是故障，"充电器多少钱" 是购买）
- 关键词允许 0-3 个字的灵活间隔（"充电很慢" / "充电 慢" 都能命中）
- 命中即返回，未命中回退 consult（推荐系统有 consult 兜底映射）
- **先做 OOD（域外）检测，非手机售后话题直接标记，不进入后续流程**
"""
from __future__ import annotations

import re
from typing import Any

from .domain_schema import IntentResult

# ── 手机客服业务意图集（与 INTENT_DEFAULT_RECOMMENDATIONS key 对齐）────────
PHONE_INTENTS = frozenset({
    "product_catalog", "product_compare", "product_recommend", "product_specs",
    "purchase_channel", "promotion_query",
    "order_query", "order_cancel", "refund_query", "return_query",
    "warranty_query", "repair_service",
    "charge_fault", "power_on_fault", "overheating_fault", "network_fault",
    "camera_fault", "performance_fault",
    "system_update", "data_transfer",
    "account_security", "privacy_security", "invoice_query",
    "complaint", "consult",
})

# 灵活间隔：允许关键词中间插入 0-3 个任意字符（口语化表达）
GAP = r".{0,3}"

# ── 规则表：按优先级排列，首个命中即返回（正则模式）────────────────────
# 顺序原则：投诉/故障（用户已出问题）> 售后（保修/维修/退换/订单）
#          > 账号/隐私/发票/系统/数据迁移 > 购买渠道/促销
#          > 产品对比/推荐 > 参数 > 目录
_PHONE_INTENT_RULES: list[tuple[str, tuple[str, ...]]] = [
    # 1. 投诉/不满（情绪驱动，优先识别以便升级人工）
    ("complaint", (
        r"投诉", r"差评", r"骗人", r"坑", r"垃圾", r"举报", r"态度差",
        r"不认账", r"起诉", r"黑你们", r"曝光", r"315", r"维权",
    )),
    # 2. 充电故障（"充电慢" 是故障；"充电器多少钱" 走购买渠道）
    ("charge_fault", (
        rf"充电{GAP}慢", r"充不进", r"充不了", r"不充电", r"充不满",
        r"无法充电", r"充电口", r"充电故障", r"充电异常", r"充电器坏了",
        r"充不进电", r"充电发烫", r"充电中断", rf"充{GAP}一会就停",
    )),
    # 3. 无法开机
    ("power_on_fault", (
        r"开不了机", r"无法开机", r"不能开机", r"开不了", r"不开机",
        r"黑屏", r"无法启动", r"死机", rf"卡{GAP}logo", r"卡开机",
    )),
    # 4. 发热/电池安全
    ("overheating_fault", (
        r"发热", r"发烫", r"烫手", r"温度高", r"太热", r"电池鼓包",
        r"鼓包", r"电池膨胀", rf"掉电{GAP}快", r"耗电快",
    )),
    # 5. 相机故障（仅故障短语；"拍照效果" 是产品咨询）
    ("camera_fault", (
        rf"相机{GAP}打不开", r"拍照模糊", r"拍照不清晰", r"摄像头坏了",
        r"对焦失败", r"拍照黑屏", r"相机闪退", r"拍照故障",
        rf"相机{GAP}卡", r"拍照有斑",
    )),
    # 6. 网络故障
    ("network_fault", (
        r"没信号", r"信号差", r"信号弱", r"信号不好", r"wifi连不上",
        r"连不上网", r"没网", r"网络慢", r"蓝牙连不上", r"蓝牙配对",
        r"网络故障", r"断网", r"5g没有", r"没有5g",
    )),
    # 7. 性能故障
    ("performance_fault", (
        r"卡顿", r"卡死", r"闪退", r"运行慢", r"太卡", r"很卡",
        r"内存不足", r"存储不足", r"空间不足",
    )),
    # 8. 保修
    ("warranty_query", (
        r"保修", r"质保", r"延保", r"保多久", r"保修期", r"包修",
        r"还能保", r"保修吗", r"在保",
    )),
    # 9. 维修
    ("repair_service", (
        r"维修", r"维修点", r"服务中心", r"换屏", r"换电池", r"换屏幕",
        r"检测", r"修一下", r"修理", r"现场换", r"维修吗", r"送修",
    )),
    # 10. 退款
    ("refund_query", (r"退款", r"退钱", r"退我", r"退\s?100",)),
    # 11. 退货换货（"换新" 归促销的以旧换新）
    ("return_query", (r"退货", r"换货", r"退回", r"换机", r"退换", r"要换",)),
    # 12. 取消订单
    ("order_cancel", (r"取消订单", r"取消",)),
    # 13. 订单/物流
    ("order_query", (
        r"订单", r"发货", r"物流", r"快递", r"到哪了", r"什么时候到",
        r"查单", r"单号", r"没更新", r"还没到", r"几天到",
    )),
    # 14. 系统更新/设置
    ("system_update", (
        r"系统更新", r"更新系统", r"系统升级", r"升级系统", r"刷机",
        r"澎湃os", r"hyperos", r"miui", r"怎么设置", r"如何设置",
        r"设置灵动", r"开发者模式", r"刷回", r"降级",
    )),
    # 15. 数据迁移（"换机" 归退换；此处只收数据/备份/恢复类）
    ("data_transfer", (
        r"数据迁移", r"迁移数据", r"备份", r"恢复数据", r"数据恢复",
        r"传数据", r"数据传", r"旧手机", r"数据怎么弄", r"交物收复",
    )),
    # 16. 账号安全
    ("account_security", (
        r"账号", r"密码", r"登录", r"解锁", r"忘记", r"找回",
        r"账号安全", r"登录不上", r"锁屏密码",
    )),
    # 17. 隐私安全
    ("privacy_security", (r"隐私", r"权限", r"泄露", r"数据安全",)),
    # 18. 发票（仅开票类；售后已在前）
    ("invoice_query", (r"开.{0,3}发票", r"开票", r"要发票", r"需要发票", r"发票",)),
    # 19. 促销/优惠
    ("promotion_query", (
        r"优惠", r"活动", r"折扣", r"促销", r"降价", r"涨价", r"优惠券",
        r"满减", r"便宜", r"以旧换新", r"抵多少", r"补贴",
    )),
    # 20. 购买渠道/价格
    ("purchase_channel", (
        r"在哪买", r"哪里买", r"购买渠道", r"官网", r"小米商城", r"小米之家",
        r"线下", r"门店", r"实体店", r"京东", r"天猫", r"淘宝", r"拼多多",
        r"多少钱", r"价格", r"原装", r"怎么买", r"能买", r"购买",
    )),
    # 21. 产品对比
    ("product_compare", (
        r"对比", r"比较", r"区别", r"哪个好", r"该选", r"怎么选",
        r"选哪个", r"vs", r"和哪个", r"哪款好",
    )),
    # 22. 产品推荐
    ("product_recommend", (
        r"推荐", r"值得", r"适合", r"想买", r"预算", r"买哪", r"选哪",
        r"买什么", r"买台", r"买一部",
    )),
    # 23. 产品参数
    ("product_specs", (
        r"参数", r"配置", r"处理器", r"芯片", r"电池", r"屏幕", r"摄像头",
        r"像素", r"内存", r"存储", r"多大", r"重量", r"尺寸", r"快充",
        r"毫安", r"上市", r"安卓", r"充电器", r"拍照效果", r"效果怎么样",
        r"什么系统",
    )),
    # 24. 产品目录
    ("product_catalog", (
        r"有哪些", r"系列", r"产品线", r"型号", r"哪款", r"什么手机",
        r"目录", r"卖啥", r"都卖",
    )),
]

# 预编译正则（线程安全：只读）
_COMPILED_RULES: list[tuple[str, list[re.Pattern[str]]]] = [
    (intent, [re.compile(p, re.IGNORECASE) for p in patterns])
    for intent, patterns in _PHONE_INTENT_RULES
]


def parse_intent(message: str, *, llm_hint: str | None = None,
                 llm_slots: dict[str, Any] | None = None) -> IntentResult:
    """把用户消息分类到手机客服业务意图。

    llm_hint / llm_slots 保留以兼容旧调用方；当前规则解析不使用 LLM 输出
    创建意图（防注入），仅作为低优先级兜底提示。
    """
    text = str(message or "").strip()
    if not text:
        return IntentResult(intent="consult", source="fallback")

    for intent, patterns in _COMPILED_RULES:
        for pattern in patterns:
            if pattern.search(text):
                return IntentResult(
                    intent=intent, slots=dict(llm_slots or {}),
                    confidence=0.8, source=f"rule:{intent}",
                )

    # LLM 提示兜底（仅当提示是合法手机意图时采纳）
    if llm_hint and llm_hint in PHONE_INTENTS:
        return IntentResult(intent=llm_hint, slots=dict(llm_slots or {}),
                            confidence=0.5, source="llm-hint")

    return IntentResult(intent="consult", slots=dict(llm_slots or {}),
                        confidence=0.2, source="fallback")


__all__ = ["IntentResult", "parse_intent", "PHONE_INTENTS"]
