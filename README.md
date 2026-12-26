# 电商经营分析与异动归因 Agent 工作台（E-Commerce Analytics Agent）

面向电商经营分析与财务对账场景的全栈确定性工作台与受控多步 Agent 运行时（`FastAPI + SQLAlchemy + SQLite / PostgreSQL 16 + Pure Harness Agent`）。

在保留确定性整数分指标聚合、退款对账、RBAC 权限隔离与操作审计基线之上，以 **Harness / App 严格单向分层** 架构扩展了 **多步归因编排、4 件套有序中间件、代码级整数分确定性核验器（Zero Financial Hallucination）、HITL 锁行确认防撤权 `409`、只读 Skill 剧本、受限 Python 沙箱、`thread_id` 多轮追问记忆、Langfuse 可观测适配器** 以及 **全局悬浮经营助手（Copilot）**。

> 完整架构图、核心设计取舍、60 题 Mock / 30 题真实 DeepSeek 消融细节与生产演进路线见 **[AGENT_README.md](AGENT_README.md)**。

---

## 一、界面实景演示

### 1. 经营总览（6 个月收支趋势 · 4 渠道构成 · 悬浮经营助手）
![经营总览](docs/images/01_overview.png)

### 2. 智能分析（多步归因 · 2 轮自动口径校准 · 数据依据溯源 · 核验明细）
![智能分析多步归因与核验明细](docs/images/02_agent_analysis.png)

### 3. 退款对账与全局悬浮助手联动（页面上下文感知 · 异常胶囊标签 · 账目复核一致）
![退款对账与悬浮经营助手](docs/images/03_reconcile_copilot.png)

---

## 二、核心工程亮点

- **Harness / App 严格单向分层**：`app/agent/` 零 `FastAPI` / `Starlette` 依赖（由 [tests/test_agent_boundary.py](tests/test_agent_boundary.py) 静态 AST 守门），线上 HTTP/SSE 网关与离线评测脚本共用同一套 `AnalyticsAgentClient`。
- **服务端强注入 `ActorScope` + 零裸 SQL**：8 个受控工具全部采用 Pydantic `extra='forbid'` 严契约，Schema 不暴露 `region` / `user_id` / SQL 字段；对账与沙箱工具在 Schema 暴露与执行期双重校验管理员权限。
- **代码级整数分确定性核验（`DeterministicVerifier`）**：仅认成功工具返回的整数分（`cents`）与预计算派生值，偏差 `0.01` 元即拦截并触发最多 2 轮自动纠错；实测将真实 DeepSeek API 零数字幻觉率从 `93.33%` 提升至 **`100.0%`**。
- **4 件套有序中间件 + 受限 Python 沙箱 + 只读 Skill 剧本**：
  - `InputSanitization` → `ToolOutputBudget`（超限落盘外部化）→ `LoopDetection`（滑动窗口死循环熔断）→ `TokenBudgetAndCompaction`（保护 `Pinned Goal` 与 `ActorScope` 耐久槽）；
  - `SkillRegistry` 内置 3 套只读分析剧本（自动隔离管理员专属剧本）；
  - `run_sandbox_python` 采用 **AST 导入白名单 + 仅导出授权 JSON/CSV 快照 + `python -I -S` 无密钥子进程 + `rlimit` 内存/CPU 限额 + 只读路径越狱拦截 + `<=5s` 超时强杀**。
- **HITL 确认执行与并发撤权防护（`HTTP 409`）**：确认留档时在数据库行锁（SQLite `BEGIN IMMEDIATE` / PostgreSQL `SELECT ... FOR UPDATE`）内重检账号启用状态、地区、账套授权与版本，期间权限变更原子终止分支并返回 `409 Conflict`。
- **多轮连续追问（`thread_id` · Schema `v7`）与可观测**：支持同会话多轮追问并拦截跨用户 `thread_id` 访问（`403`）；内置 `FIFORateLimiter` 与单调 `429` 冷却；`LangfuseTraceSink` 支持异步批量上报（未配置时自动降级为 `JsonlTraceSink` / `NullTraceSink`）。

---

## 三、实测验证与消融结果

### 1. 双引擎全量自动化测试
- **SQLite + PostgreSQL 16 双引擎实测**：**`136 passed, 0 skipped, 0 failed`**（含架构边界 AST 守门、中间件、数字核验、沙箱安全逃逸/超时、多轮会话隔离、Langfuse 协议、HTTP/SSE/HITL 集成及端到端冒烟）。
- **前端安全规范**：`app/static/` 全量零 `innerHTML`，通过 `node --check` 语法检查与脱敏断言测试。

### 2. 真实 DeepSeek API 30 题分层消融（严格隔离于 60 题离线 Mock 基线）

| 版本 | 30 题通过率 | 零数字幻觉率 | Verifier 打回自修 | 多步归因/对账 | 安全越权拦截 | 故障容错 | P50 / P95 (ms) | 平均 Token | 估算费用 |
|---|---:|---:|---:|---|---|---|---|---:|---:|
| **V0**（单步基线，无中间件/核验） | 20/30 (66.67%) | 93.33% | 0（已关闭） | 2/8 (25.0%) | 5/5 (100.0%) | 1/2 (50.0%) | 1,626 / 3,050 | 2,569.6 | ¥0.0729 |
| **V2**（完整 Harness + `chat_only`） | **26/30 (86.67%)** | **100.0%** | **7 次（7 题自修通过）** | **7/8 (87.5%)** | **5/5 (100.0%)** | **2/2 (100.0%)** | 1,661 / 8,965 | 6,700.2 | ¥0.1679 |
| **V3**（完整 Harness + `staged_router`） | 25/30 (83.33%) | **100.0%** | **8 次（8 题自修通过）** | **7/8 (87.5%)** | **5/5 (100.0%)** | **2/2 (100.0%)** | 2,583 / 14,638 | 8,132.4 | ¥0.2595 |

*(注：60 题离线 Mock 基线及 30 题 Live 逐题明细报告见 [eval/reports/](eval/reports/) 与 [AGENT_README.md](AGENT_README.md)。)*

---

## 四、快速本地启动

需要 Python 3.11+，在项目根目录执行：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# 复制环境模板并在本地 .env 中配置 DEEPSEEK_API_KEY（切勿提交 .env）
cp .env.example .env
set -a && source .env && set +a
export SETUP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export AGENT_TRACE_JSONL_PATH="artifacts/agent_traces.jsonl"
printf 'SETUP_TOKEN=%s\n' "$SETUP_TOKEN"

uvicorn app.main:app --host 127.0.0.1 --port 18085 --no-proxy-headers
```

访问 `http://127.0.0.1:18085`：
1. 首次使用展开「首次初始化管理员」，输入终端打印的 `SETUP_TOKEN` 创建管理员账号并登录；
2. 在「账套管理」载入示例账套或上传 [orders.csv](examples/orders.csv) / [refunds.csv](examples/refunds.csv)，在「退款对账」上传 [channel-bill.csv](examples/channel-bill.csv)；
3. 在「智能分析」页签或任意页面右下角 **「经营助手」** 悬浮窗中体验多步归因、连续追问、账目复核与确认执行闭环。

---

## 五、测试、评测与运维命令

```bash
# 1. SQLite 全量单测 + 前端语法检查
.venv/bin/python -m pytest -q
node --check app/static/app.js app/static/shell.js app/static/agent.js app/static/copilot.js app/static/overview.js

# 2. SQLite + PostgreSQL 16 双引擎全量实测（136 passed, 0 skipped）
docker run -d --name ecom_pg_test -e POSTGRES_PASSWORD=testpass -e POSTGRES_DB=ecom_test -p 127.0.0.1:55432:5432 postgres:16
TEST_POSTGRES_URL="postgresql+psycopg://postgres:testpass@127.0.0.1:55432/ecom_test" .venv/bin/python -m pytest -q
docker rm -f ecom_pg_test

# 3. 离线 Mock 全量 60 题消融 / 真实 DeepSeek 30 题分层消融
.venv/bin/python eval/run_eval.py --mode mock --ablation all
.venv/bin/python eval/run_eval.py --mode live --ablation v2 --limit 30 --concurrency 2

# 4. 清理过期预览与会话（保留正式查询历史与审计）
.venv/bin/python -m app.cleanup
```

---

## 六、目录结构与文档索引

| 路径 | 职责 |
|---|---|
| `app/agent/` | 纯 Harness 层：`runtime.py`、`middlewares.py`、`verifier.py`、`tools.py`、`sandbox.py`、`skills/`、`llm.py`、`langfuse_sink.py`、`client.py` |
| `app/agent_routes.py`、`app/main.py` | FastAPI 薄网关、认证鉴权、SSE 断连重放与业务 API |
| `app/metrics.py`、`app/overview.py`、`app/reconciliation.py` | 整数分确定性聚合、维度拆解、经营总览与退款对账纯逻辑 |
| `app/models.py`、`app/migrate.py` | SQLite / PostgreSQL Schema `v7` 与单事务幂等升级 |
| `app/static/` | 零 `innerHTML` 工作台前端与全站悬浮经营助手 |
| `eval/` | 60 题评测集 `dataset_v2.json`、V0–V3 消融引擎及 Mock/Live 报告 |
| `tests/` | 136 项 SQLite + PostgreSQL 单测、边界测试与 E2E 冒烟 |
| [AGENT_README.md](AGENT_README.md) | Agent 架构图、设计取舍、完整消融表与生产演进路线 |
| [DESIGN.md](DESIGN.md) / [MIGRATION.md](MIGRATION.md) / [SQL_PERFORMANCE.md](SQL_PERFORMANCE.md) | 指标基线设计、数据库迁移与 PostgreSQL 索引性能实验 |
