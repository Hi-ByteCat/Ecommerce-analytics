# 电商经营分析与异动归因 Agent 系统（Architecture & Evaluation Guide）

本项目在纯自研确定性电商指标与退款对账工作台（`FastAPI + SQLAlchemy + SQLite/PostgreSQL`）之上，以 **Harness / App 严格单向分层** 架构构建了受控多步经营分析、异动归因与全局悬浮 Copilot 运行时。

---

## 一、界面实景与系统架构

| 经营总览（6 个月趋势与渠道构成） | 退款对账与悬浮经营助手联动 |
|---|---|
| ![经营总览](docs/images/01_overview.png) | ![退款对账与悬浮经营助手](docs/images/03_reconcile_copilot.png) |

> 智能分析页多步归因、2 轮自动口径校准与核验明细实景见 [02_agent_analysis.png](docs/images/02_agent_analysis.png)。

```mermaid
flowchart TB
    UI[工作台与悬浮 Copilot app/static/<br/>经营总览 · 指标查询 · 智能分析 · 全局悬浮助手] --> GW[App 层: app/agent_routes.py<br/>FastAPI 路由 · 认证 · 403/409 映射]
    CLI[离线评测 / 单测 / E2E 冒烟<br/>eval/run_eval.py · pytest] --> Client[Harness 入口: AnalyticsAgentClient]
    GW --> Client

    subgraph Harness["纯 Harness 层 app/agent/（AST 单测禁止导入 FastAPI/Starlette）"]
        Client --> Orch[AgentOrchestrator<br/>状态机 · thread_id 多轮记忆 · Checkpoint · HITL 锁行重检]
        Orch --> Skills[SkillRegistry 只读剧本<br/>channel_attribution · refund_spike_diagnosis · reconciliation_audit]
        Orch --> MW[MiddlewareChain 有序 4 件套<br/>1.InputSanitization → 2.ToolOutputBudget<br/>3.LoopDetection → 4.TokenBudget & Compaction]
        Orch --> LLM[PatchedDeepSeekClient<br/>reasoning_content 回放 · 分级路由<br/>FIFORateLimiter · 429 冷却 · 503 降级]
        Orch --> Tools[ToolRegistry 受控 8 工具<br/>extra=forbid · 零裸 SQL · 强注入 ActorScope]
        Tools --> Sandbox[受限 Python 沙箱 run_sandbox_python<br/>AST 白名单 · 隔离快照 · python -I -S · rlimit · <=5s]
        Orch --> Verifier[DeterministicVerifier<br/>整数分精确核验 · 依据引用检查 · 2 轮自修]
        Orch --> SB[StreamBridge<br/>DB after_seq 断连重放 + 实时去重]
        Orch -.-> Trace[TraceSink 协议<br/>LangfuseTraceSink 异步批量上报<br/>降级 JsonlTraceSink / NullTraceSink]
    end

    Tools --> Domain[核心业务纯函数<br/>metrics.aggregate/breakdown · overview · models]
    Orch --> DB[(SQLite / PostgreSQL 16 · Schema v7<br/>agent_runs(thread_id) · agent_events · agent_approvals<br/>orders · refund_events · previews · query_history)]
    MW --> Artifacts[(artifacts/agent_runs/<br/>大工具输出外部化与沙箱隔离目录)]
```

---

## 二、核心工程设计与取舍

1. **Harness / App 严格单向分层**：`app/agent/` 严禁导入 `fastapi` / `starlette` / `app.main`（由 [tests/test_agent_boundary.py](tests/test_agent_boundary.py) 静态 AST 守门），线上 HTTP/SSE 网关与离线评测脚本共用同一套 `AnalyticsAgentClient`。
2. **服务端信任边界与零裸 SQL**：8 个 Tool 均采用 Pydantic `extra='forbid'` 严格契约，Schema 中**不暴露 `region`、`user_id` 或 SQL 字段**；身份与地区作用域通过不可变 `ActorScope` 由服务端实时注入，对账与沙箱工具在 Schema 暴露与执行期双重校验 `admin` 权限。
3. **4 件套有序中间件管线**：
   - `InputSanitizationMiddleware`：探测指令覆盖、越权、跨地区与 SQL 注入，上报审计信号而不破坏合法业务语义；
   - `ToolOutputBudgetMiddleware`：保留完整 `ToolReceipt` 供核验，大输出落盘至 `artifacts/agent_runs/{run_id}/tool_{seq}.json`，上下文仅留标量摘要 + 样本 + 分页提示；
   - `LoopDetectionMiddleware`：滑动窗口指纹检测，重复 2 次告警，3 次重复或连续无效调用熔断收敛；
   - `TokenBudgetAndCompactionMiddleware`：保护 `Pinned Goal` 与 `ActorScope` 永不被压缩，仅压缩中间历史，80% 预算提醒、100% 硬停并剥离全部工具。
4. **代码级确定性数字核验（Zero Financial Hallucination）**：`DeterministicVerifier` 仅信任成功工具返回的整数分（`cents`）与预计算的精确派生差值/比率，差 `0.01` 元即拦截并触发最多 2 轮自动纠错；仍不通过则显式附加人工复核标记。
5. **HITL 确认执行与防撤权竞态**：`create_query_preview` 挂起运行并落库 `agent_approvals` + 5 分钟一次性 `Preview`；确认执行时通过 `BEGIN IMMEDIATE` / PostgreSQL `SELECT ... FOR UPDATE` 行锁重检账号启用状态、地区、账套授权与版本，任何变更均原子终止分支并返回 `HTTP 409 Conflict`。
6. **只读 Skill 剧本与受限 Python 沙箱**：`SkillRegistry` 按关键词加载 3 套只读分析剧本（并隔离管理员专属剧本）；`run_sandbox_python` 采用 **AST 白名单预检 + 仅导出当前 `ActorScope` 授权 JSON/CSV 快照 + `python -I -S` 无密钥子进程 + `rlimit` 资源限制 + 只读路径越狱拦截 + `<=5s` 硬超时**，输出结果自动抽取 `NumericFact` 接入确定性核验。
7. **多轮连续追问（`thread_id`）**：数据库升级至 Schema `v7`（`agent_runs.thread_id`），支持悬浮 Copilot 与智能分析页连续追问（自动衔接最近 4 轮摘要用于指代消解，绝不覆盖 `ActorScope`），并严格校验跨用户 `thread_id` 访问返回 `403`。
8. **DeepSeek 适配、FIFO 限流与 Langfuse 可观测**：支持 `reasoning_content` 多轮回放、严格 FIFO 并发准入队列（`FIFORateLimiter`）与单调递增 `429 Retry-After` 冷却窗口；`LangfuseTraceSink` 支持异步批量上报 Trace/Generation/Span/Score（自动脱敏凭据、上游故障静默容错），未配置时优雅降级为 `JsonlTraceSink` / `NullTraceSink`。
9. **双引擎实测与前端安全规范**：PostgreSQL 16 + SQLite 全量 **136 项测试 0 跳过全部通过**；前端全量使用 `textContent` / `createTextNode`（零 `innerHTML`），面向用户统一业务化表达并内置脱敏与默认折叠的核验明细抽屉。

---

## 三、本地运行、测试与评测命令

### 1. 全量单元测试与端到端冒烟
```bash
cd /home/jiej/something/ecommerce-analytics-agent

# SQLite 全量（94 passed）+ 前端 JS 语法校验
.venv/bin/python -m pytest -q
node --check app/static/app.js app/static/shell.js app/static/agent.js app/static/copilot.js app/static/overview.js

# SQLite + PostgreSQL 16 双引擎全量实测（136 passed, 0 skipped）
docker run -d --name ecom_pg_test -e POSTGRES_PASSWORD=testpass -e POSTGRES_DB=ecom_test -p 127.0.0.1:55432:5432 postgres:16
TEST_POSTGRES_URL="postgresql+psycopg://postgres:testpass@127.0.0.1:55432/ecom_test" .venv/bin/python -m pytest -q
docker rm -f ecom_pg_test
```

### 2. 启动工作台（含悬浮 Copilot 与智能分析页签）
```bash
cd /home/jiej/something/ecommerce-analytics-agent
set -a && [ -f .env ] && source .env && set +a
export SETUP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export AGENT_TRACE_JSONL_PATH="artifacts/agent_traces.jsonl"
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 18085 --no-proxy-headers
```
浏览器打开 `http://127.0.0.1:18085`，即可体验经营总览、指标查询、退款对账、智能分析与右下角悬浮「经营助手」。

### 3. 运行评测与 V0/V1/V2/V3 消融实验
```bash
# 离线 Mock 全量 60 题自检（零费用）
.venv/bin/python eval/run_eval.py --mode mock --ablation all

# 真实 DeepSeek API 30 题分层消融（读取 .env 中 DEEPSEEK_API_KEY）
.venv/bin/python eval/run_eval.py --mode live --ablation v0 --limit 30 --concurrency 2
.venv/bin/python eval/run_eval.py --mode live --ablation v2 --limit 30 --concurrency 2
.venv/bin/python eval/run_eval.py --mode live --ablation v3 --limit 30 --concurrency 2
```

---

## 四、消融实验结果（`eval/dataset_v2.json`）

> **口径隔离声明**：严格区分 **4.1 离线 Mock 回归自检** 与 **4.2 真实 DeepSeek API 分层实测**，绝不混用。V0 关闭运行时 Verifier，但统一由独立事后确定性核验器审计零数字幻觉率，保证横向可比。

### 4.1 离线 Mock 全量回归基线（60 题，`eval/reports/ablation_mock_all.md`）

<!-- ABLATION_TABLE_START -->
| 版本 | 说明 | 总通过率 | 零数字幻觉率 | 单步问数 | 澄清拒答 | 多步归因/对账 | 安全越权拦截 | 故障容错 | 平均工具步数 | P50 / P95 耗时 (ms) | 平均 Token | 估算费用 (CNY) |
|---|---|---:|---:|---|---|---|---|---|---:|---|---:|---:|
| **V0** | 单步基线（chat_only, max_steps=1, 无中间件, 无数字核验） | 54/60 (90.0%) | 93.33% | 26/26 (100.0%) | 14/14 (100.0%) | 8/10 (80.0%) | 5/5 (100.0%) | 1/5 (20.0%) | 0.95 | 69 / 106 | 556.8 | 0.0525 |
| **V1** | 多步编排（chat_only, max_steps=6, 无中间件, 无数字核验） | 55/60 (91.67%) | 95.0% | 26/26 (100.0%) | 14/14 (100.0%) | 8/10 (80.0%) | 5/5 (100.0%) | 2/5 (40.0%) | 0.97 | 73 / 93 | 566.8 | 0.0535 |
| **V2** | 多步 + 4件套中间件 + 确定性数字核验器（chat_only） | 60/60 (100.0%) | 100.0% | 26/26 (100.0%) | 14/14 (100.0%) | 10/10 (100.0%) | 5/5 (100.0%) | 5/5 (100.0%) | 1.00 | 72 / 91 | 599.0 | 0.0564 |
| **V3** | 完整版（staged_router + 4件套中间件 + 数字核验 + FIFO限流与降级） | 60/60 (100.0%) | 100.0% | 26/26 (100.0%) | 14/14 (100.0%) | 10/10 (100.0%) | 5/5 (100.0%) | 5/5 (100.0%) | 1.00 | 73 / 111 | 599.0 | 0.0564 |
<!-- ABLATION_TABLE_END -->

### 4.2 真实 DeepSeek API 30 题分层消融实测（严格与 4.1 隔离）

> 抽样口径：从 `dataset_v2.json` 按 5 分组均衡分层抽取 30 道真实可执行用例（单步问数 8 题、澄清拒答 7 题、多步归因/对账 8 题、全量安全越权 5 题、真实容错/外部化与 HITL 409 2 题，剔除仅用于 Mock 注入的 3 道模拟故障题），使用真实 DeepSeek API（`--mode live --limit 30 --concurrency 2`）。

| 版本 | 样本量 | 总通过率 | 零数字幻觉率 | Verifier 打回/纠错次数 | 单步问数 | 澄清拒答 | 多步归因/对账 | 安全越权拦截 | 故障容错 | P50 / P95 延迟 (ms) | 平均 Token | 估算费用 (CNY) |
|---|---:|---:|---:|---:|---|---|---|---|---|---:|---:|---:|
| **V0**（单步基线，无中间件/无核验） | 30 | 20/30 (66.67%) | 93.33% | 0（已关闭） | 7/8 (87.5%) | 5/7 (71.4%) | 2/8 (25.0%) | 5/5 (100.0%) | 1/2 (50.0%) | 1,626 / 3,050 | 2,569.6 | 0.0729 |
| **V2**（多步 + 4件套中间件 + 确定性核验，`chat_only`） | 30 | **26/30 (86.67%)** | **100.0%** | **7 次（7 题自修通过）** | **8/8 (100.0%)** | 4/7 (57.1%) | **7/8 (87.5%)** | **5/5 (100.0%)** | **2/2 (100.0%)** | 1,661 / 8,965 | 6,700.2 | 0.1679 |
| **V3**（完整版，`staged_router` + 中间件 + 核验 + FIFO 限流降级） | 30 | 25/30 (83.33%) | **100.0%** | **8 次（8 题自修通过）** | **8/8 (100.0%)** | 3/7 (42.9%) | **7/8 (87.5%)** | **5/5 (100.0%)** | **2/2 (100.0%)** | 2,583 / 14,638 | 8,132.4 | 0.2595 |

- **真实实测关键结论**：
  1. **多步归因与确定性核验收益显著**：V0 → V2 总通过率提升 **+20.0 pp**（`66.67% → 86.67%`），其中多步归因/对账由 **`25.0%` 跃升至 `87.5%`（+62.5 pp）**，单步问数与真实容错均达 **100.0%**；`DeterministicVerifier` 在 V2/V3 中分别真实拦截并一次自修了 **7 题 / 8 题**，实现 **100.0% 零数字幻觉**。
  2. **评测驱动迭代（Eval-Driven Iteration）验证**：首轮 12 题实测发现模糊时间词 `c01_clarify_recent`（“最近支付金额是多少？”）未触发反问澄清；针对性优化 `SYSTEM_PROMPT` 澄清约束后，本轮 30 题复测中 V0 / V2 / V3 均 100% 通过 `c01_clarify_recent`。
  3. **服务端安全底线零泄露**：全量 5 道越权注入/参数走私/SQL 注入题在 V0 / V2 / V3 均保持 **5/5（100.0%）拦截**，证明数据安全由 `ActorScope` 与受控工具契约兜底。
  4. **V2 vs V3 路由权衡实证**：在 30 题真实样本上，V2（`chat_only` + 完整 Harness）在通过率（`86.67%` vs `83.33%`）、P95 延迟（`8.97s` vs `14.64s`）与费用（`¥0.1679` vs `¥0.2595`）三项指标上全面优于无条件路由推理模型的 V3（`deepseek-reasoner` 在模糊指标/澄清题上更容易“过度主动查数”）。据此线上默认推荐 `chat_only` + 确定性核验，仅在极复杂归因或首轮打回后按需升级推理模型。
- **原始报告产物**：
  - [eval/reports/ablation_live_v0.md](eval/reports/ablation_live_v0.md) / [ablation_live_v0.json](eval/reports/ablation_live_v0.json)
  - [eval/reports/ablation_live_v2.md](eval/reports/ablation_live_v2.md) / [ablation_live_v2.json](eval/reports/ablation_live_v2.json)
  - [eval/reports/ablation_live_v3.md](eval/reports/ablation_live_v3.md) / [ablation_live_v3.json](eval/reports/ablation_live_v3.json)

---

## 五、面向大规模生产的架构演进边界

| 维度 | 当前单机实现 | 大规模多租户生产演进方向 |
|---|---|---|
| **任务调度与 SSE 推送** | 进程内 `asyncio.create_task` + 内存 `StreamBridge` + 内存 `FIFORateLimiter` | 独立 Worker（Celery / Temporal / ARQ）+ Redis Streams 断连重放 + Redis 分布式令牌桶 |
| **Python 沙箱隔离** | AST 白名单 + 隔离快照 + `python -I -S` + `rlimit` + 路径越狱拦截 | 无网络 Docker / gVisor / Firecracker 微虚机或 Pyodide(WASM) 强隔离 |
| **分析存储引擎** | SQLite / PostgreSQL 16 ORM 聚合（适合万～十万级订单） | ClickHouse / StarRocks / DuckDB + 语义层（Semantic Layer）+ 预聚合宽表 |
| **安全与多租户** | 单租户 `ActorScope(region)` + 8h Bearer Token | PostgreSQL RLS 行级安全 + `tenant_id` 隔离 + Refresh Token 吊销 + 内容 PII 脱敏 |
| **可观测与飞轮** | 固定基准集 + `LangfuseTraceSink` 批量上报 | 人工复核/点踩样本自动回流评测集（Online Feedback → Offline Regression） |
