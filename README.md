# LangGraph 智能客服（小米 / REDMI 领域）

面向手机咨询与售后场景的工程化客服 Agent：LangGraph 显式状态机 + 混合检索 RAG + 机型卡片与型号身份门 + 图谱证据监督器 + 多模型 LLM Gateway，配套 Vue 3 玻璃拟态前端、机型目录与全链路消融评测工具链。

[![CI](https://github.com/zhu-weiyuan/langgraph-customer-service-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/zhu-weiyuan/langgraph-customer-service-agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![Vue](https://img.shields.io/badge/Vue-3.5-brightgreen.svg)](https://vuejs.org/)

> 本 README 只描述代码里**已经实现**的能力，评测数字均来自仓库本地真实运行的报告（`eval/reports/` 为本地产物目录、不入库，复现脚本与所用数据集路径见下方「评测与有用性论证」）。同时如实列出**负向与中性结论**，不把原型或噱头当收益。

## 架构概览（主链）

```mermaid
flowchart TD
    U["用户 / 语音"] --> FE["Vue3 前端<br/>玻璃拟态 · 机型目录 · SSE · 语音"]
    FE --> API["FastAPI 层<br/>鉴权 · PromptGuard · 多层限流 · Token 预算前置预检"]
    API --> G["LangGraph 状态图（PostgreSQL Checkpointer）<br/>identify_intent → generate_reply → check_satisfaction"]
    G -->|连续不满意 / 强负面情绪| ESC["escalate_to_human → finalize"]
    G --> RAG["Hybrid / Agentic RAG<br/>Dense + BM25 → RRF → 重排 → 型号身份门 / 机型卡片 → 图谱监督器"]
    RAG --> PG[("PostgreSQL + pgvector<br/>知识 / 图谱 / 机型表")]
    RAG --> SNAP["机型 JSON 快照兜底<br/>data/phone_catalog.json"]
    G --> GW["LLM Gateway<br/>路由 · 预算 · 缓存 · 熔断 · Fallback"]
    GW --> LLM["OpenAI 兼容模型服务"]
    API --> REDIS[("Redis（可选降级）<br/>限流 · 缓存 · 预算账本")]
```

## 核心能力

### 1. 多轮状态机与人机协同
- 6 个显式节点：`identify_intent` → `generate_reply` → `check_satisfaction` → `process_satisfaction` → `escalate_to_human` / `finalize`。
- 连续不满意或强负面情绪触发升级人工，配合 `interrupt` 支持人工介入挂起与恢复。
- 状态持久化**强制使用 PostgreSQL Checkpointer**（`build_graph` 拒绝内存降级），避免进程重启静默丢失对话状态；支持同步线程池与原生异步执行模式。

### 2. 混合检索 RAG、重切与重排收敛
- 双路召回：向量检索（pgvector + 可配置 Embedding 服务）+ 词项检索（BM25 / TF-IDF）→ RRF 融合 → 规则/远程重排 → Parent-Child 父块上下文扩展。
- `RAG_BACKEND` 支持 `tfidf`（代码默认，本地词项兜底）、`hybrid`、`pgvector`（`.env.example` 默认示例为 `pgvector`）。pgvector 失败自动回退并记录警告，不静默吞错。
- Agentic RAG 支持 Fast（单次检索）与 Deep（查询改写 → 检索 → 充分性判断 → 有界重试）模式；非检索意图（闲聊/情绪、域外 OOD、非手机品类）走前置与 grounding 拦截，不硬塞无关上下文。
- 结构化重切（`agent/knowledge_chunking.py`）与全量重建脚本（`scripts/rebuild_clean_rag.py`），知识索引版本化（`migrations/008_rag_index_versioning.sql`）。

### 3. 近一年小米 / REDMI 机型库、目录页与卡片收窄
- 时间窗：**2025-12-25 至 2026-12-25**（快照日 `2026-12-25`），中国大陆公开零售与已公开上架的渠道/运营商定制机型；海外独占、POCO、平板与 IoT 不混入国行手机参数。
- 收录规模：**31 个可查询条目**——26 款基础机型（Xiaomi 8 款 + REDMI 18 款）+ 5 个独立特别/焕新版本（按条目品牌归属计 REDMI 19、Xiaomi 12）；仅传闻未发布的型号不录入。
- 价格口径严格区分首发建议零售价、首销优惠价、官方调价与渠道展示价，**不把国补后价格当官方定价**；无统一公开裸机价的渠道机留空说明。
- 双重数据源：PostgreSQL `phone_models` / `phone_variants`（`migrations/009_phone_catalog.sql`，同步脚本 `scripts/sync_phone_catalog.py`）+ 随仓库分发的 JSON 快照 `data/phone_catalog.json`（数据库不可达时目录查询仍可工作）。
- 前端机型目录页 `frontend/src/components/DeviceCatalogView.vue`：支持系列/品牌筛选与按发布日期、价格、电池排序；公开接口 `GET /api/catalog/models`、`GET /api/catalog/meta` 无需鉴权即可浏览。
- 聊天内结构化机型卡片已做防误注入收窄：含“空调/电视/耳机”等非手机品类词且无手机型号命中时不注入；去掉裸“小米”品牌词触发；无预算/电池约束时不注入“最新款兜底卡”。

### 4. 型号身份门（Grounding Gate）
位于 `agent/agentic_rag.py`（`_extract_query_models` / `_models_supported`）：
- 提取问题中所有点名的具体型号：支持“小米↔Xiaomi、红米↔REDMI”品牌写法互换与库内别名，同时用正则识别**未入库型号 token**；右边界拦截 `Pro` / `Max` / `Ultra` / `T` 等后缀字母被错误截断；在原始字符串上匹配避免空格压缩后词边界失效。
- 规则：点名的**每一个**具体型号都必须在召回证据块中出现，否则判 `grounded=False`，不注入这段上下文给 LLM，改走“未收录 / 请确认型号”的诚实回复。
- 用户只提“小米99 Ultra”“小米 88 Pro”等未收录/虚构型号时，不会把 K 系列或相邻型号参数硬凑给它。

### 5. 图谱证据充分性监督器
位于 `agent/graph_supervisor.py`（默认开启，`GRAPH_SUPERVISOR_ENABLED=0` 可退回固定 2 跳）：
- 最多 1 跳起步（无种子实体则 0 跳），额外补跳上限 `max_extra_hops`（默认 2，即总跳数 ≤ 3）。
- 早停条件：证据已覆盖用户明确问到的 aspect（内置电池、充电、价格、SoC、屏幕、相机、内存、保修、退换、物流 10 类规则）、frontier 耗尽、或每跳新增关系边际新颖度低于阈值（收益递减）。
- 噪声过滤：图谱证据须锚定主实体（而非裸“保修/电池”标签节点），且支撑文本覆盖至少一个所问 aspect；贪心按 aspect 多样化挑选，避免一个方面挤占全部名额。

### 6. 意图识别（四分类）与情感
- 标签规范：`eval/INTENT_LABEL_GUIDE.md`。**四分类只有 `consult`（咨询）、`chat`（闲聊/准备开口）、`complaint`（投诉/追责/反讽）、`ending`（结束）**，域外/OOD 与拒答样本**不进四分类**，走独立前置规则/守卫处理。
- 双后端（`agent/intent_classifier.py`）：
  - `llm`（默认）：LLM JSON 分类 + 白名单归一化（非法值回退 `consult`）+ 业务规则护栏（防止短口语业务请求被误判为闲聊而跳过 RAG）。
  - `macbert`（显式开启 `INTENT_CLASSIFIER_BACKEND=macbert`）：加载本地微调 checkpoint，低于置信度阈值或推理异常自动回退 LLM；模型目录由 `INTENT_MACBERT_MODEL_DIR` 指定。

### 7. 安全、预算与可观测性
- 输入 Prompt 注入防护（`prompt_guard.py`）与 PII 脱敏；Redis Lua 原子令牌桶多层限流（用户/会话/IP/租户）；JWT + 刷新令牌轮换与 `API_KEYS` 双认证；本地 `API_KEYS` 为空时全接口放开（仅限开发）。
- **Token 预算前置预检**：按用户隔离账本，超额请求在跑意图/RAG/LLM（原先白耗 5~7 秒最后报英文错）之前直接返回中文提示并发送完整 SSE `done` 帧。
- LLM Gateway：多模型路由、Fallback 链、熔断器、Token 预算预占与结算、精确/Redis 缓存、重试。
- 可观测与自改进：Prometheus 指标（`/api/metrics`）、OpenTelemetry Trace、Trace 回放；用户反馈（`/api/feedback`、评分 `/api/rating`、点踩 `/api/reaction`）、Prompt Registry 版本化 + 影子评测 + 人工审批发布（`/api/admin/prompts/*`）。

## 快速开始

### 依赖与约束
- Python 3.11+、Node.js 18+。
- **PostgreSQL 16 + pgvector（强依赖，Checkpointer 必需）**。
- Redis（推荐用于多 worker 共享限流/缓存/预算；不可达时按配置降级）。
- 一个 OpenAI 兼容 LLM 服务（`.env.example` 默认指向本地 `http://127.0.0.1:8080/v1`，也可填云端 API）。
- 向量检索需要 Embedding 服务（示例默认 SiliconFlow `Qwen/Qwen3-Embedding-8B`）；无向量服务时可设 `RAG_BACKEND=tfidf` 使用本地词项检索兜底。

### 1. 启动基础设施

```bash
# PostgreSQL + pgvector
docker run -d --name cs-postgres \
  -e POSTGRES_USER=langgraph -e POSTGRES_PASSWORD=change-me -e POSTGRES_DB=langgraph \
  -p 5432:5432 pgvector/pgvector:pg16

# Redis（可选但推荐）
docker run -d --name cs-redis -p 6379:6379 redis:7-alpine
```

### 2. 安装依赖与配置

```bash
git clone https://github.com/zhu-weiyuan/langgraph-customer-service-agent.git
cd langgraph-customer-service-agent

python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.lock.txt

cp .env.example .env
```

编辑 `.env` 至少确认以下项与上面的容器一致：

```dotenv
DATABASE_URL=postgresql://langgraph:change-me@127.0.0.1:5432/langgraph
POSTGRES_DSN=postgresql://langgraph:change-me@127.0.0.1:5432/langgraph
PG_DSN=postgresql://langgraph:change-me@127.0.0.1:5432/langgraph
RAG_PG_DSN=postgresql://langgraph:change-me@127.0.0.1:5432/langgraph
OPENAI_BASE_URL=http://127.0.0.1:8080/v1
OPENAI_API_KEY=sk-your-key
API_KEYS=          # 本地留空免鉴权；生产必须设置
```

初始化运行时 PostgreSQL 表，并按 `migrations/README.md` 应用其余迁移（含 `007_knowledge_graph.sql`、`009_phone_catalog.sql`；可选同步机型到数据库 `python scripts/sync_phone_catalog.py`，不同步时自动用 JSON 快照）：

```bash
python scripts/init_runtime_postgres.py
```

### 3. 启动后端与前端

```bash
# 后端（默认端口 7860）
uvicorn app_fastapi:app --host 127.0.0.1 --port 7860

# 前端（另一个终端，5173 端口）
cd frontend
npm install
BACKEND_URL=http://127.0.0.1:7860 npm run dev
```

> Windows 仓库里也有 `start_all.bat` 一键脚本，但其中写死了作者本机绝对路径（`C:\Users\Administrator\...`），跨机器请使用上面的通用命令。

验证与调用：

```bash
curl http://127.0.0.1:7860/api/health
curl http://127.0.0.1:7860/api/catalog/meta

# 非流式对话
curl -X POST http://127.0.0.1:7860/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"REDMI Note 系列电池容量大概多少？","stream":false}'

# SSE 流式对话
curl -N -X POST http://127.0.0.1:7860/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"你好","stream":true}'
```

---

## 评测与有用性论证（含正负向真实结果）

### 口径纪律
1. **检索指标分母只含检索样本**：主审计集 `eval/rag_audit_retrieval_v1.jsonl` 共 **120 题**（5 个难度/对抗层 × 24 题：A 模板规格、B 释义低词汇重叠、C 近邻型号混淆、D 多维度复合、E 政策与否定）。非检索对抗集 `eval/rag_audit_nonrag_v1.jsonl`（**24 条**：闲聊情绪、带关键词 OOD、无关键词 OOD、虚构型号陷阱各 6 条）**绝不混入检索 HitRate 分母**，单独报告“误注入率”。
2. **意图四分类指标不含 OOD/拒答**：`eval/intent_generalization_v6_clean.jsonl`（403 条，四类标签）已从数据层剔除旧版 `ood_rejection` 层；OOD 表现单独做诊断，不算“分类准确率”。
3. **难样本不注水**：`intent_hard_audit_20261225.json` 对旧评测 18 条标 `difficulty=hard` 的样本逐条核查，只有 **11 条真难**，其余为普通直白查询（4）、带明显关键词（2）、标签争议（1），另有字段不一致样本。本 README 不把关键词简单句包装成 hard 提升幅度。

### A. 型号身份门成对消融（2026-12-26 实测）
复现：`python scripts/eval_model_identity_gate_ablation.py`；报告：`model_identity_gate_ablation_20261226.json`。

| 测试项（分母） | OFF（关闭门） | ON（开启门） | 结论 |
|---|---:|---:|---|
| 虚构型号陷阱上下文非空率（6 题，`part3` 同口径成对） | 100% | **0%** | 原先把相近真机参数喂给虚构型号，加门后全部拦截 |
| 其他非检索题上下文非空率（闲聊情绪 / 带关键词 OOD / 无关键词 OOD，各 6 题） | 0% / 0% / 0% | 0% / 0% / 0% | 未误伤、未退化成乱检索 |
| 只给错误候选池时错误候选被放行率（83 例） | 96.39% | **38.55%** | 大幅阻断错型号证据；仍有少量通过见下方限制 |
| 只给兄弟机型卡时凭兄弟卡放行率（24 例） | 100% | **0%** | 给正确卡时通过率仍为 **100%**（0 误拒） |
| 31 个真实机型卡金标事实包含率（31 条，`part2`） | 100% | **100%** | 正常机型查询零丢失 |
| 120 题最终交付精确型号事实命中率（`full_delivered_exact_model_fact`） | 92.50% | **92.50%** | 最终交付精确事实零损失 |
| 初筛候选池纯门通过率（120 题，`pool` 级） | 97.50% | 94.17% | **诚实代价**：非金标候选被多拦 4 例（上下文变化 4 例，未丢 gold） |

- 门纯计算开销均值 **0.487 ms/次**（正则与别名集合匹配，无额外 LLM 调用）。

### B. RAG 组件消融：谁有用、谁冗余？（120 题）
复现：`python scripts/eval_rag_component_ablation.py` / `recompute_ablation_v2_matcher.py`；报告：`final_consolidated_ablation_tables.json`（统一 v2 事实匹配器口径）。

| 对照臂 | exact@1 | exact@5 | ctx_fact_hit@5 | 上下文均值字符 | 有用性结论 |
|---|---:|---:|---:|---:|---|
| `prod_full`（基线） | 54.17% | 95.00% | 96.67% | 4466 | — |
| `no_rerank_rrf_clean`（去掉重排） | **47.50%** | 91.67% | 95.00% | 4465 | **重排有用**：贡献 exact@1 +6.67pp、exact@5 +3.33pp |
| `rerank_win_10`（重排窗口 24 → 10） | 55.00% | 95.83% | 96.67% | 4459 | **保精度省延迟**：独立延迟基准（每组 12 次）远程重排 p50 从 **1283.7ms 降到 792.2ms**，均值从 1746.7ms 降到 **840.4ms（-52%）** |
| `no_model_boost`（去型号加权） | 63.33% | 91.67% | 95.00% | 4461 | **反直觉负收益项**：去掉型号加权 exact@1 反而更高，说明旧型号加权干扰了精确排首位（exact@5 也下降，需按指标而非直觉取舍） |
| `backfill_off_only` / `no_gates_and_backfill` | 54.17% | 95.00% | 96.67% | 4465 | **几乎零触发的冗余**：回填触发率 `backfill_rate = 0%`，关掉后指标完全不变，后续已做分数解耦与门控清理 |
| `no_parent_map`（去父块映射） | 53.33% | **92.50%** | 94.17% | **2586** | **父块映射有用**：虽然能省 42% 上下文字符，但 exact@5 掉 2.5pp、ctx 命中掉 2.5pp，不为省 token 删除 |
| `no_catalog_prepend`（去机型卡前置） | 54.17% | 93.33% | 96.67% | 4498 | 机型卡前置对 exact@5 有 +1.67pp 小幅正贡献 |

### C. 图谱证据监督器：诚实对比（clean 120 题）
复现：`python scripts/eval_postfix_verification.py`；报告：`postfix_rag_verification_clean_20261225-212003.json`。

| 图谱臂 | ctx_fact_hit@5 | exact@1 | exact@5 | 兄弟机噪声率 `sibling_only` | Top5 平均图谱块数 |
|---|---:|---:|---:|---:|---:|
| `graph_off`（关图谱） | **95.83%** | **54.17%** | **95.00%** | **0.83%** | 0 |
| `graph_on_supervisor`（监督器早停） | 91.67% | 54.17% | 85.00% | 6.67% | 1.39 |
| `graph_on_fixed2hop`（固定 2 跳） | 87.50% | 54.17% | 81.67% | 5.83% | 1.80 |

**诚实结论（不夸大图谱）**：
- 监督器相对盲目固定 2 跳，确实**减少了注入的图谱块数**（1.39 vs 1.80）并**缓解了命中率下滑**（ctx_fact_hit@5 91.67% vs 87.50%，exact@5 85.0% vs 81.67%），早停与相关性过滤是有效的。
- 但在当前纯规格参数类检索集上，**开启图谱（无论哪种模式）仍不如 `graph_off`**，且兄弟机噪声率更高。最终交付口径下开/关图谱身份门的精确事实命中率均为 92.5%（因 Top5 预留名额与门控限制）。因此当前定位是：图谱作为关系证据补充可用但默认不强依赖，后续需改进图谱证据与主检索的融合排序才能谈净增益。

### D. 意图识别：TF-IDF+LR vs MacBERT 差距与代价
复现：`python scripts/eval_tfidf_lr_vs_macbert.py`；报告：`tfidf_lr_vs_macbert_20261226.json`。四分类标签为 `consult / chat / complaint / ending`，**不含拒答/OOD**。训练/验证/测试划分（315 / 40 / 48）随仓库放在 `eval/splits/intent_macbert_v7_clean/`，重叠扣除对照集在 `eval/splits/intent_macbert_v3/`；脚本内 `ood_v1.jsonl` 仅用于 OOD 强制分类诊断，不参与四分类准确率计算。

| 测试子集 | TF-IDF+LR Acc（Macro-F1） | 旧 MacBERT Acc（Macro-F1） | 新 MacBERT（clean v7）Acc（Macro-F1） | 新 MacBERT 比 TF-IDF 差距 |
|---|---:|---:|---:|---:|
| `v7_test_48`（48 题；注意其中 19 题与旧 checkpoint 训练/验证集重叠） | 83.33%（0.837） | 87.50%（0.873） | **95.83%**（0.958） | **+12.50 个百分点** |
| `common_unseen_clean_29`（29 题，剔除与新旧训练/验证集重叠的干净未见过子集） | 86.21%（0.820） | 86.21%（0.816） | **93.10%**（0.889） | **+6.89 个百分点** |

**精度之外的代价与负向发现（必须一起看）**：
- **体积与延迟差约 2~3 个数量级**：TF-IDF+LR 模型仅 **0.35 MB**，CPU 推理 p50 **0.67 ms**（p95 1.28 ms）；新 MacBERT checkpoint **390.68 MB**，GPU p50 **17.29 ms**，CPU p50 **55.67 ms**（p95 122.53 ms）。
- **MacBERT 的 softmax 置信度不能拿来拦 OOD**：在单独 31 条 OOD 强制分类诊断中（不计入上面四分类准确率），新 MacBERT 的 OOD 平均最大置信度高达 **0.906**，阈值 `<0.5` 对 OOD 的拦截率为 **0%**（即把域外全自信地判成 `consult/chat`）。TF-IDF 虽 OOD 拦截率较高（`<0.5` 时 64.5%），但会误伤 27.6% 域内样本。这正是**不把 OOD 塞进四分类、也不靠分类器置信度软阈值做拒答**的原因。

### 单元测试、覆盖率与 CI
CI（`.github/workflows/ci.yml`，已固定 `ruff==0.15.0` 避免新版 lint 规则漂移）在 Python 3.11 / 3.12 上执行：
- `ruff check .`（当前仓库 0 告警通过）
- `pytest tests/ -q -m "not integration" --no-header --cov=agent --cov-report=term --cov-fail-under=50`（纯单测，不依赖外部服务；连接真实 PostgreSQL 的测试标了 `@pytest.mark.integration`）

GitHub Actions 远端 CI 实测（Ubuntu，提交 `6317cd1`，run [51914438607](https://github.com/zhu-weiyuan/langgraph-customer-service-agent/actions/runs/51914438607)）：

| 矩阵 | `ruff check .` | 非集成 pytest | `agent` 总覆盖率 |
| --- | --- | --- | --- |
| Python 3.11 | All checks passed | **672 passed, 12 skipped, 6 deselected** | **59.30%**（门槛 50%） |
| Python 3.12 | All checks passed | **672 passed, 12 skipped, 6 deselected** | **59.31%**（门槛 50%） |

> 口径说明：本地 Windows 带 `.env` 全量跑为 `673 passed, 11 skipped, 6 deselected`、覆盖率 `60.03%`（1 项用例随本地环境变量配置跳过/执行差异，均通过）。当前仓库的 GitHub `push` 事件未自动触发 Actions（工作流 `state=active`、分支过滤配置正确），因此 `ci.yml` 额外开启了 `workflow_dispatch` 手动触发入口，每次推送后可在 Actions 页手动触发核验。`requirements.lock.txt` 已补齐 `opentelemetry-*` 与 `pytest-asyncio`，测试直接读取的 `eval/golden_set_generalization_v*.jsonl` 等评测集也已入库，干净 clone 即可复现单测。

前端验证（本地实测通过）：

```bash
cd frontend
npm run build     # Vite 生产构建通过
npm run test:sse  # SSE 分帧/CRLF/多行 data 解析测试 3/3 通过
```

## 关键目录结构

```text
langgraph-customer-service-agent/
├── app_fastapi.py                 # FastAPI 主入口、/api/chat SSE、认证/限流/预算装配、机型目录 API
├── agent/
│   ├── graph.py / nodes.py        # LangGraph 6 节点状态机与 PostgreSQL Checkpointer
│   ├── intent_classifier.py       # MacBERT 在线四分类（低置信回退 LLM）
│   ├── rag_backend.py             # Hybrid RAG 后端选择、召回/重排/卡片注入编排
│   ├── agentic_rag.py             # Agentic 检索、充分性判断与型号身份门 grounding
│   ├── graph_supervisor.py        # 图谱证据充分性监督器（早停 + ≤2 补跳 + 噪声过滤）
│   ├── knowledge_chunking.py      # 结构化知识重切
│   ├── phone_catalog.py           # 机型目录查询/筛选（PG 表 + JSON 快照兜底）与卡片证据构造
│   ├── sentiment.py / voice.py    # 情感分析与语音 ASR/TTS WebSocket
│   └── llm_gateway.py             # 模型网关：路由、预算、熔断、缓存、Fallback
├── frontend/src/                  # Vue3 + Pinia：玻璃拟态主题、DeviceCatalogView 机型目录等
├── knowledge/                     # 产品知识库与近一年小米/REDMI 机型 Markdown 知识
├── data/phone_catalog.json        # 31 款机型结构化快照（随仓库分发）
├── migrations/                    # 001~009 PostgreSQL / pgvector / 图谱 / 机型表迁移
├── eval/                          # 意图规范、评测集（jsonl）与评测脚本
├── scripts/                       # 重建索引、同步机型库、消融与复评脚本
└── tests/                         # 纯单测（CI 口径）与 integration 标记测试
```

## 已知限制（如实说明）

- **强依赖 PostgreSQL**：Checkpointer 不允许内存降级；本地单机不装 Postgres 无法直接跑通完整图执行。
- **MacBERT 模型权重不入库**：仓库只含训练与评测脚本，默认后端是 `llm`；需自行训练（`eval/train_intent_macbert_balanced.py`）后配置 `INTENT_CLASSIFIER_BACKEND=macbert` 与 `INTENT_MACBERT_MODEL_DIR`。且如前文实测，不能靠其 softmax 置信度拦截 OOD。
- **型号身份门的残余误放行**：在“只给错误候选池”的 83 例极限对抗里，开启门后仍有 38.55% 被放行（部分命中是切片标题与文本组合中的共现字符串，或查询未提取出明确型号 token），因此它是必要的 grounding 约束而非 100% 幻觉保证。
- **图谱对纯规格问答尚未形成净增益**（见消融 C 节）；重排远程接口延迟受外部服务波动影响。
- **价格是可追溯快照而非实时成交价**；活动价、国补与地区渠道政策以结算页为准。
