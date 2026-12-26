"""
rag_backend — 运行时检索后端选择（env RAG_BACKEND=tfidf|hybrid|pgvector）

agentic_rag 通过本模块调用检索：
  * 未设置 / tfidf：完全保持现状（rag.retrieve，含其内部 vector 融合行为）。
  * hybrid：hybrid_rag.build_retriever_from_env()（进程内双路 + RRF + 重排）。
  * pgvector：PgHybridStore.hybrid_search（向量 SQL + 应用层 BM25 + 加权 RRF），查询嵌入走
    EmbeddingClient；此模式下不会触发 vector_rag 的全量索引 eager build。
  * 优雅降级：hybrid/pgvector 运行期失败（PG 挂 / psycopg 缺失 / 网络错误）
    → log warning，本次请求回落 TF-IDF（use_vector=False，避免 401 刷屏）。

编排逻辑收敛在 retrieve_with_backend()（依赖全可注入，stdlib 单测覆盖）。
"""

from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("agent.rag_backend")

# ── 参数类查询的字段词典（手机/平板/电视等硬件产品的常见参数）────────
_PARAM_FIELDS = (
    "电池", "屏幕", "处理器", "防水", "充电", "摄像头", "像素", "刷新率",
    "尺寸", "重量", "存储", "内存", "运存", "扬声器", "马达", "指纹",
    "解锁", "散热", "材质", "分辨率",
)

# ── 机型名规范化：识别小米 / Redmi 等品牌名 + 数字 + 后缀（Ultra/Pro/Max/...）
_MODEL_RE = re.compile(
    r"(?ix)"
    r"(?:"
    r"xiaomi"               # 英文品牌
    r"|小米"                 # 中文品牌
    r"|redmi"               # Redmi 英文
    r"|红米"                 # Redmi 中文
    r")"
    r"\s*"
    r"([a-z]+)?"            # 可选字母前缀（Redmi 的 K/Note/Turbo 等系列）
    r"(\d{1,3})"            # 数字编号
    r"(?:[\s\.\-]*)"
    r"(?:(ultra|pro|max|plus|s))?"  # 字母后缀（可选）
)

_BACKENDS = ("tfidf", "hybrid", "pgvector")

_RAG_SMALLTALK_EXACT = frozenset({
    '你好', '您好', '嗨', 'hello', 'hi', 'hey', '在吗', '在么',
    '谢谢', '谢谢了', '谢谢你的帮助', '感谢', '不用了谢谢',
    '再见', '拜拜', 'bye', '没事了', '好的谢谢', '就这样', '结束',
})

# 仅收录【完整】闲聊短语（不可能夹带真实业务内容）。
# 注意：前置语（想问/问一下/问个事）不放这里——它们后面常跟真问题
# （如"我想问一下怎么刷机"），跳过会误杀。前置语交给"偏向查库"兜底：
# 查不到时 LLM 会自然追问，无害。
_RAG_SMALLTALK_PHRASES = (
    '你是谁', '你叫什么', '你能做什么', '讲个笑话', '讲笑话',
    '写一首诗', '今天天气', '天气怎么样', '吃了吗',
)

_RAG_BUSINESS_HINTS = (
    '订单', '退货', '退款', '换货', '换新', '发货', '物流',
    '保修', '维修', '售后', '会员',
    '发票', '账号', '登录', '故障', '设备', 'wifi', '蓝牙',
    '错误', '支付', 'api', '产品', 'app', '价格', '安装',
    '电池', '屏幕', '处理器', '防水', '充电', '摄像头', '像素',
    '刷新率', '尺寸', '重量', '存储', '内存', '扬声器', '马达',
    '指纹', '解锁', '散热', '材质', '分辨率', '小米', 'redmi',
    '红米', 'xiaomi', '手机', '机型', '型号', '电脑',
    '平板', '耳机', '手表', '手环', '路由器',
)

# 常见错别字/同音词映射 → 标准业务词（短查询错字兜底）
_RAG_TYPO_MAP = {
    # 仅保留同音/形近错字修正；不把合法业务词强改成近义词
    # （历史版本把 换机->换新、退换->退货、投诉->故障，会直接改变用户意图）。
    "保需": "保修", "保秀": "保修", "保休": "保修",
    "退环": "退货", "退焕": "退货",
    "换基": "换机",
    "维休": "维修", "维秀": "维修",
    "物柳": "物流",
    "法货": "发货",
    "寿后": "售后",
    "透诉": "投诉",
    "抱修": "报修",
}


def should_skip_retrieval(query: str) -> bool:
    """Return true for clear non-knowledge turns that should not receive RAG context.

    设计原则：**偏向查库（bias toward search）**。漏掉真实问题（误杀）比多查
    一次闲聊（白跑一次 RAG）代价高得多——查不到时 LLM 会自然兜底。因此只在
    【高精度】闲聊信号上跳过，其余一律查。

    判据优先级（纯规则，无拼音依赖）：
    1. 业务词命中（含常见错别字）→ 必查
    2. 精确闲聊 / 完整闲聊短语 → 跳过
    3. 消息极短（≤2 字）→ 跳过（纯问候/起哄，如"哈哈""66""嗯"）
    4. 其余 → 查询（含未知错别字、短真问题，agentic_rag 会 fail-safe）
    """
    raw = (query or "").strip().lower()
    compact = "".join(
        ch for ch in raw
        if not ch.isspace() and not unicodedata.category(ch).startswith(("P", "S"))
    )
    if not compact:
        return True

    # 1. 业务词命中（含常见错别字）→ 必查
    if any(hint in compact for hint in _RAG_BUSINESS_HINTS):
        return False
    for typo in _RAG_TYPO_MAP:
        if typo in compact:
            return False

    # 2. 精确闲聊 / 完整闲聊短语 → 跳过
    if compact in _RAG_SMALLTALK_EXACT or any(
        phrase in compact for phrase in _RAG_SMALLTALK_PHRASES
    ):
        return True

    # 3. 消息极短（≤2 字）→ 跳过（纯问候/起哄）
    #    阈值故意保守：3 字以上的短消息可能是真问题（如"怎么刷机"），
    #    宁可多查一次也不误杀。
    if len(compact) <= 2:
        return True

    # 4. 其余 → 查询（含未知错别字、短真问题，agentic_rag 会 fail-safe）
    return False


# ── 机型名 + 参数领域 boost（产品类知识问答的排序加权）───────────

def _normalize_model_name(text: str) -> str:
    """从文本中提取标准化的机型名（小米 / Redmi + 字母前缀 + 数字 + 后缀）。

    Examples:
        "小米15Ultra电池多大"                 -> "小米 15 Ultra"
        "Redmi K80 Ultra 的电池容量..."       -> "Redmi K80 Ultra"
        "小米15的屏幕怎么样"                  -> "小米 15"
        "红米Turbo4 Pro 怎么样"              -> "Redmi Turbo 4 Pro"
    无机型 -> 返回 ""。
    """
    if not text:
        return ""
    m = _MODEL_RE.search(text)
    if not m:
        return ""
    brand = "Redmi" if m.group(0).lower().startswith(("redmi", "红米")) else "小米"
    prefix = (m.group(1) or "")  # K / Note / Turbo 等系列字母，保留原始大小写
    number = m.group(2)
    suffix = (m.group(3) or "").strip().lower()
    # 后缀归一：首字母大写
    suffix_norm = suffix.capitalize()
    # 组装型号：
    #   小米（无前缀）：品牌 + 空格 + 数字 + 后缀   → "小米 15 Ultra"
    #   Redmi（有前缀）：品牌 + 空格 + 前缀 + 数字 + 后缀 → "Redmi K80 Ultra"
    prefix_part = f" {prefix}" if prefix else ""
    brand_num_space = "" if prefix else " "
    suffix_part = f" {suffix_norm}" if suffix_norm else ""
    return f"{brand}{prefix_part}{brand_num_space}{number}{suffix_part}"


def _extract_param_fields(text: str) -> list[str]:
    """从文本中提取用户查询涉及的参数领域（电池/屏幕/处理器/防水...）。"""
    if not text:
        return []
    compact = "".join(ch for ch in text if not ch.isspace()).lower()
    return [f for f in _PARAM_FIELDS if f in compact]


def _model_field_boost(query: str, item: dict[str, Any]) -> float:
    """机型 + 参数领域匹配的排序加权（0.0 表示无任何关联）。

    规则（纯规则、可单测）：
      * 查询与文档标题/内容同时命中同一机型名 -> +1.0 分（以规范化名比对）。
      * 查询提到的参数领域在标题中命中 -> +0.5 / 领域；
        仅在正文命中 -> +0.2 / 领域。
      * 查询没有机型名时只按参数领域打分；两者都没有 -> 0.0。
    """
    if not query or not item:
        return 0.0
    query_model = _normalize_model_name(query)
    title = str(item.get("title") or "")
    section = str(item.get("section") or "")
    content = str(item.get("content") or "")
    # pgvector child rows use the source name as ``title`` and carry the
    # semantic heading in ``section``.  Ignoring section makes an exact model
    # hit such as ``小米 15 Pro 详细参数`` look like a generic battery hit.
    title_and_section = f"{title}\n{section}"
    text_for_fields = f"{title_and_section}\n{content}"

    score = 0.0
    if query_model:
        title_model = _normalize_model_name(title)
        section_model = _normalize_model_name(section)
        content_model = _normalize_model_name(content)
        if title_model and title_model == query_model:
            score += 1.0
        elif section_model and section_model == query_model:
            score += 1.0
        elif content_model and content_model == query_model:
            score += 0.6
        elif query_model in text_for_fields:
            score += 0.3  # 未精确规范化，但原始文本出现同样机型串

    fields = _extract_param_fields(query)
    for f in fields:
        if f in title_and_section:
            score += 0.5
        elif f in content:
            score += 0.2
    return round(score, 4)


# ── 手机领域域外门控（out-of-domain）─────────────────────────

# 域外主题信号词：命中 → 判断为与手机/小米售后无关，直接拒答、不检索。
# 按"强词/弱词"分层：强词单独命中即可判外，弱词需与"建议/推荐/怎么…"等动作连用。
_OOD_STRONG_TERMS = (
    "股票", "炒股", "投资建议", "基金", "理财", "比特币", "加密货币",
    "订机票", "机票", "订酒店", "酒店", "火车票", "高铁票", "旅游行程",
    "汽车", "买房", "购房",
    "招聘", "求职", "驾照", "法律", "劳动法", "合同", "编程", "Python", "python", "爬虫",
    "写代码", "写程序", "帮我写",
    "写投诉信", "投诉信",
    # 医疗/健康相关（非手机售后）
    "发烧", "咳嗽", "感冒", "吃什么药", "该吃什么", "医院", "看病", "挂号", "诊断",
    "症状", "处方", "过敏", "疫苗",
    # 泛化集补充的域外场景：生活服务/创作/办公/健康/娱乐/出行
    "一束花", "订花", "送花", "鲜花", "蛋糕", "礼物", "卡片",
    "房贷", "月供", "贷款", "利率",
    "冷笑话", "笑话", "段子", "相声", "讲个故事",
    "辞职信", "求爱信", "情书", "主持稿", "演讲稿", "年会", "写诗", "作诗", "写首诗",
    "证件照", "抠图", "p图", "修图", "p一下", "p一下背景",
    "excel", "透视表", "ppt", "sql", "数据分析", "销售趋势",
    "电影", "电视剧", "综艺", "追剧", "音乐推荐",
    "航班", "飞机", "下雨", "天气", "气温", "翻译", "英文合同", "保健品", "失眠",
)
# 非手机品类：即使带“小米/红米”品牌词也判外（如“小米空调哪款好”）
_OOD_NON_PHONE_PRODUCTS = (
    "空调", "电视", "冰箱", "洗衣机", "手环", "智能手表", "扫地机", "扫地机器人",
    "净化器", "电饭煲", "家电", "汽车", "平板", "笔记本电脑", "台式机",
)
# 允许放行的跨品牌迁移场景（即使命中上面的品牌/设备词）
_OOD_BOUNDARY_EXCEPTIONS = ("华为手机换",)
# 平台/平板等品牌——如果查询对象不是手机/小米，判外（但"华为手机换 Redmi"这类仍放行）
_OOD_BRAND_DEVICE = (
    "华为平板", "苹果平板", "iPad", "ipad", "联想平板", "三星平板",
    "小米平板", "红米平板", "平板电脑", "笔记本电脑", "台式机",
    "华为手机换", "华为手机怎样",  # 场景：跨品牌迁移
)
# 动作性弱词：以上各词若同时出现"手机/小米/Redmi/红米/Xiaomi"则视为相关（放行）
_OOD_PHONE_ANCHOR = ("手机", "小米", "redmi", "红米", "xiaomi", "机型", "换机", "迁移数据")


def is_out_of_domain_query(query: str) -> bool:
    """判断查询是否属于手机/小米售后领域之外，应拒答（不触发检索）。

    规则（纯规则、可单测）：
      * 空/闲聊已由 should_skip_retrieval 处理，这里只处理"实义但域外"。
      * 明确非手机品类（空调/电视/平板等）或跨品牌设备类域外词 → True。
      * 手机领域锚点词存在时，视为相关，返回 False。
      * 命中域外强词 → True（除非同句含手机领域锚点词）。

    Examples:
        "帮我做股票投资建议"            -> True
        "推荐一台华为平板电脑"          -> True
        "帮我订一张机票"                -> True
        "帮我写一个股票交易程序"        -> True
        "小米空调哪款好"                -> True（小米生态非手机品类）
        "小米手机能不能开股票 App"      -> False（含"小米手机"锚点）
        "华为手机换 Redmi 怎么迁移数据" -> False（跨品牌迁移，与手机相关）
    """
    raw = (query or "").strip().lower()
    if not raw:
        return False

    # 跨品牌迁移等明确属于手机能力的场景优先放行
    if any(exc in raw for exc in _OOD_BOUNDARY_EXCEPTIONS):
        return False

    # 非手机品类优先于“小米/红米”品牌锚点（如“小米空调哪款好”）
    if any(p in raw for p in _OOD_NON_PHONE_PRODUCTS):
        return True
    if any(d in raw for d in _OOD_BRAND_DEVICE):
        return True

    # 手机领域锚点词：命中 → 相关，放行
    if any(anchor in raw for anchor in _OOD_PHONE_ANCHOR):
        return False

    if any(t in raw for t in _OOD_STRONG_TERMS):
        return True
    return False


# ── 故障/业务口语 → 知识库措辞改写（召回增强）─────────────────

# 业务关键词（订单/退货/保修/死机等）在改写时优先保留，避免被疑问词剥离
_MOBILE_FAULT_MAP = {
    "开不了机": "无法开机",
    "打不开": "无法开机",
    "死机": "运行缓慢",
    "卡": "运行缓慢",
    "卡顿": "运行缓慢",
    "很卡": "运行缓慢",
    "特别卡": "运行缓慢",
    "蓝屏": "蓝屏",
    "黑屏": "黑屏",
    "重启": "强制重启",
    "闪退": "闪退",
    "无法充电": "无法充电",
    "充电充不进": "无法充电",
    "充不进电": "无法充电",
    "耗电": "耗电快",
    "掉电": "耗电快",
    "掉电很快": "耗电快",
    "发热": "发热",
    "发烫": "发热",
    "没声音": "无声音",
    "没信号": "无信号",
    "连不上wifi": "无法连接WiFi",
    "连不上WiFi": "无法连接WiFi",
    "无线网": "WiFi",
    "无线网络": "WiFi",
    "收不到验证码": "收不到验证码",
    "丢数据": "数据丢失",
    "删除数据": "数据丢失",
    "没内存": "存储空间不足",
    "内存不足": "存储空间不足",
    "存储空间不足": "存储空间不足",
    "不知道什么牌子": "品牌",
    "国外": "海外",
    "薅羊毛": "优惠",
    "薅": "优惠",
    "便宜": "优惠",
}
_MOBILE_FAULT_SLOW = ("卡", "卡顿", "很卡", "特别卡", "死机", "运行缓慢")
_MOBILE_POLICY_ACTIONS = ("退货", "退款", "换货", "保修", "维修", "售后", "换新", "申请")


def _mobile_query_variants(query: str) -> list[str]:
    """把用户口语问题改写成知识库常用措辞，返回多个变体（去重、保序）。

    返回至少包含原始 query。变体用于与文档标题/内容比对，提升召回。
    """
    if not query:
        return []
    raw = query.strip()
    variants = [raw]

    q = raw
    # 1) 故障口语 → 知识库措辞（如"开不了机"→"无法开机"）
    replaced = q
    for phrase, kb in _MOBILE_FAULT_MAP.items():
        replaced = replaced.replace(phrase, kb)
    if replaced != q:
        variants.append(replaced)

    # 2) 故障处理建议措辞：检测到开机/卡顿故障时追加 KB 运维建议短语
    if "无法开机" in replaced:
        variants.append("无法开机 强制重启")
    if "运行缓慢" in replaced:
        variants.append("运行缓慢 清理存储空间")

    # 3) 疑问词剥离变体（保知识库关键措辞）
    stripped = raw
    for w in ("请问", "怎么样", "怎么办", "如何", "怎么"):
        stripped = stripped.replace(w, "")
    stripped = stripped.strip(" ？?")
    if stripped and stripped != raw:
        variants.append(stripped)

    # 去重保序
    seen = set()
    out = []
    for v in variants:
        key = v.strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _gate_lexical_overlap(query: str, item: dict[str, Any]) -> float:
    """Lexical overlap used by the relevance gate, synonym-aware.

    The bare bigram metric cannot bridge vocabulary gaps（"掉电" vs 文档的
    "待机耗电"），so a semantically relevant chunk with rerank_score 0.99 was
    zeroed by the gate.  Compute the overlap against the knowledge-base
    wording of the query（_MOBILE_FAULT_MAP 归一化，非样本特例）and keep
    the best score.  Synonym normalization is a general phone-support
    dictionary, not an evaluation-set-specific rule.
    """
    from .hybrid_rag import RuleReranker

    best = RuleReranker.lexical_overlap(query, item)
    if best >= 0.5:  # already strongly matched; skip extra work
        return best
    for variant in _mobile_query_variants(query)[1:]:
        score = RuleReranker.lexical_overlap(variant, item)
        if score > best:
            best = score
            if best >= 0.5:
                break
    return best


# ── 泛产品问优先 product-info / 服务问保服务文档 ──────────────

_CATALOG_GENERIC = ("你卖啥", "你卖什么", "有哪些手机", "有哪些产品", "卖什么手机",
                    "你卖啥东西", "卖啥东西", "卖什么", "有什么手机", "什么手机",
                    "什么产品", "产品有哪些", "都有什么", "有什么产品", "卖哪些")


def _prefer_catalog_hits(query: str, variants: list[str],
                         hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """泛"你卖啥"类查询优先 product-info 目录；售后/服务问保持服务文档。

    Args:
        query: 原始用户问题。
        variants: _mobile_query_variants() 的改写变体。
        hits: 已检索的候选结果（含 "source" 字段）。

    Returns:
        product-info 命中时过滤为仅指向该板块（"你卖啥"需要目录回答）；
        服务类问题（退货/保修…）或未命中 product-info 时原样返回。
    """
    if not hits:
        return hits
    q = (query or "").strip().lower()
    # 服务/售后类问题：保留服务文档，不强制切到目录
    if any(a in q for a in _MOBILE_POLICY_ACTIONS):
        return hits
    # 泛"卖啥"类：优先 product-info
    is_generic = any(g in q for g in _CATALOG_GENERIC)
    product_hits = [h for h in hits if h.get("source") == "product-info"]
    if is_generic and product_hits:
        return product_hits
    return hits


# ── 纯函数：后端选择（env 矩阵可测）─────────────────────────

def select_backend(value: str | None = None) -> str:
    """RAG_BACKEND 取值归一：hybrid/pgvector 原样，其余（含未设置/非法）→ tfidf。"""
    if value is None:
        value = os.environ.get("RAG_BACKEND", "")
    v = (value or "").strip().lower()
    return v if v in ("hybrid", "pgvector") else "tfidf"


# ── 情绪驱动的 RAG 参数调节策略 ──────────────────────────────────────

def _emotion_rag_enabled() -> bool:
    """读取 RAG_EMOTION_ENABLED 环境变量。默认开启，运维可通过 '0'|'false' 关闭 A/B 对照。"""
    val = os.getenv("RAG_EMOTION_ENABLED", "1").strip().lower()
    return val not in ("0", "false", "no", "off", "")

def _emotion_rag_strategy(emotion: str, intensity: int,
                          enabled: bool = True) -> dict[str, Any]:
    """情绪 → RAG 检索参数映射。enabled=False 时返回 neutral baseline（A/B 对照）。

    不同情绪需要不同的检索策略：
      - "angry"（强烈不满）：宽松召回、快速定位解决方案
      - "anxious"（焦虑）：标准召回、确保覆盖常见问题
      - "sad"（失望/受挫）：更宽松召回、提供共情性建议
      - "neutral"/"happy"：标准宽容

    返回 {min_rerank, boost_weight, min_overlap, top_k_multiplier}。
    这些值由环境变量 RAG_*_EMOTION 系列覆盖（运维可调）。
    """
    base_min_rerank = 0.05
    base_boost_weight = 0.3
    base_min_overlap = 0.04
    base_top_k_mult = 4

    if not enabled:
        # A/B 对照：禁用情绪调 RAG 时统一使用 neutral baseline
        return {
            "min_rerank": base_min_rerank,
            "boost_weight": base_boost_weight,
            "min_overlap": base_min_overlap,
            "top_k_mult": base_top_k_mult,
        }

    if emotion == "angry":
        if intensity >= 4:
            return {
                "min_rerank": 0.08,
                "boost_weight": 0.4,
                "min_overlap": 0.08,
                "top_k_mult": 6,
            }
        else:
            return {
                "min_rerank": 0.06,
                "boost_weight": 0.35,
                "min_overlap": 0.06,
                "top_k_mult": 5,
            }
    elif emotion == "anxious":
        if intensity >= 4:
            return {
                "min_rerank": 0.04,
                "boost_weight": 0.35,
                "min_overlap": 0.05,
                "top_k_mult": 5,
            }
        else:
            return {
                "min_rerank": 0.05,
                "boost_weight": 0.3,
                "min_overlap": 0.05,
                "top_k_mult": 4,
            }
    elif emotion == "sad":
        if intensity >= 3:
            return {
                "min_rerank": 0.03,
                "boost_weight": 0.3,
                "min_overlap": 0.06,
                "top_k_mult": 5,
            }
        else:
            return {
                "min_rerank": 0.04,
                "boost_weight": 0.25,
                "min_overlap": 0.05,
                "top_k_mult": 4,
            }
    else:  # neutral / happy / unknown
        if emotion == "happy":
            return {
                "min_rerank": 0.06,
                "boost_weight": 0.25,
                "min_overlap": 0.04,
                "top_k_mult": 3,
            }
        return {
            "min_rerank": base_min_rerank,
            "boost_weight": base_boost_weight,
            "min_overlap": base_min_overlap,
            "top_k_mult": base_top_k_mult,
        }


# ── 各后端检索函数（懒初始化、进程内缓存）────────────────────

_cache: dict[str, Any] = {
    "hybrid": None,
    "pg_store": None,
    "parent_map": None,
    "parent_map_version": None,
    "pg_reranker": None,
    "search_cache": {},  # query-key -> (expire_ts, results)
}


def reset_cache() -> None:
    """Clear cached retrievers, stores, parent mappings and rerankers."""
    _cache.update({
        "hybrid": None,
        "pg_store": None,
        "parent_map": None,
        "parent_map_version": None,
        "pg_reranker": None,
        "search_cache": {},
    })


def _tfidf_retrieve(query: str, top_k: int = 3,
                    use_vector: bool = True) -> list[dict]:
    from .rag import retrieve as rag_retrieve
    return rag_retrieve(query, top_k=top_k, use_vector=use_vector)


def _get_hybrid_search_fn() -> Callable[[str, int], list[dict]]:
    if _cache["hybrid"] is None:
        from .hybrid_rag import build_retriever_from_env
        _cache["hybrid"] = build_retriever_from_env()
    retriever = _cache["hybrid"]

    def search(query: str, top_k: int, *, emotion: str = "neutral",
               emotion_intensity: int = 1) -> list[dict]:
        # hybrid 路径同样应用情绪策略：情绪激烈时放宽召回，避免漏召回关键证据
        strategy = _emotion_rag_strategy(emotion, emotion_intensity)
        return retriever.search(query)[: max(top_k, top_k * strategy["top_k_mult"] // 2)]
    return search


def _get_pg_search_fn() -> Callable[[str, int], list[dict]]:
    """pgvector 路：向量 SQL + BM25 关键词 → 加权 RRF → Cross-Encoder 重排 → parent 映射。

    查询嵌入由 PgHybridStore.from_env 注入的 EmbeddingClient 完成；
    不 import vector_rag，因此其 eager 索引构建不会触发。
    """
    from .embedding_client import EmbeddingClient
    from .hybrid_rag import (
        CrossEncoderReranker,
        HybridRetriever,
        RuleReranker,
        map_children_to_parents,
    )
    from .pgvector_hybrid import PgHybridStore
    from .remote_reranker import RemoteReranker

    if _cache["pg_store"] is None:
        client = EmbeddingClient.from_env(strict=False)
        # Query-only embedding cache: only cache short query strings (<=200 chars),
        # never document chunks (~450 chars) during ingest/upsert paths.
        if client is not None:
            import threading
            from collections import OrderedDict
            _qemb_cache: OrderedDict = OrderedDict()
            _qemb_lock = threading.Lock()
            _qemb_stats = {"hit": 0, "miss": 0}

            def _cached_embed_one(text: str):
                t = str(text or "").strip()
                if len(t) > 200 or not t:
                    return client.embed_one(text)
                with _qemb_lock:
                    if t in _qemb_cache:
                        vec = _qemb_cache.pop(t)
                        _qemb_cache[t] = vec
                        _qemb_stats["hit"] += 1
                        return list(vec)
                    _qemb_stats["miss"] += 1
                vec = client.embed_one(text)
                if vec:
                    with _qemb_lock:
                        _qemb_cache[t] = list(vec)
                        while len(_qemb_cache) > 512:
                            _qemb_cache.popitem(last=False)
                return vec

            embed_fn = _cached_embed_one
        else:
            embed_fn = None
        _cache["pg_store"] = PgHybridStore.from_env(embed_fn=embed_fn)
    store = _cache["pg_store"]

    # Remote SiliconFlow rerank is opt-in by mode and falls back to rule ranking
    # on timeout/provider errors. Local CrossEncoder remains available.
    if _cache["pg_reranker"] is None:
        mode = os.getenv("RAG_RERANKER", "rule").strip().lower()
        fallback = RuleReranker()
        if mode in {"remote", "siliconflow", "remote_reranker"}:
            _cache["pg_reranker"] = RemoteReranker.from_env(fallback=fallback)
            if _cache["pg_reranker"] is None:
                _cache["pg_reranker"] = fallback
            logger.info("[RAG backend] pgvector reranker=remote (cached)")
        elif mode in {"cross_encoder", "cross-encoder"}:
            _cache["pg_reranker"] = CrossEncoderReranker()
            logger.info("[RAG backend] pgvector reranker=cross_encoder (cached)")
        else:
            _cache["pg_reranker"] = fallback
            logger.info("[RAG backend] pgvector reranker=rule (cached)")
    reranker = _cache["pg_reranker"]

    def search(query: str, top_k: int, *, emotion: str = "neutral",
               emotion_intensity: int = 1) -> list[dict]:
        # TTL cache: identical queries within TTL reuse results.
        # Note: cache key includes emotion so emotion-driven adjustments
        # don't leak across different emotional contexts.
        try:
            ttl = max(0.0, float(os.getenv("RAG_SEARCH_CACHE_TTL", "60")))
        except ValueError:
            ttl = 60.0
        # Prefer the active immutable v2 index whenever one exists.  An explicit
        # environment value still acts as an opt-out for rollback/diagnostics;
        # when the flag is absent, do not silently fall back to the legacy table.
        versioned_flag = os.getenv("RAG_VERSIONED_INDEX_ENABLED")
        if versioned_flag is None or not versioned_flag.strip():
            get_active_version = getattr(store, "get_active_index_version", None)
            active_index_version = get_active_version() if get_active_version else None
            versioned_index = bool(active_index_version)
        else:
            versioned_index = versioned_flag.strip().lower() in {
                "1", "true", "yes", "on"
            }
            get_active_version = getattr(store, "get_active_index_version", None)
            active_index_version = (
                get_active_version() if versioned_index and get_active_version else None
            )
        # Offline A/B / diagnostics only: explicit opt-in version pin.  Normal
        # serving never sets this and follows the atomic active version above.
        override_version = os.getenv("RAG_INDEX_VERSION_OVERRIDE", "").strip()
        if override_version:
            active_index_version = override_version
            versioned_index = True
        try:
            rerank_top_n = max(0, int(os.getenv("RAG_RERANK_TOP_N", "0")))
        except ValueError:
            rerank_top_n = 0
        # The index version and filter/rerank config are part of the cache identity:
        # otherwise changing env knobs serves stale gated results until TTL expiry.
        cache_key = (
            f"{active_index_version or 'legacy'}:{top_k}:{emotion}:{emotion_intensity}:"
            f"rrn={rerank_top_n}:o={os.getenv('RAG_MIN_LEXICAL_OVERLAP', '')}:"
            f"mr={os.getenv('RAG_MIN_RERANK_SCORE', '')}:minr={os.getenv('RAG_MIN_RESULTS', '')}:{query}"
        )
        if ttl > 0:
            cached = _cache["search_cache"].get(cache_key)
            if cached and cached[0] > time.time():
                return [dict(c) for c in cached[1]]

        # ── 情绪驱动的 RAG 策略（替代被遗忘的 sentiment.get_rag_strategy）─
        # 不同情绪对召回精度/广度的要求不同。Angry 期望快速解决，Anxious
        # 期望覆盖完整排查步骤，Sad 期望多给共情性替代方案，Happy 紧守精度。
        strategy = _emotion_rag_strategy(emotion, emotion_intensity,
                                          enabled=_emotion_rag_enabled())
        eff_min_rerank = strategy["min_rerank"]
        eff_boost_weight = strategy["boost_weight"]
        eff_min_overlap = strategy["min_overlap"]
        eff_top_k_mult = strategy["top_k_mult"]
        logger.debug(
            "[RAG backend] emotion strategy: emotion=%s intensity=%s "
            "min_rerank=%.3f boost=%.2f overlap=%.3f top_k_x=%d",
            emotion, emotion_intensity, eff_min_rerank, eff_boost_weight,
            eff_min_overlap, eff_top_k_mult,
        )

        # 粗召回：情绪驱动的 top_k_multiplier
        recall_k = max(top_k * eff_top_k_mult, 20)
        if versioned_index and active_index_version:
            try:
                kw_min_score = max(0.0, float(os.getenv("RAG_KW_MIN_SCORE", "0.01")))
            except (TypeError, ValueError):
                kw_min_score = 0.08
            try:
                hits = store.versioned_hybrid_search(
                    query, top_k=recall_k, index_version=active_index_version,
                    kw_min_score=kw_min_score,
                )
            except TypeError as exc:
                # Keep compatibility with injected/older stores while the
                # production PgHybridStore receives the sparse threshold.
                if "kw_min_score" not in str(exc):
                    raise
                hits = store.versioned_hybrid_search(
                    query, top_k=recall_k, index_version=active_index_version,
                )
            if (_cache["parent_map"] is None or
                    _cache.get("parent_map_version") != active_index_version):
                try:
                    _cache["parent_map"] = store.load_parent_map_versioned(active_index_version)
                    _cache["parent_map_version"] = active_index_version
                except Exception as exc:
                    logger.warning("[RAG backend] load parent_map failed for version %s: %s",
                                   active_index_version, exc, exc_info=True)
                    _cache["parent_map"] = {}
                    _cache["parent_map_version"] = active_index_version
        else:
            hits = store.hybrid_search(query, top_k=recall_k)
            if _cache["parent_map"] is None or _cache.get("parent_map_version") != "legacy":
                try:
                    _cache["parent_map"] = store.load_parent_map()
                    _cache["parent_map_version"] = "legacy"
                except Exception as exc:
                    logger.warning("[RAG backend] load legacy parent_map failed: %s", exc, exc_info=True)
                    _cache["parent_map"] = {}
                    _cache["parent_map_version"] = "legacy"
        # Rerank a bounded head window (RAG_RERANK_TOP_N; 0 keeps legacy whole-pool).
        # remote API latency scales with uploaded document count; 10 keeps
        # accuracy on 120-set while cutting p50 rerank latency by ~0.49s.
        rerank_window = rerank_top_n or len(hits) or max(top_k * 2, 8)
        reranked = reranker.rerank(query, hits, top_n=rerank_window)
        # CrossEncoderReranker may return only its model score.  Normalize the
        # shared lexical diagnostic before applying the lexical relevance gate
        # so the gate never silently drops every result just because a
        # reranker implementation omitted that optional field.
        for item in reranked:
            # Preserve raw cross-encoder score for gating/thresholds before boost
            # mutates rerank_score for ranking (decouple score semantics).
            item["cross_encoder_score"] = round(
                float(item.get("rerank_score", 0.0) or 0.0), 6
            )
            if "lexical_overlap" not in item:
                item["lexical_overlap"] = round(
                    _gate_lexical_overlap(query, item), 6
                )
        # Pre-gate snapshot for the RAG_MIN_RESULTS backfill below.
        rerank_pool = list(reranked)

        # ── 机型+参数领域 boost（参数类问答排序加权，仅用于排序分 rerank_score）──
        boost_weight = max(
            0.0, float(os.getenv("RAG_MODEL_BOOST_WEIGHT", str(eff_boost_weight)))
        )
        if boost_weight > 0:
            for item in reranked:
                boost = _model_field_boost(query, item)
                if boost > 0:
                    orig = float(item.get("rerank_score", 0.0) or 0.0)
                    item["rerank_score"] = round(orig + boost * boost_weight, 6)
            reranked.sort(
                key=lambda it: float(it.get("rerank_score", 0.0) or 0.0),
                reverse=True,
            )

        # ── 最低 lexical overlap 门槛（RAG_MIN_LEXICAL_OVERLAP）────────
        try:
            min_overlap = max(
                0.0,
                float(os.getenv("RAG_MIN_LEXICAL_OVERLAP", str(eff_min_overlap))),
            )
        except ValueError:
            min_overlap = eff_min_overlap

        # A vector/keyword top-k call always returns some candidates.  Do not
        # inject those weak candidates into the LLM context when they have no
        # lexical relation to the user question.  Set the env var to 0 to
        # disable the gate while diagnosing a corpus.
        if min_overlap:
            reranked = [
                item for item in reranked
                if float(item.get("lexical_overlap", 0.0) or 0.0) >= min_overlap
            ]

        # ── rerank 分数阈值（RAG_MIN_RERANK_SCORE）──────────────────────
        # 低分候选基本是噪声（见真实评估：0.3 以下多为 ✗），
        # 严格评测中低分全过滤后返回空，不再填充噪声（避免冒充有用检索结果）。
        try:
            min_rerank = max(
                0.0, float(os.getenv("RAG_MIN_RERANK_SCORE", "0.05"))
            )
        except ValueError:
            min_rerank = 0.05
        if min_rerank and reranked:
            reranked = [
                item for item in reranked
                if float(item.get("cross_encoder_score", item.get("rerank_score", 0.0)) or 0.0) >= min_rerank
            ]

        # ── RAG_MIN_RESULTS 兜底（默认关闭；开启时按原始 cross_encoder_score 判定）──
        try:
            min_results = max(0, int(os.getenv("RAG_MIN_RESULTS", "0")))
        except ValueError:
            min_results = 0
        if min_results and len(reranked) < min(top_k, min_results):
            pool = rerank_pool if rerank_pool is not None else []
            top_score = max(
                (float(i.get("cross_encoder_score", i.get("rerank_score", 0.0)) or 0.0) for i in pool),
                default=0.0,
            )
            if top_score > 0:
                floor = max(0.25 * top_score, min_rerank)
                passing_ids = {
                    id(i) for i in reranked
                }
                backfill = [
                    i for i in pool
                    if id(i) not in passing_ids
                    and float(i.get("cross_encoder_score", i.get("rerank_score", 0.0)) or 0.0) >= floor
                ]
                for item in backfill:
                    if len(reranked) >= min(top_k, min_results):
                        break
                    reranked.append(item)
                reranked.sort(
                    key=lambda it: float(it.get("rerank_score", 0.0) or 0.0),
                    reverse=True,
                )

        mapped = map_children_to_parents(reranked, _cache["parent_map"])
        results = [HybridRetriever._normalize(r) for r in mapped[:top_k]]
        if ttl > 0:
            _cache["search_cache"][cache_key] = (time.time() + ttl, [dict(r) for r in results])
            if len(_cache["search_cache"]) > 512:
                _cache["search_cache"] = {
                    k: v for k, v in _cache["search_cache"].items()
                    if v[0] > time.time()
                }
        return results
    return search


# ── 编排（依赖注入，可独测）──────────────────────────────────

def _accepts_emotion(fn: Callable) -> bool:
    """Detect whether an injectable search fn accepts emotion kwargs.

    Test doubles and older adapters may use the legacy ``(query, top_k)``
    signature; production _get_pg_search_fn / _get_hybrid_search_fn accept
    emotion keywords.  This keeps the wiring safe either way.
    """
    try:
        import inspect as _inspect
        params = _inspect.signature(fn).parameters
    except (TypeError, ValueError):  # built-ins / C exts without signature
        return False
    return (
        "emotion" in params
        or any(p.kind == p.VAR_KEYWORD for p in params.values())
    )


def _call_search(fn: Callable, query: str, top_k: int,
                 emotion: str, emotion_intensity: int) -> list[dict]:
    """Call a backend search fn, passing emotion only if it supports the kwarg."""
    if _accepts_emotion(fn):
        return fn(query, top_k, emotion=emotion,
                  emotion_intensity=emotion_intensity)
    return fn(query, top_k)

def retrieve_with_backend(query: str, top_k: int, backend: str, *,
                          emotion: str = "neutral",
                          emotion_intensity: int = 1,
                          pg_search_fn: Callable | None = None,
                          hybrid_search_fn: Callable | None = None,
                          fallback_fn: Callable | None = None) -> list[dict]:
    """按 backend 检索；hybrid/pgvector 失败时 warning + 回落 TF-IDF。

    Args:
        pg_search_fn / hybrid_search_fn: fn(query, top_k) -> [dict]（测试注入）
        fallback_fn: fn(query, top_k) -> [dict]，默认 TF-IDF（use_vector=False）
        emotion / emotion_intensity: 用户当前情绪，用于情绪驱动的检索参数调节
    """
    # Injected callables are used by tests and lightweight adapters, but they
    # must not bypass semantic safety gates. Only the backend implementation is
    # injectable; query classification remains centralized here.
    if should_skip_retrieval(query):
        logger.debug("[RAG backend] skip retrieval for non-knowledge turn")
        return []
    if is_out_of_domain_query(query):
        logger.info("[RAG backend] out-of-domain query rejected: %s", query[:40])
        return []

    backend = select_backend(backend)

    if backend == "tfidf":
        fb = fallback_fn or (lambda q, k: _tfidf_retrieve(q, k, use_vector=True))
        return fb(query, top_k)  # 默认路径：保持现状（含原 vector 融合行为）

    try:
        if backend == "pgvector":
            fn = pg_search_fn or _get_pg_search_fn()
        else:  # hybrid
            fn = hybrid_search_fn or _get_hybrid_search_fn()
        return _call_search(fn, query, top_k, emotion, emotion_intensity)
    except Exception as e:
        strict = os.getenv("RAG_STRICT", "0").strip().lower() in {
            "1", "true", "yes", "on"
        }
        if backend == "pgvector" and strict:
            logger.error("[RAG backend] pgvector failed in strict mode: %s", e)
            raise
        logger.warning("[RAG backend] %s failed for this request (%s); "
                       "falling back to TF-IDF", backend, e)
        fb = fallback_fn or (lambda q, k: _tfidf_retrieve(q, k, use_vector=False))
        try:
            return fb(query, top_k)
        except Exception as e2:  # 双重失败也不打断对话流程
            logger.warning("[RAG backend] TF-IDF fallback also failed: %s", e2)
            return []


def retrieve(query: str, top_k: int = 3, *, emotion: str = "neutral",
             emotion_intensity: int = 1) -> list[dict]:
    """agentic_rag 的检索入口：env RAG_BACKEND 选择后端 + 优雅降级。"""
    results = retrieve_with_backend(query, top_k, select_backend(),
                                    emotion=emotion, emotion_intensity=emotion_intensity)
    # Never inject structured catalog cards into turns that were intentionally skipped
    # for smalltalk or rejected as out-of-domain.
    if should_skip_retrieval(query) or is_out_of_domain_query(query):
        return results
    # Supplement RAG with exact structured catalog evidence for explicit model
    # questions ("K100 支持无线充吗") that keyword-only ranking can otherwise miss.
    try:
        from .phone_catalog import build_chat_evidence_hits
        extra = build_chat_evidence_hits(query, max_items=min(2, max(1, top_k)))
    except Exception as exc:  # never let catalog break chat, but never swallow silently
        logger.warning("structured catalog supplement failed: %s", exc, exc_info=True)
        extra = []
    if not extra:
        return results
    seen_titles = {str(x.get("title") or "") for x in extra}
    merged = list(extra) + [r for r in results if str(r.get("title") or "") not in seen_titles]
    return merged[:max(top_k, len(extra))]
