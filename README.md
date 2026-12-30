# 电商经营分析与归因工作台

基于 FastAPI + SQLAlchemy 的多渠道电商指标与退款对账服务，在此基础上接入了多步经营归因、账目核验、多轮追问、人工确认（HITL）和全站悬浮助手。

项目重点解决三个工程问题：
1. **数据口径可信**：金额与派生指标统一走整数分计算和确定性核验，避免模型编造数字。
2. **权限与并发安全**：访问范围由服务端强注入，正式留档等操作先预览挂起，确认执行前锁行重检。
3. **可观测与可评测**：内置 60 题评测集与 V0–V3 消融脚本，支持 Langfuse / 本地 JSONL 脱敏追踪。

---

## 界面预览

1. **经营总览**：多月收支趋势、渠道构成与默认账套数据。

![经营总览](docs/images/01_overview.png)

2. **智能分析**：多步拆解进度、多轮校准、数据依据引用与核验明细。

![智能分析](docs/images/02_agent_analysis.png)

3. **退款对账与悬浮助手**：异常差额分类定位与带页面上下文的快捷提问。

![退款对账与悬浮助手](docs/images/03_reconcile_copilot.png)

---

## 核心设计

- **编排层与 Web 层解耦**  
  `app/agent/` 不依赖 FastAPI / Starlette，线上 HTTP/SSE 路由和离线评测脚本共用同一套 `AnalyticsAgentClient`（由静态 AST 测试约束边界）。
- **权限硬隔离与确定性核验**  
  8 个受控工具均由服务端注入 `ActorScope`，不开放裸 SQL；回答中的金额和引用只采信成功工具返回的整数分结果与预计算派生值，偏差超过 `0.01` 元触发最多 2 轮自动纠错。
- **可控执行、中间件与多轮记忆**  
  内置输入净化、大输出外部化、循环熔断和上下文压缩；按场景注入只读分析剧本（Skills），隔离目录内的受限 Python 计算支持 AST 白名单、无密钥子进程和超时强杀；通过 `thread_id`（Schema v7）支持同会话连续追问并隔离跨用户访问。
- **人工确认（HITL）与防撤权竞态**  
  正式留档前先生成 5 分钟一次性预览，用户确认后在数据库行锁内重检账号状态、地区权限和账套版本；若期间发生撤权或改区，直接终止并返回 `409 Conflict`。
- **可观测与限流降级**  
  内置 FIFO 并发准入与 `429 Retry-After` 共享冷却；支持异步批量上报 Langfuse，未配置时自动降级为脱敏本地 JSONL。

---

## 实测与消融结果

### 自动化测试
- **SQLite 回归**：`96 passed, 0 failed`（含 AST 分层边界、中间件、数字核验、沙箱安全、多轮隔离、历史记录隔离、演示脚本幂等、HTTP/SSE/HITL、端到端冒烟与全量前端语法检查）。
- **PostgreSQL 16 双库实测**：配置 `TEST_POSTGRES_URL` 实跑全量套件达成 **`140 passed, 0 skipped, 0 failed`**，覆盖并发锁行重检与单事务幂等迁移。

### DeepSeek API 分层消融（30 题 Live 样本）
> 以下为真实 DeepSeek API 30 题分层实测（覆盖单步问数、澄清拒答、多步归因/对账、全量 5 题越权注入与 2 题真实容错），与 60 题离线 Mock 自检分开存放于 `eval/reports/`。

| 版本 | 通过率 | 零幻觉率 | 核验自修 | 越权拦截 | P95 延迟 | 均耗 Token |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **V0**（单步基线，无核验） | 66.7% (20/30) | 93.3% | 关闭 | 100% (5/5) | 3,050 ms | 2,570 |
| **V2**（多步 + 核验，`chat_only`） | **86.7% (26/30)** | **100.0%** | **7 次** | **100% (5/5)** | **8,965 ms** | **6,700** |
| **V3**（分级路由，`staged_router`） | 83.3% (25/30) | 100.0% | 8 次 | 100% (5/5) | 14,638 ms | 8,132 |

*结论*：引入 Harness 与确定性核验后，总通过率提升 20.0 pp（其中多步归因/对账由 25.0% 升至 87.5%）、零幻觉率达到 100%。在当前样本上，`chat_only + Verifier`（V2）在通过率、延迟和成本上均优于无条件路由推理模型的 V3，因此线上默认推荐 `chat_only`。

---

## 快速启动

需要 Python 3.11+。

```bash
# 1. 安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# 2. 配置环境变量（只填在本地 .env，勿提交密钥）
cp .env.example .env
# 在 .env 中填入 DEEPSEEK_API_KEY=...
set -a && source .env && set +a

# 3. 写入 6 个月演示数据（829 笔订单 + 2 份对账单 + 3 个演示账号，幂等；加 --reset 可重建）
python scripts/seed_demo.py

# 4. 启动服务（仅监听本地回环）
export SETUP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export AGENT_TRACE_JSONL_PATH="artifacts/agent_traces.jsonl"
uvicorn app.main:app --host 127.0.0.1 --port 18085 --no-proxy-headers
```

启动后访问 `http://127.0.0.1:18085`，使用预置演示账号登录即可直接体验经营总览、退款对账、智能分析与右下角悬浮助手（管理员 `admin` / `AdminPass123!`，上海区分析师 `shanghai` / `ShanghaiPass123!`；如需自行导入，也可在「账套管理」上传 `examples/` 下的 CSV）。

---

## 常用测试与评测命令

```bash
# 单元测试与前端语法检查
.venv/bin/python -m pytest -q
node --check app/static/app.js app/static/shell.js app/static/agent.js app/static/copilot.js app/static/overview.js

# PostgreSQL 16 双引擎全量实测（140 passed, 0 skipped）
docker run -d --name ecom_pg_test -e POSTGRES_PASSWORD=testpass -e POSTGRES_DB=ecom_test -p 127.0.0.1:55432:5432 postgres:16
TEST_POSTGRES_URL="postgresql+psycopg://postgres:testpass@127.0.0.1:55432/ecom_test" .venv/bin/python -m pytest -q
docker rm -f ecom_pg_test

# 60 题离线 Mock 消融
.venv/bin/python eval/run_eval.py --mode mock --ablation all

# 真实 DeepSeek API 分层消融
.venv/bin/python eval/run_eval.py --mode live --ablation v2 --limit 30 --concurrency 2
```

---

## 目录索引

| 路径 | 职责 |
| --- | --- |
| `app/agent/` | 独立编排层：运行时、中间件、核验器、受控工具、沙箱、Skills、限流与 Langfuse 上报 |
| `app/agent_routes.py` | FastAPI 薄路由、鉴权与 SSE 断连续传 |
| `app/metrics.py` / `reconciliation.py` | 整数分指标聚合、维度拆解与退款对账核心逻辑 |
| `app/models.py` / `migrate.py` | SQLAlchemy 数据模型（Schema v7）与单事务幂等迁移 |
| `app/static/` | 零 `innerHTML` 工作台前端与全站悬浮助手 |
| `eval/` / `tests/` | 60 题评测集、消融报告与单元测试/边界守门 |
| `scripts/seed_demo.py` | 幂等 6 个月演示数据生成脚本（支持 `--reset`） |
| `AGENT_README.md` | 详细架构图、工程取舍、完整消融表与生产演进说明 |

## License

[MIT](LICENSE)
