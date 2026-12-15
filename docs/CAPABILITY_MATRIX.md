# 智能客服能力矩阵与接入边界

本文把当前工程能力对应到“智能客服 / RAG / Multi-Agent / AGV 集成”岗位要求。它区分了**已在本地工程中运行**、**已有安全适配层但需要业务系统接入**、以及**上线前仍需建设**三种状态，避免把 Mock 或协议骨架误当成生产能力。

## 1. 岗位要求对应关系

| 岗位能力 | 当前实现 | 状态 | 核心代码 |
|---|---|---|---|
| 意图理解 | 规则优先 + LLM JSON 兜底；中文意图、情绪、槽位识别；错误时保守降级 | 已运行 | `agent/nodes.py`、`agent/domain/intent_parser.py` |
| 多轮对话管理 | LangGraph 状态图、PostgreSQL Checkpointer、会话与消息持久化、上下文压缩、满意度/转人工路由 | 已运行 | `agent/graph.py`、`agent/runner.py`、`agent/context_assembler.py` |
| 文本生成与真流式 | LLM Gateway 统一路由，SSE token 流、TTFT/总延迟/用量观测，刷新后从 PostgreSQL 恢复会话 | 已运行 | `agent/llm_gateway.py`、`app_fastapi.py`、`frontend/src/stores/chat.ts` |
| 问题推荐 | 依据当前意图、知识来源和会话状态生成可点击的后续问题 | 已运行 | `agent/recommendations.py` |
| RAG | PostgreSQL + pgvector，向量/全文双路召回、RRF、重排、父子块、查询缓存、Token 预算、坏例评测 | 已运行 | `agent/pgvector_hybrid.py`、`agent/hybrid_rag.py`、`agent/agentic_rag.py` |
| 知识图谱增强 | 从知识库 child chunk 构建实体/关系/证据；图谱只补充有来源证据的检索结果 | 已运行 | `agent/knowledge_graph.py`、`migrations/007_knowledge_graph.sql` |
| Multi-Agent | 确定性协调计划：分诊、知识、运维、安全角色；写操作不会丢失确认要求 | 已运行（非自治 swarm） | `agent/multi_agent.py` |
| AGV 对话与指令 | AGV 领域意图、槽位解析、Mock 工具、只读查询、写操作两阶段确认与审计 | 已运行于 Mock / 适配层 | `agent/domain/`、`agent/agv/`、`migrations/006_agv_tools_and_audit.sql` |
| 语音输入输出 | WebSocket 会话、PCM16 帧限制、VAD、ASR/TTS adapter 接口和安全边界 | 协议与适配层已运行；未绑定真实语音供应商 | `agent/voice.py` |
| 模型网关 | 多模型路由、fallback、熔断、限流、Token 预算、缓存、成本和流式观测 | 已运行 | `agent/llm_gateway.py`、`config/model_registry.json` |
| 评测闭环 | RAG / 意图 / 情绪数据集、真实模型评测、坏例分析、Shadow Eval、反馈驱动 Prompt 灰度与回退 | 已运行 | `eval/`、`agent/shadow_eval.py`、`agent/prompt_registry.py` |

## 2. 一条文本消息的完整链路

```text
Vue 输入
  → access JWT（过期时用 HttpOnly refresh cookie 换新 access token）
  → FastAPI 鉴权、会话归属检查
  → Redis 四层限流 + 并发闸门
  → runner 建立含 tenant_id 的 LangGraph 初始状态
  → 意图 / 情绪 / 槽位识别，必要时生成 Multi-Agent 协调计划
  → pgvector 混合 RAG（向量 + 全文 + RRF + rerank）
  → 有来源证据的知识图谱补强
  → Context Assembler（历史、长期记忆、RAG、Token 预算）
  → LLM Gateway（路由、熔断、fallback、缓存、成本与延迟）
  → SSE 持续推送 token，Vue 边收边渲染
  → PostgreSQL 持久化消息、会话、长期记忆、反馈、观测和审计
  → 刷新页面后重新读取 PostgreSQL 中的会话与消息
```

## 3. AGV 安全执行模型

AGV 的读操作可以直接查询；**任何可能改变现场状态的操作都不能由模型直接执行**：

```text
用户请求写操作
  → prepare：解析 AGV 编号、站点、动作和风险，展示影响说明
  → confirm：用户在界面明确确认
  → execute：工具适配器调用 FMS / WMS / MES 等业务系统
  → audit：写入操作者、参数、结果、时间和关联会话
```

当前工程中的 AGV adapter 默认是 Mock，用于验证对话流程、权限边界和审计链。接入真实系统时，必须增加：服务账号与最小权限、操作幂等键、设备状态二次校验、超时/重试策略、回调对账、紧急停止流程和现场权限审批。**不要把 Mock 成功响应视为真实 AGV 已执行。**

## 4. 语音能力的真实边界

`agent/voice.py` 已经定义了音频帧、VAD、ASR、TTS 和 WebSocket 会话边界，目的在于让语音输入复用现有文本客服主链路，而不是另起一套对话系统。

要达到“负责语音、指令识别模型优化和维护”的岗位要求，还需要完成真实语音闭环：

1. 选定并接入 ASR / TTS（本地或云厂商），处理热词、数字、AGV 编号、工位号和噪声场景；
2. 建立录音授权、脱敏、标注、训练/微调、离线评测和线上 A/B 实验；
3. 监控字错率（WER/CER）、端到端延迟、打断率、指令澄清率和危险指令拦截率；
4. 对关键写操作保留“语音识别文本 + 用户二次确认”，不要以声纹/ASR 结果单独授权执行。

## 5. 上线前还应建设的能力

### 业务集成

- 实现真实 FMS / WMS / MES / AGV 厂商 adapter，并为每个工具约定输入、输出、错误码、幂等与回调；
- 为租户、工厂、产线、角色建立 RBAC/ABAC；高风险操作启用工单审批；
- 让知识图谱实体与业务主数据（设备、站点、错误码、SOP、备件）定期同步，并提供运营校正后台。

### 可靠性与质量

- 在 CI 中固定运行纯单元测试、检索评测和回归 bad case；在受控环境定期运行真实 LLM 评测；
- 为 RAG 加入来源覆盖率、引用正确率、拒答正确率、答案忠实度等线上告警；
- 为语音与 AGV 工具增加契约测试、沙箱、故障注入和演练；
- 推出前完成容量规划、压测、数据库备份恢复、Redis 失效演练、灰度与回滚预案。

## 6. 推荐学习顺序

1. **先跑通文本主链路**：`app_fastapi.py` → `agent/runner.py` → `agent/graph.py` → `agent/nodes.py`；
2. **再理解数据与上下文**：`agent/runtime_db.py`、`agent/user_memory.py`、`agent/context_assembler.py`；
3. **深入 RAG**：`scripts/ingest_knowledge.py` → `agent/hybrid_rag.py` → `agent/pgvector_hybrid.py` → `agent/agentic_rag.py` → `agent/knowledge_graph.py`；
4. **学习模型可靠性工程**：`agent/llm_gateway.py`、`agent/circuit_breaker.py`、`agent/rate_limiter.py`、`agent/token_estimator.py`；
5. **学习业务智能体**：`agent/domain/` → `agent/agv/` → `agent/multi_agent.py` → `agent/voice.py`；
6. **最后学习质量闭环**：`eval/` → `agent/shadow_eval.py` → `agent/prompt_registry.py` → `agent/observability.py`。

每读完一个模块，都应先读同名或相邻的 `tests/` 回归用例：它们最直接说明系统对正确性、安全性和降级行为的要求。
