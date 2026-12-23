# 客服 Agent 代码地图

> 自动生成：`python tools/code_map.py`。分析范围：`app_fastapi.py` + `agent/**/*.py`，使用 Python 标准库 `ast` 做静态解析，不修改生产代码。

- 扫描模块数：68
- 入口路由：`POST /api/chat` @ `app_fastapi.py:1404`
- 图表文件：`module_layers.mmd`、`module_graph.mmd`、`chat_lifecycle.mmd`、`agent_nodes.mmd`
- 完整依赖附录：`module_layers_full.mmd`、`module_graph_full.mmd`（排查细节/循环依赖用）
- 机器可读结果：`code_map.json`

## 1. 模块依赖图：一眼看清分层

> 箭头 `A --> B` 表示 **A 依赖 B**。默认图只保留有架构解释力的主依赖；完整 41 条层间 import 边和全部核心模块边放在本节末尾的折叠块里，避免第一眼糊成一团。

主链分层概览（6 层，核心能力并排展示）：

```mermaid
flowchart TB
  API["1 入口 / API<br/>app_fastapi.py"]
  ORCH["2 执行编排<br/>runner · graph"]
  NODES["3 Agent 节点<br/>nodes.py"]
  subgraph CAP["4 核心能力"]
    direction LR
    RAG["检索 / RAG<br/>agentic_rag · rag_backend · pgvector"]
    LLM["模型网关<br/>llm_gateway"]
    MEM["记忆 / 业务<br/>memory · user_memory"]
  end
  INFRA["5 基础设施<br/>rate_limiter · task_queue · runtime_db"]
  OBS["6 观测性<br/>observability · metrics · tracing"]
  API --> ORCH
  API --> INFRA
  API --> OBS
  ORCH --> NODES
  ORCH --> OBS
  NODES --> RAG
  NODES --> LLM
  NODES --> MEM
  NODES --> INFRA
  RAG --> LLM
  MEM --> RAG
  MEM --> LLM
  OBS --> INFRA
  classDef apiLayer fill:#fde2e1,stroke:#6b7280,color:#111827;
  classDef orchLayer fill:#fff1d6,stroke:#6b7280,color:#111827;
  classDef nodeLayer fill:#fff9c4,stroke:#6b7280,color:#111827;
  classDef capLayer fill:#dcfce7,stroke:#6b7280,color:#111827;
  classDef infraLayer fill:#e0f2fe,stroke:#6b7280,color:#111827;
  classDef obsLayer fill:#fce7f3,stroke:#6b7280,color:#111827;
  class API apiLayer;
  class ORCH orchLayer;
  class NODES nodeLayer;
  class RAG,LLM,MEM capLayer;
  class INFRA infraLayer;
  class OBS obsLayer;
```

<details>
<summary>展开：核心模块主链（11 个最关键模块）</summary>

```mermaid
flowchart TB
  subgraph core_layer_0["入口/API"]
    m_app_fastapi["app_fastapi"]
  end
  subgraph core_layer_1["执行编排"]
    m_agent_runner["agent.runner"]
    m_agent_graph["agent.graph"]
  end
  subgraph core_layer_2["Agent 节点"]
    m_agent_nodes["agent.nodes"]
  end
  subgraph core_layer_3["检索/RAG"]
    m_agent_agentic_rag["agent.agentic_rag"]
    m_agent_rag_backend["agent.rag_backend"]
    m_agent_pgvector_hybrid["agent.pgvector_hybrid"]
  end
  subgraph core_layer_4["模型网关"]
    m_agent_llm_gateway["agent.llm_gateway"]
  end
  subgraph core_layer_5["记忆/业务"]
    m_agent_memory["agent.memory"]
  end
  subgraph core_layer_7["观测性"]
    m_agent_observability["agent.observability"]
  end
  subgraph core_layer_6["基础设施"]
    m_agent_rate_limiter["agent.rate_limiter"]
  end
  m_agent_agentic_rag --> m_agent_rag_backend
  m_agent_graph --> m_agent_nodes
  m_agent_nodes --> m_agent_agentic_rag
  m_agent_nodes --> m_agent_llm_gateway
  m_agent_nodes --> m_agent_memory
  m_agent_rag_backend --> m_agent_pgvector_hybrid
  m_agent_runner --> m_agent_graph
  m_agent_runner --> m_agent_llm_gateway
  m_agent_runner --> m_agent_nodes
  m_app_fastapi --> m_agent_llm_gateway
  m_app_fastapi --> m_agent_memory
  m_app_fastapi --> m_agent_observability
  m_app_fastapi --> m_agent_rate_limiter
  m_app_fastapi --> m_agent_runner
```
</details>

<details>
<summary>展开：完整细粒度依赖图（完整层间边 + 32 个核心模块）</summary>

完整层间依赖（每个数字 = 实际内部 import 条数）：

```mermaid
flowchart LR
  layer_0["入口/API"]
  layer_1["执行编排"]
  layer_2["Agent 节点"]
  layer_3["检索/RAG"]
  layer_4["模型网关"]
  layer_5["记忆/业务"]
  layer_6["基础设施"]
  layer_7["观测性"]
  layer_8["工具/领域"]
  layer_9["其他"]
  layer_2 -->|"3"| layer_9
  layer_2 -->|"1"| layer_6
  layer_2 -->|"3"| layer_8
  layer_2 -->|"4"| layer_1
  layer_2 -->|"2"| layer_3
  layer_2 -->|"1"| layer_4
  layer_2 -->|"1"| layer_7
  layer_2 -->|"4"| layer_5
  layer_0 -->|"2"| layer_9
  layer_0 -->|"7"| layer_6
  layer_0 -->|"2"| layer_8
  layer_0 -->|"2"| layer_1
  layer_0 -->|"1"| layer_3
  layer_0 -->|"1"| layer_4
  layer_0 -->|"4"| layer_7
  layer_0 -->|"5"| layer_5
  layer_9 -->|"1"| layer_8
  layer_9 -->|"1"| layer_3
  layer_6 -->|"1"| layer_9
  layer_6 -->|"2"| layer_1
  layer_6 -->|"1"| layer_7
  layer_6 -->|"2"| layer_5
  layer_8 -->|"2"| layer_9
  layer_8 -->|"1"| layer_6
  layer_1 -->|"2"| layer_2
  layer_1 -->|"5"| layer_8
  layer_1 -->|"4"| layer_4
  layer_1 -->|"3"| layer_7
  layer_3 -->|"2"| layer_9
  layer_3 -->|"1"| layer_6
  layer_3 -->|"2"| layer_4
  layer_4 -->|"1"| layer_8
  layer_4 -->|"1"| layer_7
  layer_7 -->|"2"| layer_9
  layer_7 -->|"3"| layer_6
  layer_7 -->|"1"| layer_8
  layer_7 -->|"2"| layer_3
  layer_7 -->|"2"| layer_4
  layer_5 -->|"1"| layer_9
  layer_5 -->|"3"| layer_6
  layer_5 -->|"2"| layer_3
  layer_5 -->|"2"| layer_4
  classDef style_0 fill:#fde2e1,stroke:#6b7280,color:#111827;
  class layer_0 style_0;
  classDef style_1 fill:#fff1d6,stroke:#6b7280,color:#111827;
  class layer_1 style_1;
  classDef style_2 fill:#fff9c4,stroke:#6b7280,color:#111827;
  class layer_2 style_2;
  classDef style_3 fill:#dcfce7,stroke:#6b7280,color:#111827;
  class layer_3 style_3;
  classDef style_4 fill:#dbeafe,stroke:#6b7280,color:#111827;
  class layer_4 style_4;
  classDef style_5 fill:#ede9fe,stroke:#6b7280,color:#111827;
  class layer_5 style_5;
  classDef style_6 fill:#e0f2fe,stroke:#6b7280,color:#111827;
  class layer_6 style_6;
  classDef style_7 fill:#fce7f3,stroke:#6b7280,color:#111827;
  class layer_7 style_7;
  classDef style_8 fill:#e5e7eb,stroke:#6b7280,color:#111827;
  class layer_8 style_8;
  classDef style_9 fill:#f3f4f6,stroke:#6b7280,color:#111827;
  class layer_9 style_9;
```

完整核心模块依赖：

```mermaid
flowchart TB
  subgraph layer_0["入口/API"]
    m_app_fastapi["app_fastapi"]
  end
  subgraph layer_1["执行编排"]
    m_agent_runner["agent.runner"]
    m_agent_graph["agent.graph"]
    m_agent_state["agent.state"]
    m_agent_context_assembler["agent.context_assembler"]
    m_agent_context_compaction["agent.context_compaction"]
    m_agent_summary["agent.summary"]
  end
  subgraph layer_2["Agent 节点"]
    m_agent_nodes["agent.nodes"]
  end
  subgraph layer_3["检索/RAG"]
    m_agent_agentic_rag["agent.agentic_rag"]
    m_agent_rag_backend["agent.rag_backend"]
    m_agent_pgvector_hybrid["agent.pgvector_hybrid"]
    m_agent_knowledge_graph["agent.knowledge_graph"]
  end
  subgraph layer_4["模型网关"]
    m_agent_llm_gateway["agent.llm_gateway"]
    m_agent_llm_client["agent.llm_client"]
  end
  subgraph layer_5["记忆/业务"]
    m_agent_memory["agent.memory"]
    m_agent_user_memory["agent.user_memory"]
    m_agent_recommendations["agent.recommendations"]
    m_agent_recommendations_llm["agent.recommendations_llm"]
    m_agent_sentiment["agent.sentiment"]
  end
  subgraph layer_6["基础设施"]
    m_agent_rate_limiter["agent.rate_limiter"]
    m_agent_task_queue["agent.task_queue"]
    m_agent_worker["agent.worker"]
    m_agent_runtime_db["agent.runtime_db"]
    m_agent_redis_cache["agent.redis_cache"]
    m_agent_background_queue["agent.background_queue"]
    m_agent_auth["agent.auth"]
  end
  subgraph layer_7["观测性"]
    m_agent_observability["agent.observability"]
    m_agent_metrics["agent.metrics"]
    m_agent_tracing["agent.tracing"]
  end
  subgraph layer_8["工具/领域"]
    m_agent_tool_registry["agent.tool_registry"]
    m_agent_domain_intent_parser["agent.domain.intent_parser"]
    m_agent_domain_command_policy["agent.domain.command_policy"]
  end
  m_agent_agentic_rag --> m_agent_knowledge_graph
  m_agent_agentic_rag --> m_agent_llm_client
  m_agent_agentic_rag --> m_agent_rag_backend
  m_agent_context_compaction --> m_agent_llm_client
  m_agent_context_compaction --> m_agent_llm_gateway
  m_agent_graph --> m_agent_nodes
  m_agent_graph --> m_agent_state
  m_agent_graph --> m_agent_tracing
  m_agent_knowledge_graph --> m_agent_runtime_db
  m_agent_llm_client --> m_agent_llm_gateway
  m_agent_llm_gateway --> m_agent_metrics
  m_agent_memory --> m_agent_auth
  m_agent_memory --> m_agent_runtime_db
  m_agent_metrics --> m_agent_runtime_db
  m_agent_nodes --> m_agent_agentic_rag
  m_agent_nodes --> m_agent_context_assembler
  m_agent_nodes --> m_agent_context_compaction
  m_agent_nodes --> m_agent_domain_command_policy
  m_agent_nodes --> m_agent_domain_intent_parser
  m_agent_nodes --> m_agent_llm_gateway
  m_agent_nodes --> m_agent_memory
  m_agent_nodes --> m_agent_metrics
  m_agent_nodes --> m_agent_recommendations
  m_agent_nodes --> m_agent_sentiment
  m_agent_nodes --> m_agent_summary
  m_agent_nodes --> m_agent_task_queue
  m_agent_nodes --> m_agent_user_memory
  m_agent_observability --> m_agent_metrics
  m_agent_observability --> m_agent_runtime_db
  m_agent_rag_backend --> m_agent_pgvector_hybrid
  m_agent_recommendations_llm --> m_agent_llm_gateway
  m_agent_runner --> m_agent_graph
  m_agent_runner --> m_agent_llm_gateway
  m_agent_runner --> m_agent_metrics
  m_agent_runner --> m_agent_nodes
  m_agent_runner --> m_agent_tracing
  m_agent_sentiment --> m_agent_llm_client
  m_agent_summary --> m_agent_llm_client
  m_agent_task_queue --> m_agent_metrics
  m_agent_user_memory --> m_agent_pgvector_hybrid
  m_agent_worker --> m_agent_memory
  m_agent_worker --> m_agent_runner
  m_agent_worker --> m_agent_summary
  m_agent_worker --> m_agent_task_queue
  m_agent_worker --> m_agent_user_memory
  m_app_fastapi --> m_agent_auth
  m_app_fastapi --> m_agent_background_queue
  m_app_fastapi --> m_agent_context_compaction
  m_app_fastapi --> m_agent_llm_gateway
  m_app_fastapi --> m_agent_memory
  m_app_fastapi --> m_agent_metrics
  m_app_fastapi --> m_agent_observability
  m_app_fastapi --> m_agent_rate_limiter
  m_app_fastapi --> m_agent_recommendations
  m_app_fastapi --> m_agent_recommendations_llm
  m_app_fastapi --> m_agent_runner
  m_app_fastapi --> m_agent_runtime_db
  m_app_fastapi --> m_agent_task_queue
  m_app_fastapi --> m_agent_user_memory
  classDef style_0 fill:#fde2e1,stroke:#6b7280,color:#111827;
  class m_app_fastapi style_0;
  classDef style_1 fill:#fff1d6,stroke:#6b7280,color:#111827;
  class m_agent_runner,m_agent_graph,m_agent_state,m_agent_context_assembler,m_agent_context_compaction,m_agent_summary style_1;
  classDef style_2 fill:#fff9c4,stroke:#6b7280,color:#111827;
  class m_agent_nodes style_2;
  classDef style_3 fill:#dcfce7,stroke:#6b7280,color:#111827;
  class m_agent_agentic_rag,m_agent_rag_backend,m_agent_pgvector_hybrid,m_agent_knowledge_graph style_3;
  classDef style_4 fill:#dbeafe,stroke:#6b7280,color:#111827;
  class m_agent_llm_gateway,m_agent_llm_client style_4;
  classDef style_5 fill:#ede9fe,stroke:#6b7280,color:#111827;
  class m_agent_memory,m_agent_user_memory,m_agent_recommendations,m_agent_recommendations_llm,m_agent_sentiment style_5;
  classDef style_6 fill:#e0f2fe,stroke:#6b7280,color:#111827;
  class m_agent_rate_limiter,m_agent_task_queue,m_agent_worker,m_agent_runtime_db,m_agent_redis_cache,m_agent_background_queue,m_agent_auth style_6;
  classDef style_7 fill:#fce7f3,stroke:#6b7280,color:#111827;
  class m_agent_observability,m_agent_metrics,m_agent_tracing style_7;
  classDef style_8 fill:#e5e7eb,stroke:#6b7280,color:#111827;
  class m_agent_tool_registry,m_agent_domain_intent_parser,m_agent_domain_command_policy style_8;
  classDef style_9 fill:#f3f4f6,stroke:#6b7280,color:#111827;
```
</details>

### 模块耦合速览

被依赖最多（fan-in）：


依赖最多（fan-out）：


循环依赖（AST 静态检测）：
- 未发现模块级循环依赖（只统计直接 import）。

## 2. `/api/chat` 请求生命周期

主链路（SSE 为默认真实路径，JSON 也在图中标出）：

```mermaid
sequenceDiagram
autonumber
participant C as Client
participant MW as HTTP Middleware
participant API as FastAPI chat()
participant RL as Redis RateLimiter
participant TR as TraceSession
participant R as agent.runner
participant G as Async StateGraph
participant N as Async Nodes
participant RAG as Agentic RAG
participant LLM as LLMGateway
participant MEM as PostgreSQL / Redis
participant TW as AsyncTraceWriter

C->>MW: POST /api/chat
MW->>MW: observe_request bind request_id + HTTP metrics
MW->>MW: authenticate_request resolve user / tenant
MW->>API: chat(request, ChatRequest)
API->>API: _guard_chat empty / length / prompt scan
API->>API: resolve session_id, memory_user_id, tenant_id
API->>MEM: _owns_session via asyncio.to_thread
API->>RL: await limiter.acquire five buckets via Lua
alt Redis unavailable
  RL->>RL: fail-closed local 50 percent limiter
end
API->>API: idempotency_key_from_headers (passed to Gateway; process-local)
API->>TR: TraceSession add request_start
API->>API: _enqueue_implicit_signal bounded queue
alt payload.stream = false
  API->>RL: async with limiter.concurrency
  API->>R: _run_with_overflow_retry then runner.run
  R->>G: graph.ainvoke(state, config=thread_id)
else payload.stream = true
  API-->>C: StreamingResponse _chat_sse
  API->>RL: async with limiter.concurrency
  API->>R: runner.run_stream
  R-->>API: progress analyzing frame
  API-->>C: data: progress analyzing
  R->>G: graph.astream(stream_mode=[messages, updates])
end

G->>N: aidentify_intent
N->>LLM: _acall_llm_json scene=intent_classification
LLM->>LLM: idempotency check -> gateway rate limit -> _route -> cache -> budget
LLM-->>N: JSON intent
N->>MEM: sentiment_analyze via asyncio.to_thread
N-->>G: intent, slots, emotion, command plan

G->>N: agenerate_reply
N->>RAG: build_reply_context via asyncio.to_thread
RAG->>RAG: get_compactor.maybe_compact -> ContextAssembler
RAG->>MEM: agentic_rag -> pgvector hybrid retrieve + rerank
RAG->>MEM: optional PostgresKnowledgeGraph.expand
RAG-->>N: context_messages + system_prompt + rag_info
N->>LLM: _acall_llm -> gateway.stream scene=chat
LLM-->>N: token / done events
N-->>R: token / telemetry via stream queue adapter
R-->>API: SSE frame progress / token
API-->>C: data: frame
N->>MEM: save_conversation INSERT history, UPSERT sessions
N->>MEM: schedule long-term memory extraction via asyncio.to_thread
N-->>G: AIMessage + bot_reply + rag_results

G->>N: agenerate_suggestions rules
G-->>R: final state updates
R-->>API: done frame with parsed result
API->>TW: finally await get_trace_writer().submit(trace) O(1) enqueue
TW->>MEM: background batch write Redis Stream / JSONL
API-->>C: SSE done event / JSON response
Note over LLM: idempotency store is process-local OrderedDict.<br/>Exact response cache is Redis when LLM_CACHE_BACKEND=redis.
Note over R,TW: /api/tasks is a separate Redis Streams + Agent Worker path.
```

关键代码位置与职责：

- **入口中间件**：`app_fastapi.observe_request` / `authenticate_request` — 绑定 request_id、记录 HTTP 指标、解析 user/tenant
- **聊天入口**：`app_fastapi.chat` — 输入校验、会话归属校验、五层令牌桶、TraceSession、SSE/JSON 分流
- **限流**：`agent.rate_limiter.RedisTokenBucketLimiter.acquire` — Redis Lua 原子检查 global/ip/tenant/user/session 五层；故障降级本地 50% fail-closed
- **并发闸门**：`RedisTokenBucketLimiter.concurrency` — `asyncio.Semaphore` 控制同时在途请求数
- **执行边界**：`agent.runner.run_stream` / `run` — 异步图走 `astream/ainvoke`；同步图回滚路径走专用线程池
- **图拓扑**：`agent.graph._build_core_graph` — START → identify_intent → generate_reply → generate_suggestions → 条件分支
- **上下文与 RAG**：`agent.nodes.build_reply_context` — 压缩 → agentic_rag → ContextAssembler → system prompt → token 预算
- **RAG 主链路**：`agent.agentic_rag.agentic_rag` — 默认 fast：pgvector 混合检索 + rerank + 可选知识图谱补证；低置信才 LLM 改写
- **模型网关**：`agent.llm_gateway.LLMGateway.stream` — 幂等检查 → 网关限流 → 场景路由 → 精确缓存 → 预算预占 → 熔断/重试/降级 → 结算
- **业务落库**：`agent.memory.save_conversation` — 写 `conversation_history`，UPSERT `sessions`，更新用户偏好
- **Trace**：`agent.observability.AsyncTraceWriter` — 请求路径只 `put_nowait`；后台批量写 Redis Stream / JSONL / 独立 Postgres，失败回退 JSONL

> 注意：当前 `/api/chat` 的 `X-Idempotency-Key` 是传给 `LLMGateway` 的**进程内**幂等缓存 `_idempotency: OrderedDict`，用于模型调用的结果回放；跨进程的精确响应缓存是 `ExactResponseCache`（`LLM_CACHE_BACKEND=redis` 时走 Redis）。HTTP 层并没有完整的 pending/冲突状态机。

## 3. Agent 节点调用表

拓扑结构：

```mermaid
flowchart TD
  START(["START"]) --> identify_intent["identify_intent<br/>意图/槽位/情感"]
  identify_intent --> generate_reply["generate_reply<br/>上下文 + RAG + LLM 流式"]
  generate_reply --> generate_suggestions["generate_suggestions<br/>规则推荐"]
  generate_suggestions -->|"ending = true"| check_satisfaction["check_satisfaction<br/>询问满意度"]
  generate_suggestions -->|"retry_count > 0"| finalize["finalize<br/>结束语/工单/标记已解决"]
  generate_suggestions -->|"否则"| END_NODE(["END"])
  check_satisfaction --> process_satisfaction["process_satisfaction<br/>规则+LLM 判定满意度"]
  process_satisfaction -->|"satisfied = true"| finalize
  process_satisfaction -->|"不满意且 retry < MAX"| generate_reply
  process_satisfaction -->|"retry >= 2 或强负面情绪"| escalate_to_human["escalate_to_human<br/>interrupt 挂起"]
  process_satisfaction -->|"无法判定/重试耗尽"| finalize
  escalate_to_human --> finalize
  finalize --> END_NODE

  classDef entry fill:#fde2e1,stroke:#b91c1c,color:#111827;
  classDef core fill:#fff1d6,stroke:#b45309,color:#111827;
  classDef branch fill:#ede9fe,stroke:#6d28d9,color:#111827;
  class START,END_NODE entry;
  class identify_intent,generate_reply,generate_suggestions core;
  class check_satisfaction,process_satisfaction,escalate_to_human,finalize branch;
```

每个节点做什么、调用什么、读写什么：

| 节点 | 异步入口 | 做什么 | 调用 / 工具链 | 读存储 | 写存储 |
|---|---|---|---|---|---|
| identify_intent | `aidentify_intent`:1190 | 意图分类、领域意图/槽位抽取、命令计划、情感识别 | `_acall_llm_json` → `LLMGateway.chat(scene=intent_classification)`；`parse_intent` / `build_command_plan` / `build_multi_agent_plan`；`sentiment_analyze` 走 `asyncio.to_thread` | 无业务库读取；情感结果走进程内 `_sentiment_cache` | 无业务库写入；返回值写回 LangGraph state/checkpoint |
| generate_reply | `agenerate_reply`:1242 | 构建上下文、执行 Agentic RAG、流式生成回复、落库对话 | `build_reply_context`（to_thread）→ `get_compactor` / `agentic_rag` / `ContextAssembler`；`_acall_llm` → `LLMGateway.stream(scene=chat)`；`save_conversation`；`_schedule_long_term_memory_extraction` | PostgreSQL：会话历史/用户画像（`build_memory_context`）；RAG 存储（pgvector hybrid + 可选知识图谱） | PostgreSQL：`conversation_history`、`sessions`、`user_preferences`；异步长期记忆 `user_memory.MemoryStore`；LangGraph checkpoint |
| generate_suggestions | `agenerate_suggestions`:1331 | 基于 RAG 来源、意图、情绪生成后续问题推荐 | `recommendations.recommended_questions`（规则评分） | 不读业务库；读取 state 中的 `rag_results` / `intent` / `emotion` | 无业务库写入；`suggestions` 写回 state/checkpoint |
| check_satisfaction | `acheck_satisfaction`:1335 | 输出满意度询问话术，不额外调用模型 | 纯函数，无工具/LLM 调用 | 不读业务库 | 无业务库写入；返回 AIMessage 进入 state/checkpoint |
| process_satisfaction | `aprocess_satisfaction`:1304 | 规则优先判断满意度，歧义时才调用 LLM 判定 | `_classify_satisfaction_rule`；未命中时 `_acall_llm_json(scene=satisfaction_classification)` | 不读业务库 | 无业务库写入；`satisfaction` / `retry_count` 写回 state/checkpoint |
| escalate_to_human | `aescalate_to_human`:1339 | 调用 LangGraph `interrupt` 挂起并转人工 | `langgraph.types.interrupt` | 不读业务库 | 无直接业务写入；由 LangGraph checkpointer 持久化 interrupt 状态 |
| finalize | `afinalize`:1343 | 生成结束语、按满意度标记会话、派生工单摘要 | `mark_resolved`；`_schedule_ticket_summary` → Redis `task_queue`（`ticket_summary`）或本地线程池兜底 → `summary.generate_summary` + `memory.save_ticket` | state 中的 messages / suggestions / satisfaction / escalate | PostgreSQL：`conversation_history.resolved`（仅满意时 UPDATE）、`tickets`（异步工单）；Redis Stream 任务队列 |

补充说明：

- 项目里真正的主链“工具”不是通用 MCP tool call，而是 `agentic_rag`（检索工具链）、`LLMGateway`（模型调用与路由/缓存）、`memory`/`user_memory`（会话与长期记忆）、`task_queue`（派生任务）。
- `tool_registry.py` 存在，但 `/api/chat` 的当前主链没有挂载通用 function-calling 工具；`ContextAssembler` 里的 `available_tools` 目前传空列表。面试时不要说成“主链走了 tool calling”。
- 异步节点里凡是同步 RAG/数据库/记忆调用，都用 `asyncio.to_thread` 隔离；`sentiment_analyze` 也一样，否则会阻塞事件循环。

## 4. 这个代码地图是怎么实现的

`tools/code_map.py` 只使用标准库，流程如下：

1. **扫描文件并建立模块名**：遍历 `app_fastapi.py` 和 `agent/**/*.py`，按相对路径把 `agent/nodes.py` 映射为 `agent.nodes`，跳过 `tests`、`archive`、`__pycache__`。
2. **`ast.parse` 提取结构**：解析每个文件的顶层函数、类、docstring、行号，以及 `@app.post/get/...` 装饰器，得到 FastAPI 路由表。
3. **解析内部 import 边**：处理 `import agent.x` 和 `from .memory import save_conversation` 这类相对导入；把相对层级换算成完整模块名，过滤掉第三方库，只保留项目内部模块，形成 `A → B` 依赖边。
4. **生成 Mermaid 图（概览 + 完整两层）**：默认只画 `OVERVIEW_PRIMARY_EDGES` 里的主依赖（生成时用真实 import 计数校验，避免画出不存在的边），核心模块图只保留 11 个主链模块；同时保留全量 `module_layers_full.mmd` / `module_graph_full.mmd` 供排查，并用 Tarjan 算法自动检查循环依赖。
5. **解析 `ASYNC_NODES` 映射**：在 `agent/nodes.py` 的 AST 里找到 `ASYNC_NODES = {...}`，得到 7 个节点名到 async 函数的映射，再遍历每个函数体内的 `ast.Call`（包括 `asyncio.to_thread(build_reply_context, ...)` 的第一个参数），提取直接调用和向下两层传递调用。
6. **业务语义与 AST 交叉校验**：分层、节点职责/读写存储和生命周期顺序是少量人工标注；脚本会把节点函数和调用证据写入 `code_map.json`，如果哪天函数改名，AST 解析会暴露出来，而不是静默过期。
7. **校验结果**：运行脚本时会自检 `app_fastapi.chat`、`agent.runner.run_stream`、`LLMGateway.stream`、`AsyncTraceWriter.submit`、`RedisTokenBucketLimiter.acquire` 等关键符号是否仍存在。
