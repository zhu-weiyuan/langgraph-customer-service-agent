# AGENTS.md — AI 编程工具在本项目的作业规范

本文件约束所有在本仓库写代码的 AI 工具（Claude Code / Cursor / Codex / 豆包等）。
目标：让 AI 产出**可验证、可回滚、不破坏既有测试**的小步改动；人只负责提目标和最终验收。

## 项目速览

- 技术栈：Python 3.11 + FastAPI（`app_fastapi.py`，端口 7860）+ LangGraph（`agent/graph.py`）+ PostgreSQL/pgvector + Redis + Vue3 前端（`frontend/`）+ OTel/Langfuse + Prometheus。
- 核心链路：`agent/graph.py`（意图识别 → 回复生成 → 满意度检查 → 解决/升级/结束）；RAG 在 `agent/agentic_rag.py`、`hybrid_rag.py`、`pgvector_hybrid.py`，重排走远程 `Qwen/Qwen3-Reranker-8B`。
- 知识库：`knowledge/*.md`（32 篇）；评测集：`eval/golden_set_generalization_v3.jsonl`（主泛化集，256 条）、`eval/golden_set_v2.jsonl`（核心集，130 条）。
- Python 解释器：`.venv\Scripts\python.exe`（Windows PowerShell）。

## 常用命令

```powershell
# 起服务（需先保证 docker 里的 langgraph-postgres / langgraph-redis 已启动）
& .venv\Scripts\python.exe -m uvicorn app_fastapi:app --host 127.0.0.1 --port 7860

# 就绪检查
Invoke-RestMethod http://127.0.0.1:7860/api/ready

# 跑测试（按改动范围选文件；全量可加 -q）
& .venv\Scripts\python.exe -m pytest tests\test_xxx.py -q
& .venv\Scripts\python.exe -m pytest tests\ -q

# 跑诊断
& .venv\Scripts\python.exe scripts\diagnose.py

# 校验验证集
& .venv\Scripts\python.exe scripts\validate_generalization_set.py --dataset eval\golden_set_generalization_v3.jsonl

# 跑 v3 意图/情绪/RAG 评测
& .venv\Scripts\python.exe scripts\run_intent_emotion_rag_eval.py --dataset eval\golden_set_generalization_v3.jsonl --backend pgvector --emotion-mode keyword --allow-rag-fallback --json-out eval\reports\xxx.json --md-out eval\reports\xxx.md
```

## AI 作业流程（每次改代码都按这个来）

1. **先读再改**：先读目标文件、相邻模块、对应测试和 `git status`；修 bug 先在代码/日志里定位根因，不猜。
2. **先计划后动手**：超过 2 个文件或超过 10 分钟的改动，先给出 3–5 步计划和风险点；范围不清就停下来问。
3. **先复现/先写测试**：能写回归测试的先写一个会失败的测试（或先跑现有测试拿到基线），再动实现；修完必须再跑同一测试。
4. **小步提交**：一次只解决一件事；禁止顺手重构、批量格式化、改无关文件。
5. **用真实输出验收**：必须贴出实际运行的测试/接口输出；没跑过的不许说"已通过"；如果失败，报告失败项和原因。
6. **交付清单**：改完汇报：改了哪些文件、为什么、跑了什么命令、结果如何、还剩什么风险。

## 硬性禁区

- 禁止读取、打印、修改、提交 `.env`、`.env.bak*`、任何密钥/Token；配置只改 `.env.example` 或文档。
- 禁止提交 `*.db`、`*.log`、`runtime/`、`eval/reports/` 等运行产物；`eval/*.jsonl` 被 `.gitignore` 忽略，新增数据集需显式 `git add -f`。
- 禁止修改或删除未纳入本次任务的既有文件；禁止 `git push`（除非用户明确要求）。
- `git add` 必须写明确路径，禁止 `git add -A` / `git add .`；提交信息用 `type(scope): 原因`。
- 涉及删库、迁移、覆盖数据、重启共享容器前必须先备份并说明影响。

## 已知基线（不要误报为新增失败）

- `tests/test_rag_backend_pure.py` 存在 6 个既有失败（`TestBackendFallback` 5 个 + `TestMobileCatalogFiltering::test_low_relevance_candidates_are_not_padded_to_min_results`），非本次改动引入时不计入回归。
- 全量 pytest 约在 60% 处可能被 live 用例拖慢，优先跑目标测试文件。
- 当前分支 `master`，本地提交尚未 push。