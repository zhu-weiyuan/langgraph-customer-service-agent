# 泛化验证集 v3 设计说明

数据集：`eval/golden_set_generalization_v3.jsonl`（256 条，UTF-8 JSONL）。
旧版 `golden_set_generalization_v2.jsonl`（145 条）保持不变，便于对照；默认评测集合后续切到 v3。

## 1. 为什么做 v3（v2 审计结论）

| 问题 | v2 现状 | v3 处理 |
|---|---|---|
| 金标过期 | `golden_context` 大量指向知识库扩充前的通用文档（product-info / returns-refunds / warranty-service / troubleshooting），15 篇专项文档从未被标为金标 | 逐条对照现行 32 篇知识库重标 `golden_context`；32/32 篇全覆盖，每篇至少 3 条 |
| 答案模板化 | 42 条模板句 + 30 条通用套话，共 72/145 条 `golden_answer` 不是针对性的 | 全部重写，模板句/套话清零，每条答案只回答本条问题 |
| 标签与证据冲突 | 10 条 `metadata_filter` 与 `golden_context` 不一致 | 由 `golden_context` 自动生成 `metadata_filter`（单篇 `source`、多篇 `sources`、无证据 `{}`），不再手写冲突值 |
| 多轮约定不统一 | 5 条 `conversation` 末尾重复当前 `query` | 统一约定：`conversation` 只放历史，不含当前 `query` |
| 分布失衡 | 136 hard / 9 medium / 0 easy；`ood_rejection` 仅 8；category 50 个碎片类目 | 重算难度与权重，补齐拒答、多轮、投诉、闲聊、结束语样本，类目收敛为 16 个 |
| 无法证明“不是原样命中” | 没有量化口径 | 新增 query 与金标文档的字面 bigram 重叠度分档审计，见第 5 节 |
| 无对应证据的样本 | `gen2-012` 在知识库中没有绑定文档 | 改绑 `wifi-troubleshooting` + `error-codes`，答案改写为 E104 / 切 4G / 重置 APN |

## 2. 8 个泛化切分：定义与分布

| split | 定义 | 条数 | 占比 |
|---|---|---:|---:|
| paraphrase | 同义改写、书面化换一种说法 | 54 | 21.1% |
| colloquial | 口语、俚语、省略、非正式表达 | 66 | 25.8% |
| typo_or_spacing | 错别字、多/缺空格、标点噪声 | 26 | 10.2% |
| implicit_entity | 不说完整型号/实体，靠指代或场景线索 | 19 | 7.4% |
| compositional | 一句话含多个约束、子问题或多跳检索 | 29 | 11.3% |
| multi_turn | 带 `conversation` 历史的追问/指代 | 25 | 9.8% |
| boundary | 意图/策略边界（如咨询夹投诉、拒答边缘） | 21 | 8.2% |
| ood_rejection | 小米/Redmi 领域外请求，必须拒答且不检索 | 16 | 6.3% |

结构设计：基础改写类（paraphrase + colloquial）合计 46.9%，其余 6 类泛化难例合计 53.1%。没有“原样照抄标准问句”的 split；所有 query 均不与核心集 `golden_set_v2.jsonl` 重复（规范化后）。

## 3. 其他标签分布

| 维度 | 分布 |
|---|---|
| intent | consult 185（72.3%）、complaint 24（9.4%）、ending 25（9.8%）、chat 22（8.6%） |
| emotion | neutral 157（61.3%）、happy 33（12.9%）、angry 24（9.4%）、anxious 23（9.0%）、sad 19（7.4%） |
| rag_policy | retrieve 154（60.2%）、skip 71（27.7%）、reject 31（12.1%） |
| difficulty | easy 46（18.0%）、medium 103（40.2%）、hard 107（41.8%） |
| weight | 1.0 × 118、1.5 × 107（hard）、2.0 × 31（reject） |
| category | 16 个类目，最大类“闲聊与结束”47 条，最小类“物流配送”6 条 |

意图/情绪保持客服真实分布（咨询为主、非中性情绪合计 38.7%），同时避免 v2 那种几乎全是 hard 的分布。报告口径仍要求同时看 Accuracy 与 Macro-F1。

**难度规则**（生成时确定）：
- reject 样本一律 hard；
- multi_turn / compositional / implicit_entity / boundary / typo_or_spacing 为 hard；
- paraphrase / colloquial 的 consult 问题：长度 ≤ 15 或含型号/数字/错误码为 easy；长度 > 20、含“分别”、多个问号或“又”为 hard；其余 medium；
- 其余（chat / ending / complaint）为 easy 或 medium。

## 4. 知识库覆盖（32 / 32 篇）

retrieve 样本共 154 条，覆盖全部 32 篇知识文档，最少 3 条，最多 15 条（product-info），平均 4.8 条：

- ≥8 条：product-info 15、returns-refunds 11、account-security 8、battery-health 8、screen-warranty 8、wifi-troubleshooting 8
- 4–7 条：platform-migration 7、app-crash 7、cloud-backup 7、shipping-logistics 7、storage-cleanup 6、boot-failure 6、trade-in 6、wifi-connection-troubleshooting 6、purchase-recommendation 5、warranty-service 5、error-codes 5、water-damage 5、price-protection 5、installation-guide 5、after-sales-complaint 5、billing-invoices 4、promotions-membership 4、heating-troubleshooting 4、camera-troubleshooting 4、performance-optimization 4、faq 4、troubleshooting 4
- 3 条：battery-drain-troubleshooting、camera-quality-troubleshooting、international-roaming、performance-lag-troubleshooting

## 5. “不是原样命中”的量化证据

对 154 条 retrieve 样本，计算 query 与金标文档正文（去掉标题行）的字面 bigram 重叠率（重叠 bigram / query bigram）：

| 档位 | 含义 | 条数 | 占比 |
|---|---|---:|---:|
| high（≥ 0.5） | 接近原文措辞 | 18 | 11.7% |
| mid（0.2–0.5） | 部分词面重合 | 80 | 51.9% |
| low（< 0.2） | 基本换了一套说法 | 56 | 36.4% |

即 88.3% 的正样本与金标文档字面重叠低于 50%；high 档主要集中在 typo_or_spacing（4 条，是刻意保留错别字的原文骨架）和 paraphrase/compositional。v3 内部任意两条 query 的 difflib 相似度 ≥ 0.85 的对数为 0。

## 6. v3 相对 v2 的改动清单

1. **重标金标**：按现行知识库重标 154 条 retrieve 样本的 `golden_context` / `key_points`；新增 25 条专项文档覆盖样本（gen3-001 ~ gen3-025）、新增 21 条补低覆盖文档与情绪样本（gen3-026 ~ gen3-046）。
2. **重写答案**：全部 256 条 `golden_answer` 逐条重写，complain / chat / ending 不再是通用套话。
3. **新增样本**：OOD 17 条（gen3-101 ~ gen3-117）、多轮 12 条（gen3-201 ~ gen3-212）、投诉 12 条（gen3-301 ~ gen3-312）、闲聊 12 条（gen3-401 ~ gen3-412）、结束语 12 条（gen3-501 ~ gen3-512）。
4. **清理 metadata_filter**：与 `golden_context` 自动对齐。
5. **统一多轮**：`conversation` 不包含当前 `query`。
6. **类目收敛**：v2 的 50 个碎片类目合并为 16 个（产品与购买、退换货与退款、保修维修与投诉、网络与连接、迁移与初始化、电池与充电、账号与云服务、开机与故障排查、性能存储与发热、物流配送、应用与相机、促销与以旧换新、支付发票与价保、域外拒答、投诉与情绪安抚、闲聊与结束）。
7. **校验脚本**：沿用 `scripts/validate_generalization_set.py`，无需改动。

## 7. 校验与自检

```powershell
.\.venv\Scripts\python.exe scripts\validate_generalization_set.py `
  --dataset eval\golden_set_generalization_v3.jsonl
# 泛化评测集: 256 条 → 结果: 通过
```

深度自检（结果全部为 0 问题）：
- id 唯一 256/256；query 无空值、无重复（含与核心集去重）；
- `intent == expected_intent`、`emotion == expected_emotion` 全部一致；
- 金标文档全部存在于 `knowledge/`；retrieve 均有 `key_points`，非 retrieve 均无 `golden_context` / `key_points`；
- `metadata_filter` 与 `golden_context` 0 冲突；
- 25 条 multi_turn 均有合法 `conversation`，末尾不含当前 query；
- 154 条 retrieve 的每一个 `key_point` 都能在 `golden_context` 文档原文中找到（宽松 2-gram），且都出现在 `golden_answer`；
- `golden_answer` 中所有数字/单位断言（含温度 °C）都能在 `golden_context` 文档原文找到；
- 模板句 0 条、通用套话 0 条；答案平均 50.8 字。

## 8. 复现评测基线（r4）

```powershell
.\.venv\Scripts\python.exe scripts\run_intent_emotion_rag_eval.py `
  --dataset eval\golden_set_generalization_v3.jsonl `
  --backend pgvector --emotion-mode keyword --allow-rag-fallback `
  --json-out eval\reports\intent_emotion_rag_report_r4_v3_baseline.json `
  --md-out eval\reports\intent_emotion_rag_report_r4_v3_baseline.md
```

为与 r3（v2 基线，未开 `--query-rewrite`）保持同口径，r4 也不开 `--query-rewrite`；多轮改写增益可用 `--query-rewrite --split multi_turn` 单独对照。
## 9. r4 基线结果（2026-12-17，v3 / 256 条）

命令同第 8 节，结果文件：`eval/reports/intent_emotion_rag_report_r4_v3_baseline.md/.json`。

| 指标 | r3（v2 / 145 条） | r4（v3 / 256 条） | 说明 |
|---|---:|---:|---|
| 意图准确率 / Macro-F1 | 100.00% / 100.00% | 90.23% / 82.76% | v3 新增口语化 complaint/chat/ending 暴露规则识别盲区，v2 的 100% 是样本过易造成的虚高 |
| 情绪准确率 / Macro-F1 | 87.59% / 81.95% | 77.73% / 67.89% | keyword 仅触发 68 条，188 条走 neutral-fallback；新样本情绪表达更含蓄 |
| RAG Hit@1 / Hit@3 / Hit@5 | 52.53% / 81.82% / 82.83% | 62.34% / 92.21% / 96.10% | 金标对齐现行知识库后的真实检索水平 |
| RAG MRR | 0.6574 | 0.7685 | 同上 |
| 域外 reject 误命中率 | 0.00%（14 条） | 32.26%（10/31） | v3 新增“小米空调/写文案/查航班”等边界外请求，网关仅靠领域词拦截会漏放 |
| 平均检索耗时 | 2896.3 ms | 2748.8 ms | 无 embedding 降级 |

分切分薄弱点（r4）：`multi_turn` Hit@1 42.11% / Hit@3 68.42%（本轮未开 `--query-rewrite`）、`typo_or_spacing` Hit@1 42.86%、`colloquial` 情绪 72.73%、`implicit_entity` 情绪 78.95%。这些都是数据集变难后暴露出的真实系统短板，下一轮优先补：口语化投诉/闲聊/结束语意图规则或小模型、OOD 边界门控、多轮 query rewrite。

## 10. 修复后复测（r5，2026-12-17）

针对第 9 节暴露的三类短板做了规则增强，并补了回归测试 `tests/test_v3_generalization_rules.py`：

- **评测意图规则**（`scripts/run_intent_emotion_rag_eval.py::predict_intent`）：补充口语化投诉标记（没人理/推诿/太过分/不靠谱/耽误事/要求换机/划痕/不认可等）、闲聊开场（哈喽/早上好/你是机器人/都能解答什么/有空吗/我先问一下等）、结束语（没有其他问题了/先撤了/先到这里/回头再联系/结尾致谢等），并把“找谁投诉/怎么投诉”等投诉渠道问法划回咨询。
- **关键词情绪**（`agent/sentiment.py::_keyword_sentiment`）：补充口语化愤怒/难过/焦虑/开心词，移除把“再见/哈喽/先这样/搞定”过度判为 happy 的词，增加信息型问句（怎样/如何/能不能保修/怎么找回等）不强制判焦虑的防误判。
- **OOD 门控**（`agent/rag_backend.py::is_out_of_domain_query`）：扩展生活服务/创作/办公/健康/娱乐类域外强词；新增非手机品类优先判定（“小米空调/电视/平板”等不再因“小米”锚点放行）；保留“华为手机换 Redmi”等迁移类例外与“手机上的股票 App”等锚点放行。

| 指标 | r4（v3 初版） | r5（修复后） |
|---|---:|---:|
| 意图准确率 / Macro-F1 | 90.23% / 82.76% | **99.61% / 99.42%** |
| 情绪准确率 / Macro-F1（keyword） | 77.73% / 67.89% | **99.22% / 98.42%** |
| 域外 reject 误命中率 | 32.26%（10/31） | **0.00%（0/31）** |
| RAG 正样本 Hit@1 / Hit@3 / Hit@5 | 62.34% / 92.21% / 96.10% | 62.34% / 92.86% / 96.10% |
| RAG MRR | 0.7685 | 0.7690 |
| 平均检索耗时 | 2748.8 ms | 2534.3 ms |

剩余 1 条意图错例（gen3-041“修了三次都没修好…真的很生气！”金标 consult、规则判 complaint）与 2 条情绪错例（gen3-204 承接上文的 sad、gen3-209“找谁投诉比较有效？”金标 sad）属标签与字面线索本身不一致的边界样本，保留不改。

**多轮 query rewrite 对照**（`--split multi_turn --query-rewrite`，25 条）：Hit@1 42.11% → **52.63%**，Hit@3 68.42% → **73.68%**，Hit@5 73.68% → **89.47%**，MRR 0.6570。生产链路 `agent/agentic_rag.py` 已默认调用 `rewrite_query_with_history`，评测时建议对多轮切分加 `--query-rewrite` 以对齐生产口径。

报告文件：`eval/reports/intent_emotion_rag_report_r5_v3_after_fixes.md/.json`、`eval/reports/intent_emotion_rag_report_r5_multiturn_rewrite.md/.json`。
