# 小米 / Redmi 手机知识库

本目录只存放当前智能客服可检索的 **小米与 Redmi 手机** 资料，已移除智能音箱、SmartLink 等旧领域内容。

## 文档分工

| 文件 | 内容 |
|---|---|
| `product-info.md` | 产品线、机型参数、价格区间、购买渠道 |
| `faq.md` | 购买、系统、相机、电池、网络常见问答 |
| `installation-guide.md` | 新机设置、数据迁移、网络与隐私配置 |
| `troubleshooting.md` | 充电、开机、网络、发热、相机等排查流程 |
| `error-codes.md` | 错误码、澎湃 OS 已知问题与硬件判断 |
| `returns-refunds.md` | 退货、换机、退款、价保与特殊情况 |
| `warranty-service.md` | 保修、Care+、服务中心与维修 |
| `shipping-logistics.md` | 配送、物流查询、寄修物流 |
| `billing-invoices.md` | 支付、发票、分期、企业采购 |
| `promotions-membership.md` | 促销、以旧换新、会员和云盘权益 |
| `account-security.md` | 小米账号、隐私、查找手机与安全 |

## 分块与索引

导入脚本会排除本 README：

```powershell
python scripts/ingest_knowledge.py --prune-stale
```

默认采用 parent-child 分块：每个 parent 约 1200 个字符，child 约 300 个字符；检索 child 后映射回 parent，生成阶段获得更完整上下文。索引使用 PostgreSQL + pgvector，关键词与向量结果在数据库内融合，随后可选 rule / remote reranker 重排。

修改知识库后必须重新导入并做最小验证：

```powershell
$env:RAG_RERANKER='rule'
$env:RAG_SEARCH_CACHE_TTL='0'
python scripts/ingest_knowledge.py --prune-stale
python -c "from agent.rag_backend import retrieve; print(retrieve('你卖啥东西', 3))"
```

评测资料统一放在 `eval/`，旧智能家居资料已归档到 `archive/legacy_smart_home_20260829/`。
