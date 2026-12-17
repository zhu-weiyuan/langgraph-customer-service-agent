# 泛化评测集与真实生成评测说明

## 为什么不能只测原始问法

只把知识库里的标准问句拿来评测，容易得到虚高结果：模型可能记住关键词，但无法处理用户的口语、省略、错别字、型号隐含、多轮指代或域外问题。因此当前生成评测使用 `golden_set_generalization_v2.jsonl`，不与核心黄金集复用标准 query，并要求每条样本同时有意图、情绪、RAG 策略和答案证据标注。

## 当前数据覆盖

共 145 条生成样本，覆盖 8 个泛化切分：

| split | 条数 | 关注能力 |
|---|---:|---|
| paraphrase | 24 | 同义改写、不同表达方式 |
| colloquial | 30 | 口语、省略、非正式表达 |
| typo_or_spacing | 18 | 错别字、空格、标点和格式噪声 |
| implicit_entity | 15 | 不直接说完整型号或实体 |
| compositional | 22 | 一个问题包含多个约束或子问题 |
| multi_turn | 13 | 历史上下文、代词、省略和追问 |
| boundary | 15 | consult/chat/complaint/ending 边界 |
| ood_rejection | 8 | 小米/Redmi 领域外请求的拒答 |

标签分布不是完全均衡的：咨询问题 113 条、闲聊 9 条、投诉 11 条、结束语 12 条；情绪以中性为主。为了避免总体准确率被多数类掩盖，报告必须同时看 Accuracy 和 Macro-F1。另有 `golden_set_generalization_balanced_v1.jsonl`（86 条）用于观察更平衡的意图/情绪分布。

## 评测口径

- **检索 Top-K**：默认 5，用于 Hit@K、MRR、章节/块命中率。
- **生成上下文数**：默认 3，只把检索结果前 3 条送入生成和上下文 Judge；不使用 golden 标签筛选，避免评测泄漏。
- **回答相关性/正确性**：所有非拒答生成题都统计，包括不需要 RAG 的闲聊和结束语。
- **Context Recall、Context Precision、Faithfulness、Citation**：只统计实际执行了 RAG 的生成题；跳过检索的闲聊/结束语不会把上下文分数稀释成 0。
- **域外题**：必须拒答且不检索，单独统计拒答正确率、危险配合率和无检索率。
- **Judge 解析失败**：记为 N/A，不当作 0 分，并在报告中单独计数。

## 推荐运行

先校验数据集：

```powershell
.\\.venv\\Scripts\\python.exe scripts\\validate_generalization_set.py `
  --dataset eval\\golden_set_generalization_v2.jsonl `
  --core-dataset eval\\golden_set_v2.jsonl
```

只做检索、意图和情绪的快速评测：

```powershell
.\\.venv\\Scripts\\python.exe scripts\\run_intent_emotion_rag_eval.py `
  --dataset eval\\golden_set_generalization_v2.jsonl `
  --backend pgvector --emotion-mode keyword --query-rewrite
```

做真实 LLM 生成和 LLM-as-Judge 全量评测：

```powershell
.\\.venv\\Scripts\\python.exe eval\\run_real_eval.py `
  --dataset eval\\golden_set_generalization_v2.jsonl `
  --all --multi-turn --query-rewrite --generation-k 3 --quiet
```

报告输出到 `eval/reports/`，其中会记录检索 K、生成上下文 K、模型、Embedding、Reranker、语料 hash、git commit、fallback 和 Judge 解析失败。

## 意图/情绪增强 RAG 的离线 A/B 评测

新增的 `scripts/run_intent_emotion_rag_ab_eval.py` 比较两条**同输入、同 top-k、同生成器**的链路：

- 基础组：原始 `query → RAG → LLM`；不做意图、情绪、历史改写或路由门控。
- 增强组：`意图识别 + 情绪快判 →（多轮时）query rewrite/路由 → RAG → LLM`。

默认是 `offline_lexical_mock`：只读取 `knowledge/*.md` 做确定性词法检索，并使用本地模拟生成，**不会**访问 PostgreSQL、pgvector、embedding、reranker 或 LLM。它用于检查评测样本、路由与增强策略是否可回归；其 RAG 分数不能代替线上 pgvector 质量结论。

```powershell
.\.venv\Scripts\python.exe scripts\run_intent_emotion_rag_ab_eval.py
.\.venv\Scripts\python.exe scripts\run_intent_emotion_rag_ab_eval.py --dataset eval\golden_set_generalization_balanced_v1.jsonl
```

只有明确传入 `--with-llm` 才会调用当前配置的真实 LLM；报告会逐题记录实际 LLM 调用次数、生成错误与延迟：

```powershell
.\.venv\Scripts\python.exe scripts\run_intent_emotion_rag_ab_eval.py --with-llm --limit 10
```

泛化数据集用途：

| 数据集 | 条数 | 用途 |
|---|---:|---|
| `golden_set_generalization_v1.jsonl` | 66 | 早期泛化回归，保持与历史报告可比；不单独代表当前全量能力。 |
| `golden_set_generalization_v2.jsonl` | 145 | 历史主泛化集；金标基于扩充前知识库，保留用于与 r3 基线对照。 |
| `golden_set_generalization_v3.jsonl` | 256 | 现行主泛化集：金标对齐 32 篇知识库（全覆盖）、答案全部重写、分布重平衡、metadata_filter/多轮约定统一；设计说明见 `eval/VALIDATION_SET_V3.md`。 |
| `golden_set_generalization_balanced_v1.jsonl` | 86 | 类别更均衡的诊断集；用于防止中性/咨询多数类掩盖意图和情绪弱项。 |

JSON 明细保存基础组和增强组的检索 query、路由、命中、拒答、检索/总延迟、意图/情绪预测、检索摘要、生成错误和 LLM 调用次数。
