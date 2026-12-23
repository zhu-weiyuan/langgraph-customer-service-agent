# AI 代码审核流程

目标：每次由 AI 修改代码后，先自审再提交，避免“能跑但埋雷”的改动直接进主干。

## 提交前三步

1. **看变更范围**
   ```powershell
   git status --short
   git diff --stat
   ```
2. **跑静态审核脚本**
   ```powershell
   .\.venv\Scripts\python.exe tools\review_diff.py
   # 或审核最近一次提交： --base HEAD~1
   ```
   脚本会检查：冲突标记、Python 语法、疑似硬编码密钥、`except: pass`、`eval/exec`、`shell=True`、TLS 校验关闭、生产代码缺测试等。
3. **跑相关测试**
   ```powershell
   .\.venv\Scripts\python.exe -m pytest -q
   ```
   只改前端/脚本时至少跑对应 smoke test；涉及 RAG/Graph/SSE 时跑 `tests/test_p2_pure.py`、`tests/test_audit_regressions.py`。

## 审核分级

- **BLOCK**：语法错误、冲突标记、硬编码密钥、测试失败、明显的业务回归。必须修复后再提交。
- **WARN**：吞异常、危险调用、缺少测试、换行符/BOM 噪声、未处理的外部依赖故障。需要说明或修复。
- **INFO**：TODO/FIXME、调试 print、注释优化。可后续处理。

## 给 AI 的固定审核口令

> 请审核当前 `git diff`：按“正确性 / 安全 / 性能 / 可观测性 / 测试 / 兼容性”六项列出问题，每条给出文件:行号、严重级别和修复建议；先不要改代码，等我确认。

## 项目约定

- 不提交 `.tmp/`、`*.bak`、运行日志、数据库转储和临时截图。
- 新逻辑必须带最小测试；修复 bug 先补回归测试。
- Git 换行符噪声单列处理，不和功能改动混在一个提交里。
- 分层提交：`cleanup` / `rag` / `runtime` / `obs` / `voice` / `tooling`，一个提交只讲一件事。