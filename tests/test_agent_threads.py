"""Tests for multi-turn thread_id session memory, cross-user isolation, and v6->v7 migration."""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import inspect

from app import main, migrate
from app.agent import (
    AgentPermissionError,
    AnalyticsAgentClient,
    ChatMessage,
    LLMResponse,
    LLMUsage,
    ToolCall,
)
from app.models import Order, Source, User


@pytest.fixture
def thread_env(isolated_engine):
    main.init_db()
    with main.SessionLocal.begin() as db:
        admin = User(username='thr_admin', password_hash='unused', admin=True)
        sh = User(username='thr_shanghai', password_hash='unused', region='上海', admin=False)
        src = Source(name='多轮测试账套', version=1)
        db.add_all([admin, sh, src])
        db.flush()
        db.add_all([
            Order(source_id=src.id, order_id='T-1', day=date(2026, 12, 15), region='北京', channel='App', status='paid', amount_cents=20000, refund_cents=0),
            Order(source_id=src.id, order_id='T-2', day=date(2026, 12, 16), region='上海', channel='Web', status='paid', amount_cents=12000, refund_cents=0),
        ])
        db.add(main.Grant(user_id=sh.id, source_id=src.id))
        return {'admin_id': admin.id, 'sh_id': sh.id, 'src_id': src.id}


def test_v6_to_v7_migration_adds_thread_id_idempotently(isolated_engine):
    main.init_db()
    with isolated_engine.begin() as conn:
        # Simulate a v6 SQLite database without agent_runs.thread_id
        conn.exec_driver_sql('DROP TABLE agent_approvals')
        conn.exec_driver_sql('DROP TABLE agent_events')
        conn.exec_driver_sql('DROP TABLE agent_runs')
        conn.exec_driver_sql("""
            CREATE TABLE agent_runs (
                id VARCHAR(64) PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_id INTEGER,
                status VARCHAR(32) NOT NULL,
                routing_mode VARCHAR(32) NOT NULL,
                question TEXT NOT NULL,
                pinned_goal TEXT,
                final_answer TEXT,
                checkpoint_json TEXT,
                verification_json TEXT,
                usage_json TEXT,
                error_code VARCHAR(64),
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
        """)
        conn.exec_driver_sql('CREATE TABLE agent_events (id INTEGER PRIMARY KEY, run_id VARCHAR(64), seq INTEGER, event_type VARCHAR(48), payload_json TEXT, created_at TIMESTAMP)')
        conn.exec_driver_sql('CREATE TABLE agent_approvals (id VARCHAR(64) PRIMARY KEY, run_id VARCHAR(64), user_id INTEGER, preview_id VARCHAR(64), tool_name VARCHAR(64), request_payload TEXT, status VARCHAR(24), decision_reason TEXT, created_at TIMESTAMP, decided_at TIMESTAMP)')
        conn.exec_driver_sql('UPDATE schema_version SET version=6')

    assert migrate.upgrade(isolated_engine) == 7
    assert migrate.upgrade(isolated_engine) == 7
    cols = {c['name'] for c in inspect(isolated_engine).get_columns('agent_runs')}
    assert 'thread_id' in cols


@pytest.mark.anyio
async def test_multi_turn_thread_injects_prior_context_and_blocks_cross_user(thread_env):
    captured: list[list[ChatMessage]] = []

    class _MultiTurnLLM:
        def __init__(self):
            self.turn = 0

        async def complete(self, messages, *, stage, run_id, tools=None, trace_sink=None):
            captured.append(list(messages))
            self.turn += 1
            if self.turn == 1:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(
                        role='assistant',
                        tool_calls=[ToolCall(
                            id='tc1',
                            name='query_metric',
                            arguments={'source_id': thread_env['src_id'], 'metric': 'payment_amount', 'start_date': '2026-12-01', 'end_date': '2026-12-31'},
                        )],
                    ),
                    usage=LLMUsage(prompt_tokens=80, completion_tokens=30, total_tokens=110),
                )
            if self.turn == 2:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(role='assistant', content='2026-12 支付总额为 320.00 元 [R1]。'),
                    usage=LLMUsage(prompt_tokens=110, completion_tokens=25, total_tokens=135),
                )
            if self.turn == 3:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(
                        role='assistant',
                        tool_calls=[ToolCall(
                            id='tc2',
                            name='breakdown_metric',
                            arguments={'source_id': thread_env['src_id'], 'metric': 'payment_amount', 'start_date': '2026-12-01', 'end_date': '2026-12-31', 'dimension': 'region'},
                        )],
                    ),
                    usage=LLMUsage(prompt_tokens=130, completion_tokens=30, total_tokens=160),
                )
            return LLMResponse(
                model='deepseek-chat',
                stage=stage,
                message=ChatMessage(role='assistant', content='按地区拆解：北京 200.00 元、上海 120.00 元 [R1]。'),
                usage=LLMUsage(prompt_tokens=150, completion_tokens=30, total_tokens=180),
            )

    client = AnalyticsAgentClient(lambda: main.SessionLocal(), _MultiTurnLLM())
    snap1 = await client.run(thread_env['admin_id'], '2026-12 支付总额是多少？', source_id=thread_env['src_id'])
    assert snap1.status == 'completed'
    assert snap1.thread_id and snap1.thread_id.startswith('thr_')

    # Turn 2 in same thread receives prior Q/A summary and emits thread_context_loaded.
    snap2 = await client.run(
        thread_env['admin_id'],
        '那按地区拆解呢？',
        source_id=thread_env['src_id'],
        thread_id=snap1.thread_id,
    )
    assert snap2.status == 'completed'
    assert snap2.thread_id == snap1.thread_id
    events2 = client.get_events(snap2.id, thread_env['admin_id'])
    assert any(e.event_type == 'thread_context_loaded' and e.payload['prior_turns'] == 1 for e in events2)

    turn2_sys = '\n'.join(m.content or '' for m in captured[2] if m.role == 'system')
    assert '320.00' in turn2_sys
    assert 'ActorScope' in turn2_sys

    # Cross-user reuse of another user's thread_id is strictly forbidden (403).
    with pytest.raises(AgentPermissionError) as exc_info:
        client.create_run(thread_env['sh_id'], '偷看管理员会话', source_id=thread_env['src_id'], thread_id=snap1.thread_id)
    assert exc_info.value.status_code == 403
