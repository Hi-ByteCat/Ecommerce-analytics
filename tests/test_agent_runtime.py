"""End-to-end runtime tests: multi-step execution, verifier repair loop, SSE replay, HITL approval, and cancel."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from app import main
from app.agent import (
    AnalyticsAgentClient,
    ChatMessage,
    InMemoryTraceSink,
    LLMResponse,
    LLMStage,
    LLMUsage,
    RunBudget,
    ToolCall,
    TraceSink,
)
from app.models import AgentApproval, AgentEvent, AgentRun, History, Preview

ORDERS_CSV = (
    'order_id,day,region,channel,amount,status,refund,refund_day\n'
    'O-001,2026-01-10,华东,App,100.00,paid,0,\n'
    'O-002,2026-01-12,华东,网页,50.00,paid,0,\n'
    'O-003,2026-01-15,华北,App,300.00,paid,0,\n'
)


class ScriptedLLM:
    """Deterministic fake LLM returning scripted responses in sequence."""

    def __init__(self, responses: list[ChatMessage], *, tokens_per_turn: int = 120) -> None:
        self._responses = list(responses)
        self._tokens = tokens_per_turn
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append({'stage': stage, 'tool_count': len(tools) if tools else 0, 'messages': list(messages)})
        if not self._responses:
            raise AssertionError('ScriptedLLM ran out of responses')
        msg = self._responses.pop(0)
        return LLMResponse(
            model='deepseek-reasoner' if stage in ('complex_plan', 'root_cause_synthesis', 'verifier_repair') else 'deepseek-chat',
            stage=stage,
            message=msg,
            finish_reason='tool_calls' if msg.tool_calls else 'stop',
            usage=LLMUsage(prompt_tokens=self._tokens // 2, completion_tokens=self._tokens // 2, total_tokens=self._tokens),
        )


@pytest.fixture
def runtime_env(isolated_engine, tmp_path):
    main.init_db()
    with main.SessionLocal.begin() as db:
        admin = main.User(username='admin', password_hash='unused', admin=True)
        east = main.User(username='east_user', password_hash='unused', region='华东', admin=False)
        db.add_all([admin, east])
        db.flush()
        admin_id, east_id = admin.id, east.id
    admin_caller = {'id': admin_id, 'region': None, 'admin': True}
    src_id = main.import_csv(main.ImportCSV(name='主快照', csv_text=ORDERS_CSV), admin_caller)['id']
    with main.SessionLocal.begin() as db:
        db.add(main.Grant(user_id=east_id, source_id=src_id))
    return {'admin_id': admin_id, 'east_id': east_id, 'src_id': src_id, 'artifact_root': tmp_path / 'artifacts'}


def test_multistep_run_persists_events_and_forwards_trace(runtime_env):
    llm = ScriptedLLM([
        ChatMessage(
            role='assistant',
            reasoning_content='先查总量再按渠道拆解',
            tool_calls=[
                ToolCall(id='c1', name='query_metric', arguments={
                    'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                    'start_date': '2026-01-01', 'end_date': '2026-01-31',
                }),
                ToolCall(id='c2', name='breakdown_metric', arguments={
                    'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                    'start_date': '2026-01-01', 'end_date': '2026-01-31', 'dimension': 'channel',
                }),
            ],
        ),
        ChatMessage(
            role='assistant',
            content='2026-01-01 至 2026-01-31 支付金额 450.00 元，共 3 单 [R1]。渠道拆解：App 400.00 元（88.89%），网页 50.00 元（11.11%）[R2]。',
        ),
    ])
    sink = InMemoryTraceSink()
    client = AnalyticsAgentClient(
        main.SessionLocal, llm, trace_sink=sink, artifact_root=runtime_env['artifact_root']
    )

    snapshot = asyncio.run(client.run(runtime_env['admin_id'], '请对比拆解 2026-01 各渠道支付金额'))
    assert snapshot.status == 'completed'
    assert snapshot.verification is not None and snapshot.verification['passed'] is True
    assert snapshot.verification['unverified_warning'] is False

    events = client.get_events(snapshot.id, runtime_env['admin_id'])
    event_types = [e.event_type for e in events]
    assert event_types[:2] == ['run_created', 'run_started']
    assert 'tool_start' in event_types and 'tool_result' in event_types
    assert 'verify' in event_types and event_types[-1] == 'done'
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert any(r['kind'] == 'event' and r['event_type'] == 'done' for r in sink.records)


def test_verifier_repairs_hallucination_and_warns_after_two_failed_rounds(runtime_env):
    # Case 1: self-corrects on repair round 1.
    llm_recover = ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='query_metric', arguments={
                'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
        ChatMessage(role='assistant', content='2026-01 支付金额 999.99 元 [R1]。'),
        ChatMessage(role='assistant', content='2026-01 支付金额 450.00 元，共 3 单 [R1]。'),
    ])
    client_ok = AnalyticsAgentClient(main.SessionLocal, llm_recover, artifact_root=runtime_env['artifact_root'])
    snap_ok = asyncio.run(client_ok.run(runtime_env['admin_id'], '查 2026-01 支付金额'))
    assert snap_ok.status == 'completed'
    assert snap_ok.verification['passed'] is True
    assert snap_ok.verification['repair_rounds_used'] == 1
    assert snap_ok.verification['unverified_warning'] is False
    assert llm_recover.calls[-1]['stage'] == 'verifier_repair'
    assert llm_recover.calls[-1]['tool_count'] == 0

    # Case 2: keeps hallucinating through both repair rounds -> attaches [UNVERIFIED_WARNING].
    llm_bad = ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='query_metric', arguments={
                'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
        ChatMessage(role='assistant', content='2026-01 支付金额 888.88 元 [R1]。'),
        ChatMessage(role='assistant', content='2026-01 支付金额 777.77 元 [R1]。'),
        ChatMessage(role='assistant', content='2026-01 支付金额 666.66 元 [R1]。'),
    ])
    client_bad = AnalyticsAgentClient(main.SessionLocal, llm_bad, artifact_root=runtime_env['artifact_root'])
    snap_bad = asyncio.run(client_bad.run(runtime_env['admin_id'], '查 2026-01 支付金额'))
    assert snap_bad.status == 'completed'
    assert snap_bad.verification['passed'] is False
    assert snap_bad.verification['repair_rounds_used'] == 2
    assert snap_bad.verification['unverified_warning'] is True
    assert '[UNVERIFIED_WARNING]' in (snap_bad.final_answer or '')


def test_stream_bridge_replays_after_seq_and_follows_live_events(runtime_env):
    llm = ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='query_metric', arguments={
                'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
        ChatMessage(role='assistant', content='2026-01 支付金额 450.00 元 [R1]。'),
    ])
    client = AnalyticsAgentClient(main.SessionLocal, llm, artifact_root=runtime_env['artifact_root'])

    async def scenario():
        created = client.create_run(runtime_env['admin_id'], '查 2026-01 支付金额')

        async def collect(after_seq: int):
            collected = []
            async for ev in client.stream_events(created.id, runtime_env['admin_id'], after_seq=after_seq):
                collected.append(ev)
            return collected

        # Live subscriber starts after seq=1 (run_created already persisted).
        sub_task = asyncio.create_task(collect(after_seq=1))
        await asyncio.sleep(0.01)
        await client.execute_run(created.id, runtime_env['admin_id'])
        live_events = await sub_task

        # Reconnect replay from after_seq=2 after run finished.
        replayed = await collect(after_seq=2)
        return live_events, replayed

    live_events, replayed = asyncio.run(scenario())
    assert live_events[0].seq == 2 and live_events[-1].event_type == 'done'
    assert [e.seq for e in live_events] == sorted({e.seq for e in live_events})
    assert replayed[0].seq == 3 and replayed[-1].event_type == 'done'


def test_hitl_approval_pause_resume_and_reject(runtime_env):
    # Approve path
    llm = ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='create_query_preview', arguments={
                'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
        ChatMessage(role='assistant', content='审批通过，2026-01-01 至 2026-01-31 华东区支付金额 150.00 元，共 2 单 [R2]。'),
    ])
    client = AnalyticsAgentClient(main.SessionLocal, llm, artifact_root=runtime_env['artifact_root'])
    paused = asyncio.run(client.run(runtime_env['east_id'], '正式查询并留档 2026-01 支付金额'))
    assert paused.status == 'awaiting_approval'
    assert paused.pending_approval is not None
    appr_id = paused.pending_approval['id']
    preview_id = paused.pending_approval['preview_id']

    resumed = asyncio.run(client.approve(paused.id, appr_id, runtime_env['east_id'], approve=True))
    assert resumed.status == 'completed'
    assert resumed.verification['passed'] is True
    with main.SessionLocal() as db:
        assert db.get(Preview, preview_id).used is True
        assert db.get(AgentApproval, appr_id).status == 'approved'
        hist = db.scalar(select(History).where(History.preview_id == preview_id))
        assert hist is not None and str(hist.value) == '150.00' and hist.region == '华东'

    # Reject path
    llm_rej = ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='create_query_preview', arguments={
                'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
    ])
    client_rej = AnalyticsAgentClient(main.SessionLocal, llm_rej, artifact_root=runtime_env['artifact_root'])
    paused2 = asyncio.run(client_rej.run(runtime_env['east_id'], '再次预览 2026-01 支付金额'))
    rej_appr_id = paused2.pending_approval['id']
    rej_preview_id = paused2.pending_approval['preview_id']
    cancelled = asyncio.run(client_rej.approve(paused2.id, rej_appr_id, runtime_env['east_id'], approve=False, reason='日期有误'))
    assert cancelled.status == 'cancelled'
    assert cancelled.error_code == 'approval_rejected'
    with main.SessionLocal() as db:
        assert db.get(Preview, rej_preview_id).used is False
        assert db.get(AgentApproval, rej_appr_id).status == 'rejected'


def test_runtime_enforces_token_budget_hard_stop_and_strips_tools(runtime_env):
    llm = ScriptedLLM(
        [
            ChatMessage(
                role='assistant',
                tool_calls=[ToolCall(id='c1', name='query_metric', arguments={
                    'source_id': runtime_env['src_id'], 'metric': 'payment_amount',
                    'start_date': '2026-01-01', 'end_date': '2026-01-31',
                })],
            ),
            ChatMessage(role='assistant', content='已达预算上限，当前华东区支付金额 150.00 元 [R1]。'),
        ],
        tokens_per_turn=600,
    )
    client = AnalyticsAgentClient(main.SessionLocal, llm, artifact_root=runtime_env['artifact_root'])
    snap = asyncio.run(
        client.run(runtime_env['east_id'], '查支付金额', budget=RunBudget(max_steps=6, max_total_tokens=500, warn_ratio=0.8))
    )
    assert snap.status == 'completed'
    assert llm.calls[1]['tool_count'] == 0
    assert snap.usage['stop_reason'] == 'token_budget_exhausted'
