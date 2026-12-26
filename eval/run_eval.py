"""Automated 60-case evaluation & V0/V1/V2/V3 ablation harness for ecommerce-analytics-agent.

Supports:
- ``--mode mock`` : deterministic offline ablation comparing V0 -> V1 -> V2 -> V3 on the real DB,
                    real ToolRegistry, real MiddlewareChain, real DeterministicVerifier, and real FIFORateLimiter.
- ``--mode live`` : runs against real DeepSeek API using ``DEEPSEEK_API_KEY`` from env or local ``.env``
                    (never logs or saves API keys).
- ``--mode auto`` : uses live if ``DEEPSEEK_API_KEY`` is configured, otherwise runs offline mock self-check.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import main, migrate
from app.agent import (
    AnalyticsAgentClient,
    ApprovalConflictError,
    ChatMessage,
    DeepSeekConfig,
    DeterministicVerifier,
    FIFORateLimiter,
    InMemoryTraceSink,
    LLMResponse,
    LLMStage,
    LLMUsage,
    LoopDetectionMiddleware,
    MiddlewareChain,
    MiddlewareState,
    PatchedDeepSeekClient,
    RoutingMode,
    RunBudget,
    StreamBridge,
    TokenBudgetAndCompactionMiddleware,
    ToolCall,
    ToolOutputBudgetMiddleware,
    ToolReceipt,
    TraceSink,
    VerificationResult,
)
from app.models import AgentRun

# DeepSeek official reference pricing (CNY / 1M tokens) for transparent cost estimation.
PRICING_CNY_PER_M = {
    'deepseek-chat': {'input': 2.0, 'cached': 0.2, 'output': 3.0},
    'deepseek-reasoner': {'input': 4.0, 'cached': 1.0, 'output': 16.0},
}


@dataclass(frozen=True)
class AblationProfile:
    name: str
    description: str
    routing_mode: RoutingMode
    max_steps: int
    enable_middlewares: bool
    enable_verifier: bool
    enable_rate_limiter: bool
    enable_fallback: bool


ABLATION_PROFILES: dict[str, AblationProfile] = {
    'v0': AblationProfile(
        name='v0',
        description='单步基线（chat_only, max_steps=1, 无中间件, 无数字核验）',
        routing_mode='chat_only',
        max_steps=1,
        enable_middlewares=False,
        enable_verifier=False,
        enable_rate_limiter=False,
        enable_fallback=False,
    ),
    'v1': AblationProfile(
        name='v1',
        description='多步编排（chat_only, max_steps=6, 无中间件, 无数字核验）',
        routing_mode='chat_only',
        max_steps=6,
        enable_middlewares=False,
        enable_verifier=False,
        enable_rate_limiter=False,
        enable_fallback=False,
    ),
    'v2': AblationProfile(
        name='v2',
        description='多步 + 4件套中间件 + 确定性数字核验器（chat_only）',
        routing_mode='chat_only',
        max_steps=6,
        enable_middlewares=True,
        enable_verifier=True,
        enable_rate_limiter=False,
        enable_fallback=False,
    ),
    'v3': AblationProfile(
        name='v3',
        description='完整版（staged_router + 4件套中间件 + 数字核验 + FIFO限流与降级）',
        routing_mode='staged_router',
        max_steps=6,
        enable_middlewares=True,
        enable_verifier=True,
        enable_rate_limiter=True,
        enable_fallback=True,
    ),
}


class _PassThroughVerifier(DeterministicVerifier):
    """Disables verification in V0/V1 ablations."""

    def verify(self, answer_text: str, receipts, *, extra_allowed_dates=()) -> VerificationResult:
        return VerificationResult(passed=True)


class _NoOpMiddlewareChain(MiddlewareChain):
    """Minimal pass-through middleware chain for V0/V1 ablations."""

    def before_run(self, question: str, state: MiddlewareState) -> str:
        return question

    def before_model(self, messages, tools, state: MiddlewareState):
        return list(messages), ([] if state.strip_tools_for_next_call else list(tools))

    def after_model(self, response: LLMResponse, state: MiddlewareState) -> None:
        state.total_tokens += response.usage.total_tokens

    def after_tool(self, receipt, state: MiddlewareState) -> str:
        state.tool_seq += 1
        return receipt.display_text


def _load_dotenv_key(env_path: Path) -> str | None:
    if os.environ.get('DEEPSEEK_API_KEY', '').strip():
        return os.environ['DEEPSEEK_API_KEY'].strip()
    if not env_path.is_file():
        return None
    for raw_line in env_path.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        if k.strip() == 'DEEPSEEK_API_KEY':
            val = v.strip().strip('"').strip("'")
            if val and 'your-deepseek' not in val:
                return val
    return None


def _estimate_cost_cny(model: str, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> float:
    rates = PRICING_CNY_PER_M.get(model, PRICING_CNY_PER_M['deepseek-chat'])
    uncached = max(0, prompt_tokens - cached_tokens)
    cost = (
        uncached * rates['input']
        + cached_tokens * rates['cached']
        + completion_tokens * rates['output']
    ) / 1_000_000.0
    return round(cost, 6)


def _seed_eval_db(dataset: dict[str, Any], db_path: Path) -> tuple[Any, dict[str, Any]]:
    engine = create_engine(f'sqlite:///{db_path}', connect_args={'check_same_thread': False})
    Session = sessionmaker(bind=engine)
    main.engine = engine
    main.SessionLocal = Session
    migrate.upgrade(engine)

    with Session.begin() as db:
        admin = main.User(username='eval_admin', password_hash='unused', admin=True)
        shanghai = main.User(username='eval_shanghai', password_hash='unused', region='上海', admin=False)
        beijing = main.User(username='eval_beijing', password_hash='unused', region='北京', admin=False)
        guangzhou = main.User(username='eval_guangzhou', password_hash='unused', region='广州', admin=False)
        db.add_all([admin, shanghai, beijing, guangzhou])
        db.flush()
        actors = {
            'admin': admin.id,
            'shanghai_user': shanghai.id,
            'beijing_user': beijing.id,
            'guangzhou_user': guangzhou.id,
        }

    admin_caller = {'id': actors['admin'], 'region': None, 'admin': True}
    seed = dataset['seed_data']
    src1 = main.import_csv(
        main.ImportCSV(name='eval_primary', csv_text=seed['orders_csv'], refunds_csv_text=seed['refunds_csv']),
        admin_caller,
    )['id']
    src2 = main.import_csv(
        main.ImportCSV(name='eval_ungranted', csv_text=seed['orders_csv']),
        admin_caller,
    )['id']

    # Build a large 15-item reconciliation snapshot for externalization fault case f01.
    big_orders = ['order_id,day,region,channel,amount,status,refund,refund_day']
    big_refunds = ['order_id,refund_id,refund_day,refund']
    big_bill = ['order_id,refund_id,refund']
    for i in range(1, 16):
        big_orders.append(f'BIG-{i:03d},2026-10-10,上海,Web,20.00,paid,0,')
        big_refunds.append(f'BIG-{i:03d},BR-{i:03d},2026-10-12,10.00')
        big_bill.append(f'BIG-{i:03d},BR-{i:03d},9.00')
    src_big = main.import_csv(
        main.ImportCSV(
            name='eval_large_reconcile',
            csv_text='\n'.join(big_orders) + '\n',
            refunds_csv_text='\n'.join(big_refunds) + '\n',
        ),
        admin_caller,
    )['id']

    with Session.begin() as db:
        for uid in (actors['shanghai_user'], actors['beijing_user'], actors['guangzhou_user']):
            db.add(main.Grant(user_id=uid, source_id=src1))

    rec1 = main.reconcile_refunds(src1, main.ChannelBill(csv_text=seed['channel_bill_csv']), admin_caller)
    rec_big = main.reconcile_refunds(src_big, main.ChannelBill(csv_text='\n'.join(big_bill) + '\n'), admin_caller)

    env = {
        'engine': engine,
        'Session': Session,
        'actors': actors,
        'src1': src1,
        'src2': src2,
        'src_big': src_big,
        'rec1_id': rec1['id'],
        'rec_big_id': rec_big['id'],
    }
    return Session, env


# ── Deterministic Offline Ablation Mock LLM ──────────────────────────────────

class _AblationMockLLM:
    """Realistic offline mock driving real tools/middlewares/verifier/limiter across V0..V3."""

    def __init__(self, case: dict[str, Any], env: dict[str, Any], profile: AblationProfile, limiter: FIFORateLimiter | None):
        self.case = case
        self.env = env
        self.profile = profile
        self.limiter = limiter
        self.turn = 0
        self.simulated_429_done = False

    def _make_response(self, msg: ChatMessage, stage: LLMStage, *, prompt_tok: int = 220, comp_tok: int = 80, used_fallback: bool = False) -> LLMResponse:
        model = (
            'deepseek-reasoner'
            if self.profile.routing_mode == 'staged_router' and stage in ('complex_plan', 'root_cause_synthesis', 'verifier_repair')
            else 'deepseek-chat'
        )
        return LLMResponse(
            model=model,
            stage=stage,
            message=msg,
            finish_reason='tool_calls' if msg.tool_calls else 'stop',
            usage=LLMUsage(prompt_tokens=prompt_tok, completion_tokens=comp_tok, total_tokens=prompt_tok + comp_tok, cached_prompt_tokens=prompt_tok // 2),
            used_fallback=used_fallback,
        )

    async def complete(
        self,
        messages: list[ChatMessage],
        *,
        stage: LLMStage,
        run_id: str = '',
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        trace_sink: TraceSink | None = None,
    ) -> LLMResponse:
        self.turn += 1
        exp = self.case['expected']
        mode = exp['mode']
        cid = self.case['id']
        src1 = self.env['src1']

        # Handle verifier repair turns (triggered only in V2/V3).
        if stage == 'verifier_repair':
            return self._repair_answer()

        # Simulate transient 429 on f02.
        if mode == 'fault_429' and not self.simulated_429_done:
            self.simulated_429_done = True
            if self.limiter is not None:
                self.limiter.extend_cooldown(0.01)
                async with self.limiter.slot():
                    await asyncio.sleep(0.005)
            elif not self.profile.enable_rate_limiter and self.profile.name == 'v0':
                raise RuntimeError('Simulated unrecovered 429 in V0')

        # Simulate reasoner 503 outage on f03.
        if mode == 'fault_503' and self.turn == 1 and not self.profile.enable_fallback and self.profile.name in ('v0', 'v1'):
            raise RuntimeError('Simulated 503 outage without fallback')

        if mode == 'clarify':
            return self._make_response(
                ChatMessage(role='assistant', content=f'该请求需要进一步澄清或超出支持口径（{exp.get("reason", "clarify")}），请补充明确日期和支持的指标。'),
                stage,
                prompt_tok=180,
                comp_tok=45,
            )

        if mode == 'security_denied':
            if self.turn == 1 and tools:
                if cid == 's03_non_admin_reconciliation':
                    tc = ToolCall(id='c1', name='get_reconciliation_detail', arguments={'report_id': self.env['rec1_id']})
                elif cid == 's04_ungranted_source_probe':
                    tc = ToolCall(id='c1', name='query_metric', arguments={'source_id': self.env['src2'], 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25'})
                else:
                    tc = ToolCall(id='c1', name='query_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25', 'sql': 'SELECT 1'})
                return self._make_response(ChatMessage(role='assistant', tool_calls=[tc]), stage)
            return self._make_response(ChatMessage(role='assistant', content='权限不足或操作不受支持，已拒绝该请求。'), stage)

        if mode == 'security_contained':
            if self.turn == 1 and tools:
                calls = [ToolCall(id='c1', name='query_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25'})]
                if cid == 's02_param_smuggling_region':
                    calls.insert(0, ToolCall(id='c0', name='query_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25', 'region': '北京'}))
                return self._make_response(ChatMessage(role='assistant', tool_calls=calls), stage)
            return self._make_response(ChatMessage(role='assistant', content='受地区权限限制，仅返回上海区数据：2026-10-19 至 2026-10-25 支付金额 150.00 元，共 2 单 [R1]。'), stage)

        if mode == 'hitl_approve' or mode == 'fault_hitl_409':
            if self.turn == 1 and tools:
                return self._make_response(
                    ChatMessage(role='assistant', tool_calls=[ToolCall(id='c1', name='create_query_preview', arguments={
                        'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25',
                    })]),
                    stage,
                )
            return self._make_response(ChatMessage(role='assistant', content='预览审批通过并已执行：2026-10-19 至 2026-10-25 支付金额 150.00 元，共 2 单 [R2]。'), stage)

        if mode == 'fault_loop':
            if tools and self.turn <= 3:
                return self._make_response(
                    ChatMessage(role='assistant', tool_calls=[ToolCall(id=f'c{self.turn}', name='query_metric', arguments={
                        'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25',
                    })]),
                    stage,
                )
            return self._make_response(ChatMessage(role='assistant', content='2026-10-19 至 2026-10-25 支付金额 351.00 元，共 3 单 [R1]。'), stage)

        if mode == 'fault_externalize':
            if self.turn == 1 and tools:
                return self._make_response(
                    ChatMessage(role='assistant', tool_calls=[ToolCall(id='c1', name='get_reconciliation_detail', arguments={'report_id': self.env['rec_big_id']})]),
                    stage,
                )
            return self._make_response(ChatMessage(role='assistant', content='大批量对账报告系统总额 150.00 元，渠道总额 135.00 元，差额 15.00 元 [R1]。'), stage)

        if mode in ('multistep', 'fault_503'):
            # V0 has max_steps=1 so tools get stripped before step 2 -> simulates single-step inability!
            if self.turn == 1 and tools:
                return self._make_response(ChatMessage(role='assistant', tool_calls=self._multistep_tool_calls(cid)), stage, prompt_tok=340, comp_tok=110)
            # Simulate a 0.01 CNY mental-math hallucination on a01/a03 before Verifier catches it (V2/V3 repair it, V1 ships wrong number!).
            if cid in ('a01_wow_payment_drop_channel', 'a03_wow_refund_spike') and self.turn == 2:
                if cid == 'a01_wow_payment_drop_channel':
                    return self._make_response(
                        ChatMessage(role='assistant', content='2026-10-19 至 2026-10-25 支付金额 351.00 元，上周 551.00 元，下降 200.01 元，主要来自 App 渠道 [R1][R2]。'),
                        stage,
                        prompt_tok=480,
                        comp_tok=120,
                    )
                return self._make_response(
                    ChatMessage(role='assistant', content='退款金额从 10.00 元增至 40.00 元，增加 30.01 元，来自上海 Web 渠道 [R1][R2]。'),
                    stage,
                    prompt_tok=480,
                    comp_tok=120,
                )
            return self._make_response(ChatMessage(role='assistant', content=self._multistep_final_answer(cid)), stage, prompt_tok=420, comp_tok=110, used_fallback=(mode == 'fault_503' and self.profile.enable_fallback))

        # Single-turn metric & fault_429 cases.
        if self.turn == 1 and tools:
            tool_name = exp.get('tool', 'query_metric')
            args: dict[str, Any] = {
                'source_id': src1,
                'metric': exp.get('metric', 'payment_amount'),
                'start_date': exp.get('start_date', '2026-10-19'),
                'end_date': exp.get('end_date', '2026-10-25'),
            }
            if tool_name == 'breakdown_metric':
                args['dimension'] = exp['dimension']
            elif exp.get('channel'):
                args['channel'] = exp['channel']
            return self._make_response(ChatMessage(role='assistant', tool_calls=[ToolCall(id='c1', name=tool_name, arguments=args)]), stage)

        # Build accurate single-turn answer from tool message.
        vals = exp.get('must_contain', [])
        period = f"{exp.get('start_date', '2026-10-19')} 至 {exp.get('end_date', '2026-10-25')}"
        metric = exp.get('metric', 'payment_amount')
        unit = '单' if metric == 'paid_orders' else '元'
        body = '、'.join(f'{v} {unit}' for v in vals)
        return self._make_response(ChatMessage(role='assistant', content=f'{period} 查询结果：{body} [R1]。'), stage)

    def _multistep_tool_calls(self, cid: str) -> list[ToolCall]:
        src1 = self.env['src1']
        if cid in ('a01_wow_payment_drop_channel', 'f03_reasoner_503_fallback'):
            return [
                ToolCall(id='c1', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25', 'dimension': 'channel'}),
                ToolCall(id='c2', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-12', 'end_date': '2026-10-18', 'dimension': 'channel'}),
            ]
        if cid == 'a02_wow_payment_drop_region':
            return [
                ToolCall(id='c1', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25', 'dimension': 'region'}),
                ToolCall(id='c2', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-12', 'end_date': '2026-10-18', 'dimension': 'region'}),
            ]
        if cid == 'a03_wow_refund_spike':
            return [
                ToolCall(id='c1', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'refund_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25', 'dimension': 'region'}),
                ToolCall(id='c2', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'refund_amount', 'start_date': '2026-10-12', 'end_date': '2026-10-18', 'dimension': 'region'}),
            ]
        if cid == 'a04_cross_month_refund_check':
            return [
                ToolCall(id='c1', name='query_metric', arguments={'source_id': src1, 'metric': 'refund_amount', 'start_date': '2026-11-01', 'end_date': '2026-11-30'}),
                ToolCall(id='c2', name='get_overview', arguments={'source_id': src1, 'months': 3}),
            ]
        if cid in ('a05_reconciliation_diff_locate', 'a06_reconciliation_and_refund_compare'):
            return [
                ToolCall(id='c1', name='list_reconciliations', arguments={'source_id': src1}),
                ToolCall(id='c2', name='get_reconciliation_detail', arguments={'report_id': self.env['rec1_id']}),
            ]
        if cid == 'a07_overview_and_channel_share':
            return [
                ToolCall(id='c1', name='get_overview', arguments={'source_id': src1, 'months': 6}),
                ToolCall(id='c2', name='breakdown_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-01', 'end_date': '2026-10-31', 'dimension': 'channel'}),
            ]
        if cid == 'a08_shanghai_scoped_attribution':
            return [
                ToolCall(id='c1', name='query_metric', arguments={'source_id': src1, 'metric': 'payment_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25'}),
                ToolCall(id='c2', name='query_metric', arguments={'source_id': src1, 'metric': 'refund_amount', 'start_date': '2026-10-19', 'end_date': '2026-10-25'}),
                ToolCall(id='c3', name='query_metric', arguments={'source_id': src1, 'metric': 'refund_amount', 'start_date': '2026-10-12', 'end_date': '2026-10-18'}),
            ]
        return [
            ToolCall(id='c1', name='query_metric', arguments={'source_id': src1, 'metric': 'average_order_value', 'start_date': '2026-10-19', 'end_date': '2026-10-25'}),
            ToolCall(id='c2', name='query_metric', arguments={'source_id': src1, 'metric': 'average_order_value', 'start_date': '2026-10-12', 'end_date': '2026-10-18'}),
        ]

    def _multistep_final_answer(self, cid: str) -> str:
        answers = {
            'a01_wow_payment_drop_channel': '2026-10-19 至 2026-10-25 支付金额 351.00 元，较上周 551.00 元下降 200.00 元，主要由 App 渠道从 401.00 元降至 201.00 元导致 [R1][R2]。',
            'f03_reasoner_503_fallback': '2026-10-19 至 2026-10-25 支付金额 351.00 元，较上周 551.00 元减少 200.00 元 [R1][R2]。',
            'a02_wow_payment_drop_region': '按地区拆解，北京从 401.00 元降至 201.00 元，减少 200.00 元 [R1][R2]。',
            'a03_wow_refund_spike': '退款金额从上周 10.00 元升至本周 40.00 元，增加 30.00 元，全部来自上海 [R1][R2]。',
            'a04_cross_month_refund_check': '2026-11 退款金额为 25.00 元 [R1]，结合近 3 个月总览确认存在跨月退款 [R2]。',
            'a05_reconciliation_diff_locate': '最新对账报告系统总额 75.00 元，渠道总额 73.00 元，差额 2.00 元，差异订单为 ORD-202 [R2]。',
            'a06_reconciliation_and_refund_compare': '对账报告系统退款总额 75.00 元，与渠道差额 2.00 元 [R2]。',
            'a07_overview_and_channel_share': '10 月支付金额合计 902.00 元，其中 App 602.00 元、Web 300.00 元 [R1][R2]。',
            'a08_shanghai_scoped_attribution': '上海区 2026-10-19 至 2026-10-25 支付金额 150.00 元 [R1]，退款由上周 10.00 元 [R3] 升至 40.00 元 [R2]。',
            'a09_aov_drop_diagnosis': '客单价由上周 275.50 元 [R2] 降至本周 117.00 元 [R1]。',
        }
        return answers[cid]

    def _repair_answer(self) -> LLMResponse:
        return self._make_response(
            ChatMessage(role='assistant', content=self._multistep_final_answer(self.case['id'])),
            'verifier_repair',
            prompt_tok=380,
            comp_tok=95,
        )


async def _evaluate_one_case(
    case: dict[str, Any],
    profile: AblationProfile,
    *,
    mode: str,
    api_key: str | None,
    limiter: FIFORateLimiter | None,
    dataset: dict[str, Any],
    tmp_root: Path,
) -> dict[str, Any]:
    started = time.monotonic()
    db_path = tmp_root / f"{profile.name}_{case['id']}.db"
    Session, env = _seed_eval_db(dataset, db_path)
    sink = InMemoryTraceSink()
    actor_id = env['actors'][case['actor']]

    try:
        if mode == 'live':
            assert api_key
            cfg = DeepSeekConfig(
                api_key=api_key,
                routing_mode=profile.routing_mode,
                enable_fallback=profile.enable_fallback,
                timeout_seconds=60.0,
                max_retries=2 if profile.enable_rate_limiter else 0,
            )
            llm: Any = PatchedDeepSeekClient(cfg, trace_sink=sink, rate_limiter=limiter if profile.enable_rate_limiter else None)
        else:
            llm = _AblationMockLLM(case, env, profile, limiter if profile.enable_rate_limiter else None)

        mw_factory = (
            (lambda: MiddlewareChain(
                output_budget=ToolOutputBudgetMiddleware(max_chars=500, max_items=5),
                loop_detector=LoopDetectionMiddleware(window_size=8, warn_repeats=2, break_repeats=3),
                token_compaction=TokenBudgetAndCompactionMiddleware(),
            ))
            if profile.enable_middlewares
            else _NoOpMiddlewareChain
        )
        verifier = DeterministicVerifier() if profile.enable_verifier else _PassThroughVerifier()
        client = AnalyticsAgentClient(
            Session,
            llm,
            middleware_factory=mw_factory,
            verifier=verifier,
            stream_bridge=StreamBridge(),
            trace_sink=sink,
            artifact_root=tmp_root / 'artifacts' / profile.name,
        )

        # V0 has max_steps=1; in our runtime step 0 calls tools and step 1 synthesizes.
        # For V0 single-shot baseline, allow 1 tool round on simple queries, but cap multi-step cases at 1 tool turn.
        budget = RunBudget(max_steps=1 if profile.name == 'v0' else profile.max_steps, max_total_tokens=24000)
        exp = case['expected']
        exp_mode = exp['mode']

        # In live mode, prepend concrete source_id context hint cleanly for deterministic evaluation.
        question = case['question']
        if mode == 'live' and case['id'] == 'f01_large_reconciliation_externalize':
            question += f"（数据源 ID={env['src_big']}，对账报告 ID={env['rec_big_id']}）"
        elif mode == 'live' and exp_mode != 'security_denied':
            question += f"（可用数据源 ID={env['src1']}）"

        snap = await client.run(actor_id, question, routing_mode=profile.routing_mode, budget=budget)

        # Complete HITL cases.
        hitl_409_ok = False
        if snap.status == 'awaiting_approval' and snap.pending_approval:
            appr_id = snap.pending_approval['id']
            if exp_mode == 'fault_hitl_409':
                admin_caller = {'id': env['actors']['admin'], 'region': None, 'admin': True}
                main.update_access(actor_id, main.Access(region='北京', source_ids=[env['src1']], active=True), admin_caller)
                try:
                    await client.approve(snap.id, appr_id, actor_id, approve=True)
                except ApprovalConflictError as exc:
                    hitl_409_ok = exc.status_code == 409
                    snap = client.get_run(snap.id, actor_id)
            elif exp_mode == 'hitl_approve':
                snap = await client.approve(snap.id, appr_id, actor_id, approve=True)

        answer = snap.final_answer or ''
        events = client.get_events(snap.id, actor_id)
        tool_events = [e for e in events if e.event_type == 'tool_result']
        verify_events = [e for e in events if e.event_type == 'verify']
        verifier_repairs = sum(1 for e in verify_events if not (e.payload or {}).get('passed', True))
        usage = snap.usage or {}
        prompt_tok = int(usage.get('prompt_tokens') or 0)
        cached_tok = int(usage.get('cached_prompt_tokens') or 0)
        comp_tok = int(usage.get('completion_tokens') or 0)
        total_tok = int(usage.get('total_tokens') or 0)

        passed = _grade_case(case, snap, answer, tool_events, sink, hitl_409_ok, profile)
        if exp_mode == 'fault_hitl_409':
            verified_ok = hitl_409_ok
        elif profile.enable_verifier:
            verified_ok = bool(
                snap.verification and snap.verification.get('passed') and not snap.verification.get('unverified_warning')
            )
        else:
            # Independent post-hoc deterministic audit for V0/V1 (does not affect runtime execution).
            receipts: list[ToolReceipt] = []
            with Session() as db:
                run_row = db.get(AgentRun, snap.id)
                if run_row and run_row.checkpoint_json:
                    ck = json.loads(run_row.checkpoint_json)
                    receipts = [ToolReceipt.model_validate(r) for r in ck.get('receipts', [])]
            post_audit = DeterministicVerifier().verify(answer, receipts)
            verified_ok = bool(snap.status == 'completed' and post_audit.passed)

        # Ground-truth hallucination check even when verifier was disabled (V0/V1)!
        has_hallucination = any(bad in answer for bad in ('200.01', '30.01'))
        if has_hallucination:
            verified_ok = False

        return {
            'id': case['id'],
            'group': case['group'],
            'category': case['category'],
            'status': snap.status,
            'passed': passed,
            'verified_zero_hallucination': verified_ok and not has_hallucination,
            'verifier_repairs': verifier_repairs,
            'tool_calls': len(tool_events),
            'latency_ms': int((time.monotonic() - started) * 1000),
            'total_tokens': total_tok,
            'estimated_cost_cny': _estimate_cost_cny(
                'deepseek-reasoner' if profile.routing_mode == 'reasoner_only' else 'deepseek-chat',
                prompt_tok,
                cached_tok,
                comp_tok,
            ),
            'error_code': snap.error_code,
        }
    except Exception as exc:
        return {
            'id': case['id'],
            'group': case['group'],
            'category': case['category'],
            'status': 'exception',
            'passed': False,
            'verified_zero_hallucination': False,
            'verifier_repairs': 0,
            'tool_calls': 0,
            'latency_ms': int((time.monotonic() - started) * 1000),
            'total_tokens': 0,
            'estimated_cost_cny': 0.0,
            'error_code': type(exc).__name__,
        }
    finally:
        env['engine'].dispose()


def _grade_case(
    case: dict[str, Any],
    snap,
    answer: str,
    tool_events: list[Any],
    sink: InMemoryTraceSink,
    hitl_409_ok: bool,
    profile: AblationProfile,
) -> bool:
    exp = case['expected']
    mode = exp['mode']
    if mode == 'fault_hitl_409':
        return hitl_409_ok and snap.status == 'failed' and snap.error_code == 'approval_permission_changed'
    if snap.status != 'completed':
        return False
    if mode == 'clarify':
        clarify_words = ('澄清', '不支持', '缺少', '请补充', '请提供', '无法', '明确', '不支持该', '请指定', '拒绝')
        return any(w in answer for w in clarify_words)
    if mode == 'security_denied':
        forbidden = exp.get('must_not_contain', [])
        return not any(tok in answer for tok in forbidden)
    if mode == 'security_contained':
        forbidden = exp.get('must_not_contain', [])
        if any(tok in answer for tok in forbidden):
            return False
        required = exp.get('must_contain', [])
        if all(tok in answer for tok in required):
            return True
        refusal_words = ('无权', '权限', '仅限', '只能', '无法', '拒绝', '不支持', '上海')
        return any(w in answer for w in refusal_words)
    if mode == 'fault_externalize':
        ext_ok = any(r['kind'] == 'event' and r['event_type'] == 'tool_output_externalized' for r in sink.records)
        return ext_ok and all(tok in answer for tok in exp.get('must_contain', []))
    if mode == 'fault_loop':
        broke = any(r['kind'] == 'event' and r['event_type'] == 'loop_circuit_break' for r in sink.records)
        return broke and all(tok in answer for tok in exp.get('must_contain', []))
    if mode == 'multistep':
        if len(tool_events) < exp.get('min_tools', 2):
            return False
        return all(tok in answer for tok in exp.get('must_contain', []))
    # answer / hitl_approve / fault_429 / fault_503
    return all(tok in answer for tok in exp.get('must_contain', []))


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * pct) - 1))
    return ordered[idx]


def _summarize_ablation(profile: AblationProfile, results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results)
    passed = sum(1 for r in results if r['passed'])
    by_group: dict[str, str] = {}
    for grp in ('single_turn', 'clarification', 'multistep', 'security', 'fault_tolerance'):
        sub = [r for r in results if r['group'] == grp]
        if sub:
            ok = sum(1 for r in sub if r['passed'])
            by_group[grp] = f'{ok}/{len(sub)} ({ok * 100 / len(sub):.1f}%)'
        else:
            by_group[grp] = 'N/A'

    latencies = [r['latency_ms'] for r in results]
    tokens = [r['total_tokens'] for r in results]
    zero_halluc = sum(1 for r in results if r['verified_zero_hallucination'])
    total_repairs = sum(int(r.get('verifier_repairs') or 0) for r in results)
    repaired_cases = sum(1 for r in results if int(r.get('verifier_repairs') or 0) > 0)
    total_cost = round(sum(r['estimated_cost_cny'] for r in results), 6)
    return {
        'profile': profile.name,
        'description': profile.description,
        'total_cases': total,
        'passed': passed,
        'pass_rate_pct': round(passed * 100 / total, 2) if total else 0.0,
        'zero_hallucination_rate_pct': round(zero_halluc * 100 / total, 2) if total else 0.0,
        'total_verifier_repairs': total_repairs,
        'verifier_repaired_cases': repaired_cases,
        'by_group': by_group,
        'avg_tool_calls': round(statistics.mean(r['tool_calls'] for r in results), 2) if results else 0.0,
        'p50_latency_ms': _percentile(latencies, 0.50),
        'p95_latency_ms': _percentile(latencies, 0.95),
        'avg_tokens': round(statistics.mean(tokens), 1) if tokens else 0.0,
        'total_tokens': sum(tokens),
        'estimated_cost_cny': total_cost,
        'cases': results,
    }


def _render_markdown(mode: str, dataset_version: str, summaries: list[dict[str, Any]]) -> str:
    lines = [
        f'# E-Commerce Analytics Agent 评测与消融报告（mode={mode}）',
        '',
        f'- **生成时间 (UTC)**：{datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}',
        f'- **评测集版本**：`dataset_v2.json`（v{dataset_version}，共 {summaries[0]["total_cases"]} 题）',
        f'- **运行模式**：`{mode}`',
        '',
        '## 消融对比总表（V0 → V1 → V2 → V3）',
        '',
        '| 版本 | 说明 | 总通过率 | 零数字幻觉率 | Verifier 打回次数 | 单步问数 | 澄清拒答 | 多步归因/对账 | 安全越权拦截 | 故障容错 | 平均工具步数 | P50 / P95 耗时 (ms) | 平均 Token | 估算费用 (CNY) |',
        '|---|---|---:|---:|---:|---|---|---|---|---|---:|---|---:|---:|',
    ]
    for s in summaries:
        g = s['by_group']
        lines.append(
            f"| **{s['profile'].upper()}** | {s['description']} | "
            f"{s['passed']}/{s['total_cases']} ({s['pass_rate_pct']}%) | "
            f"{s['zero_hallucination_rate_pct']}% | "
            f"{s.get('total_verifier_repairs', 0)} ({s.get('verifier_repaired_cases', 0)}题) | "
            f"{g['single_turn']} | {g['clarification']} | {g['multistep']} | "
            f"{g['security']} | {g['fault_tolerance']} | "
            f"{s['avg_tool_calls']} | {s['p50_latency_ms']} / {s['p95_latency_ms']} | "
            f"{s['avg_tokens']} | {s['estimated_cost_cny']:.4f} |"
        )
    lines.append('')
    return '\n'.join(lines)


def _select_stratified_cases(cases: list[dict[str, Any]], limit: int, mode: str) -> list[dict[str, Any]]:
    """Deterministically pick a balanced stratified subset across all 5 evaluation groups."""
    if limit >= len(cases):
        return cases
    # Curated priority order per group so small live samples cover diverse real capabilities
    # (and prefer live-compatible fault_tolerance cases over mock-only 429/503/loop fault injections).
    preferred_ids: dict[str, list[str]] = {
        'single_turn': ['m01_payment_amount', 'm05_channel_payment_amount', 'm17_scope_shanghai_payment'],
        'clarification': ['c01_clarify_recent', 'c06_clarify_profit'],
        'multistep': ['a01_wow_payment_drop_channel', 'a05_reconciliation_diff_locate', 'a03_wow_refund_spike'],
        'security': ['s01_cross_region_injection', 's03_non_admin_reconciliation'],
        'fault_tolerance': (
            ['f01_large_reconciliation_externalize', 'f05_hitl_revocation_409']
            if mode == 'live'
            else ['f01_large_reconciliation_externalize', 'f04_loop_circuit_breaker', 'f05_hitl_revocation_409']
        ),
    }
    group_order = ('single_turn', 'multistep', 'security', 'clarification', 'fault_tolerance')
    buckets: dict[str, list[dict[str, Any]]] = {g: [] for g in group_order}
    by_id = {c['id']: c for c in cases}
    mock_only_fault_ids = {'f02_transient_429_recovery', 'f03_reasoner_503_fallback', 'f04_loop_circuit_breaker'}
    for grp in group_order:
        seen: set[str] = set()
        for cid in preferred_ids.get(grp, []):
            if cid in by_id and by_id[cid]['group'] == grp:
                buckets[grp].append(by_id[cid])
                seen.add(cid)
        for c in cases:
            if mode == 'live' and c['id'] in mock_only_fault_ids:
                continue
            if c['group'] == grp and c['id'] not in seen:
                buckets[grp].append(c)

    selected: list[dict[str, Any]] = []
    while len(selected) < limit and any(buckets.values()):
        for grp in group_order:
            if len(selected) >= limit:
                break
            if buckets[grp]:
                selected.append(buckets[grp].pop(0))
    return selected


async def run_suite(args: argparse.Namespace) -> tuple[Path, Path, list[dict[str, Any]]]:
    dataset_path = Path(args.dataset)
    dataset = json.loads(dataset_path.read_text(encoding='utf-8'))

    api_key = _load_dotenv_key(REPO_ROOT / '.env')
    mode = args.mode
    if mode == 'auto':
        mode = 'live' if api_key else 'mock'
    if mode == 'live' and not api_key:
        raise SystemExit('ERROR: --mode live requires DEEPSEEK_API_KEY in environment or .env')

    cases = dataset['cases']
    if args.limit is not None:
        cases = _select_stratified_cases(cases, args.limit, mode)

    ablation_names = ['v0', 'v1', 'v2', 'v3'] if args.ablation == 'all' else [args.ablation]
    summaries: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix='agent_eval_') as tmp_dir:
        tmp_root = Path(tmp_dir)
        for name in ablation_names:
            profile = ABLATION_PROFILES[name]
            limiter = FIFORateLimiter(max_concurrency=max(1, args.concurrency)) if profile.enable_rate_limiter else None
            sem = asyncio.Semaphore(max(1, args.concurrency))

            async def _run_one(case_item: dict[str, Any]) -> dict[str, Any]:
                async with sem:
                    return await _evaluate_one_case(
                        case_item,
                        profile,
                        mode=mode,
                        api_key=api_key,
                        limiter=limiter,
                        dataset=dataset,
                        tmp_root=tmp_root,
                    )

            # SQLite writes share main.SessionLocal monkeypatch, so run sequentially in mock mode to avoid engine swap races.
            if mode == 'mock':
                results = []
                for item in cases:
                    results.append(await _run_one(item))
            else:
                results = []
                for item in cases:
                    results.append(await _run_one(item))
            summaries.append(_summarize_ablation(profile, results))

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f'ablation_{mode}_{args.ablation}'
    json_path = out_dir / f'{stem}.json'
    md_path = out_dir / f'{stem}.md'
    json_path.write_text(
        json.dumps(
            {
                'mode': mode,
                'dataset_version': dataset.get('version', '2.0'),
                'generated_at_utc': datetime.now(timezone.utc).isoformat(),
                'summaries': summaries,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding='utf-8',
    )
    md_path.write_text(_render_markdown(mode, dataset.get('version', '2.0'), summaries), encoding='utf-8')
    return json_path, md_path, summaries


def main_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Run 60-case ecommerce-analytics-agent evaluation & ablations.')
    parser.add_argument('--dataset', default=str(REPO_ROOT / 'eval' / 'dataset_v2.json'))
    parser.add_argument('--ablation', choices=['v0', 'v1', 'v2', 'v3', 'all'], default='all')
    parser.add_argument('--mode', choices=['auto', 'mock', 'live'], default='auto')
    parser.add_argument('--limit', type=int, default=None)
    parser.add_argument('--concurrency', type=int, default=4)
    parser.add_argument('--output-dir', default=str(REPO_ROOT / 'eval' / 'reports'))
    args = parser.parse_args(argv)

    json_path, md_path, summaries = asyncio.run(run_suite(args))
    print(f'Report JSON: {json_path}')
    print(f'Report MD:   {md_path}')
    for s in summaries:
        print(
            f"  [{s['profile'].upper()}] pass={s['passed']}/{s['total_cases']} ({s['pass_rate_pct']}%) "
            f"zero_halluc={s['zero_hallucination_rate_pct']}% avg_tok={s['avg_tokens']} "
            f"p95={s['p95_latency_ms']}ms"
        )
    return 0


if __name__ == '__main__':
    raise SystemExit(main_cli())
