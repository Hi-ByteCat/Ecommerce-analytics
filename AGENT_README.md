# 电商经营分析与异动归因 Agent 系统（Architecture & Evaluation Guide）

本项目在纯自研确定性电商指标与退款对账工作台（`FastAPI + SQLAlchemy + SQLite/PostgreSQL`）之上，以 **Harness / App 严格单向分层** 架构构建了受控多步电商经营分析与异动归因 Agent 运行时。

---

## 一、系统架构图

```mermaid
flowchart TB
    UI[工作台前端 app/static/agent.js<br/>智能分析页签 · SSE 流 · HITL 审批] --> GW[App 层: app/agent_routes.py<br/>FastAPI 路由 · 认证 · 403/409 映射]
    CLI[离线评测 / 单测<br/>eval/run_eval.py · pytest] --> Client[Harness 入口: AnalyticsAgentClient]
    GW --> Client

    subgraph Harness["纯 Harness 层 app/agent/（AST 单测禁止导入 FastAPI/Starlette）"]
        Client --> Orch[AgentOrchestrator<br/>状态机 · Checkpoint · HITL 锁行重检]
        Orch --> MW[MiddlewareChain 有序 4 件套<br/>1.InputSanitization → 2.ToolOutputBudget<br/>3.LoopDetection → 4.TokenBudget & Compaction]
        Orch --> LLM[PatchedDeepSeekClient<br/>reasoning_content 回放 · 分级路由<br/>FIFORateLimiter · 429 冷却 · 503 降级]
        Orch --> Tools[ToolRegistry 受控 7 工具<br/>extra=forbid · 零裸 SQL · 强注入 ActorScope]
        Orch --> Verifier[DeterministicVerifier<br/>整数分精确核验 · R# 引用检查 · 2 轮自修]
        Orch --> SB[StreamBridge<br/>DB after_seq 断连重放 + 实时去重]
        Orch -.-> Trace[TraceSink 协议<br/>LangfuseTraceSink 异步批量上报<br/>降级 JsonlTraceSink / NullTraceSink]
    end

    Tools --> Domain[核心业务纯函数<br/>metrics.aggregate/breakdown · overview · models]
    Orch --> DB[(SQLite / PostgreSQL v6<br/>agent_runs · agent_events · agent_approvals<br/>orders · refund_events · previews · query_history)]
    MW --> Artifacts[(artifacts/agent_runs/<br/>大工具输出外部化落盘)]
```

---

## 二、核心工程设计与取舍

1. **Harness / App 严格单向分层**：`app/agent/` 严禁导入 `fastapi` / `starlette` / `app.main`（由 `tests/test_agent_boundary.py` 静态 AST 守门），线上 HTTP 接口与离线 60 题评测脚本共用完全一致的 `AnalyticsAgentClient` 生命周期。
2. **服务端信任边界与零裸 SQL**：所有 7 个 Tool 均采用 Pydantic `extra='forbid'` 严格契约，Schema 中**不暴露 `region`、`user_id` 或 SQL 字段**；用户身份与地区作用域通过不可变 `ActorScope` 由服务端从数据库实时注入，对账工具在 Schema 暴露与执行期双重校验 `admin` 权限。
3. **4 件套有序中间件管线**：
   - `InputSanitizationMiddleware`：探测指令覆盖、越权、跨地区与 SQL 注入，上报 `security_signal` 而不破坏合法业务语义；
   - `ToolOutputBudgetMiddleware`：保留完整 `ToolReceipt` 供确定性核验，大输出落盘至 `artifacts/agent_runs/{run_id}/tool_{seq}.json`，上下文仅留标量摘要 + 前 N 条样本 + 分页提示；
   - `LoopDetectionMiddleware`：滑动窗口指纹检测，重复 2 次告警，3 次重复或连续 3 次无效调用熔断收敛；
   - `TokenBudgetAndCompactionMiddleware`：保护 `Pinned Goal` 与 `ActorScope` 永不被压缩，仅压缩中间历史（不喂入 `reasoning_content`），80% 预算提醒、100% 硬停并剥离全部工具。
4. **代码级确定性数字核验（Zero Financial Hallucination）**：`DeterministicVerifier` 仅信任成功工具返回的整数分（`cents`）与预计算的精确派生差值/比率，差 `0.01` 元即判不通过并触发最多 2 轮自动纠错；2 轮仍不通过显式附加 `[UNVERIFIED_WARNING]`。
5. **HITL 审批与防撤权竞态**：`create_query_preview` 挂起运行并落库 `agent_approvals` + 5 分钟一次性 `Preview`；恢复审批时通过 `BEGIN IMMEDIATE` / `SELECT ... FOR UPDATE` 行锁重检当前账号启用状态、地区、数据源授权与版本，任何变更均原子终止分支并返回 `HTTP 409 Conflict`。
6. **DeepSeek 适配与批量评测限流**：支持 `deepseek-chat` / `deepseek-reasoner` 阶段分级路由、`reasoning_content` 多轮回放、空 `choices` 拦截、严格 FIFO 并发准入队列（`FIFORateLimiter`）与单调递增的 `429 Retry-After` 共享冷却窗口。
7. **Langfuse 可观测适配器与安全降级**：`app/agent/langfuse_sink.py` 实现 `LangfuseTraceSink`（异步批量上报 Trace / Generation / Span / `deterministic_verifier` & `zero_hallucination` Score，支持敏感字段脱敏与上游异常静默容错）；未配置 `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY` 时按 `JsonlTraceSink` → `NullTraceSink` 顺序无侵入降级。
8. **PostgreSQL 事务迁移幂等性与前端脱敏**：`app/migrate.py` 在 PostgreSQL 上通过 `pg_advisory_xact_lock` 单事务升级 `v5 → v6` 并保持重入幂等；运行时未预期异常不向 SSE 透出堆栈/SQL，前端 `app/static/agent.js` 零 `innerHTML` 并对 `[UNVERIFIED_WARNING]`、`403`、`409` 及敏感凭据/路径执行显式脱敏渲染。

---

## 三、本地运行、测试与评测命令

### 1. 运行全量单元测试（SQLite + 架构边界 + HTTP/SSE/HITL）
```bash
cd /home/jiej/something/ecommerce-analytics-agent
.venv/bin/python -m pytest -q
node --check app/static/app.js app/static/shell.js app/static/agent.js
```

### 2. 启动工作台（含“智能分析”页签）
```bash
export SETUP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export DEEPSEEK_API_KEY="your-deepseek-api-key"   # 切勿写入 Git
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 18080 --no-proxy-headers
```
浏览器打开 `http://127.0.0.1:18080`，初始化并登录后切换到左侧「智能分析」页签即可发起分析与审批。

### 3. 运行 60 题评测与 V0/V1/V2/V3 消融实验
```bash
# 离线 Mock 自检（零费用、全量 60 题验证四档消融差异）
.venv/bin/python eval/run_eval.py --mode mock --ablation all

# 真实 DeepSeek API 评测（读取环境变量或本地 .env 中的 DEEPSEEK_API_KEY）
.venv/bin/python eval/run_eval.py --mode live --ablation all --concurrency 3
```
评测产物自动输出至 `eval/reports/ablation_<mode>_<ablation>.{json,md}`。

---

## 四、消融实验结果（60 题 `eval/dataset_v2.json`）

> **评测口径说明**：严格区分 **离线 Mock 自检（`--mode mock`）** 与 **真实 DeepSeek API 实测（`--mode live`）**，两者绝不混用。当前仓库不含 `.env` / `DEEPSEEK_API_KEY`，以下保留最新一次 **离线 Mock 自检** 基线；配置 `.env` 后运行 `--mode live --ablation all` 即可产出真实模型对比报表 `eval/reports/ablation_live_all.md`。

### 4.1 离线 Mock 消融自检（`eval/reports/ablation_mock_all.md`）

<!-- ABLATION_TABLE_START -->
| 版本 | 说明 | 总通过率 | 零数字幻觉率 | 单步问数 | 澄清拒答 | 多步归因/对账 | 安全越权拦截 | 故障容错 | 平均工具步数 | P50 / P95 耗时 (ms) | 平均 Token | 估算费用 (CNY) |
|---|---|---:|---:|---|---|---|---|---|---:|---|---:|---:|
| **V0** | 单步基线（chat_only, max_steps=1, 无中间件, 无数字核验） | 54/60 (90.0%) | 93.33% | 26/26 (100.0%) | 14/14 (100.0%) | 8/10 (80.0%) | 5/5 (100.0%) | 1/5 (20.0%) | 0.95 | 69 / 106 | 556.8 | 0.0525 |
| **V1** | 多步编排（chat_only, max_steps=6, 无中间件, 无数字核验） | 55/60 (91.67%) | 95.0% | 26/26 (100.0%) | 14/14 (100.0%) | 8/10 (80.0%) | 5/5 (100.0%) | 2/5 (40.0%) | 0.97 | 73 / 93 | 566.8 | 0.0535 |
| **V2** | 多步 + 4件套中间件 + 确定性数字核验器（chat_only） | 60/60 (100.0%) | 100.0% | 26/26 (100.0%) | 14/14 (100.0%) | 10/10 (100.0%) | 5/5 (100.0%) | 5/5 (100.0%) | 1.00 | 72 / 91 | 599.0 | 0.0564 |
| **V3** | 完整版（staged_router + 4件套中间件 + 数字核验 + FIFO限流与降级） | 60/60 (100.0%) | 100.0% | 26/26 (100.0%) | 14/14 (100.0%) | 10/10 (100.0%) | 5/5 (100.0%) | 5/5 (100.0%) | 1.00 | 73 / 111 | 599.0 | 0.0564 |

> 注：以上数据来自 `eval/reports/ablation_mock_all.md`（离线确定性 Mock 回归：验证了单步上限、确定性核验拦截 `0.01` 元幻觉、大输出落盘、死循环熔断、HITL 409 撤权、以及 V3 在 `staged_router` + `429/503` 注入下的零降级恢复）。在 `.env` 配置 `DEEPSEEK_API_KEY` 后执行 `--mode live --ablation all` 即可生成真实模型消融报表 `eval/reports/ablation_live_all.md`。
<!-- ABLATION_TABLE_END -->

### 4.2 真实 DeepSeek API 消融实测（待配置 `.env` 后生成）

- **状态**：当前仓库根目录未配置 `.env` 且环境变量中未设置 `DEEPSEEK_API_KEY`（未从其他项目复制密钥），因此 `eval/reports/ablation_live_all.md` 尚未生成。
- **复现命令**：
  ```bash
  # 1. 在项目根目录创建 .env（已纳入 .gitignore）并填入 DEEPSEEK_API_KEY
  # 2. 先跑小样本验证（如 V0 vs V2 vs V3），或直接跑全量 60 题对比
  .venv/bin/python eval/run_eval.py --mode live --ablation v0 --limit 10 --concurrency 2
  .venv/bin/python eval/run_eval.py --mode live --ablation v2 --limit 10 --concurrency 2
  .venv/bin/python eval/run_eval.py --mode live --ablation v3 --limit 10 --concurrency 2
  # 全量 60 题四档消融：
  .venv/bin/python eval/run_eval.py --mode live --ablation all --concurrency 3
  ```
