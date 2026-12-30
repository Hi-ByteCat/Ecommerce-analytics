"""HTTP, SSE, and HITL integration tests for app/agent_routes.py."""
from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import agent_routes, main
from app.agent import (
    AnalyticsAgentClient,
    ChatMessage,
    LLMResponse,
    LLMStage,
    LLMUsage,
    StreamBridge,
    ToolCall,
    TraceSink,
)
from app.models import AgentApproval, AgentRun, History, Preview

ORDERS_CSV = (
    'order_id,day,region,channel,amount,status,refund,refund_day\n'
    'O-001,2026-01-10,华东,App,100.00,paid,0,\n'
    'O-002,2026-01-12,华东,网页,50.00,paid,0,\n'
    'O-003,2026-01-15,华北,App,300.00,paid,0,\n'
)


class _ScriptedLLM:
    def __init__(self, responses: list[ChatMessage]) -> None:
        self._responses = list(responses)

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
        msg = self._responses.pop(0)
        return LLMResponse(
            model='deepseek-chat',
            stage=stage,
            message=msg,
            finish_reason='tool_calls' if msg.tool_calls else 'stop',
            usage=LLMUsage(prompt_tokens=40, completion_tokens=20, total_tokens=60),
        )


def _parse_sse(raw_text: str) -> list[dict[str, Any]]:
    frames = []
    for block in raw_text.strip().split('\n\n'):
        if not block.strip():
            continue
        data_line = next((line for line in block.splitlines() if line.startswith('data:')), None)
        if data_line:
            frames.append(json.loads(data_line[5:].strip()))
    return frames


@pytest.fixture
def http_env(isolated_engine, tmp_path, monkeypatch):
    monkeypatch.setenv('SETUP_TOKEN', 'test-setup-token-123456')
    main.init_db()
    with TestClient(main.app) as client:
        r = client.post(
            '/api/setup',
            headers={'X-Setup-Token': 'test-setup-token-123456'},
            json={'username': 'admin', 'password': 'AdminPassword123'},
        )
        assert r.status_code == 201
        admin_tok = client.post('/api/login', json={'username': 'admin', 'password': 'AdminPassword123'}).json()['access_token']
        admin_hdr = {'Authorization': f'Bearer {admin_tok}'}

        src = client.post('/api/sources/import', headers=admin_hdr, json={'name': '路由测试快照', 'csv_text': ORDERS_CSV}).json()
        east_id = client.post('/api/users', headers=admin_hdr, json={
            'username': 'east_u', 'password': 'EastPassword123', 'region': '华东', 'source_ids': [src['id']], 'active': True,
        }).json()['id']
        north_id = client.post('/api/users', headers=admin_hdr, json={
            'username': 'north_u', 'password': 'NorthPassword123', 'region': '华北', 'source_ids': [src['id']], 'active': True,
        }).json()['id']

        east_tok = client.post('/api/login', json={'username': 'east_u', 'password': 'EastPassword123'}).json()['access_token']
        north_tok = client.post('/api/login', json={'username': 'north_u', 'password': 'NorthPassword123'}).json()['access_token']

        yield {
            'client': client,
            'src_id': src['id'],
            'east_id': east_id,
            'north_id': north_id,
            'admin_hdr': admin_hdr,
            'east_hdr': {'Authorization': f'Bearer {east_tok}'},
            'north_hdr': {'Authorization': f'Bearer {north_tok}'},
            'artifact_root': tmp_path / 'artifacts',
        }
    agent_routes.set_agent_client_override(None)


def test_agent_routes_run_events_sse_and_cross_user_403(http_env):
    llm = _ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='query_metric', arguments={
                'source_id': http_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
        ChatMessage(role='assistant', content='2026-01 华东区支付金额 150.00 元，共 2 单 [R1]。'),
    ])
    agent_client = AnalyticsAgentClient(
        lambda: main.SessionLocal(),
        llm,
        stream_bridge=StreamBridge(),
        artifact_root=http_env['artifact_root'],
    )
    agent_routes.set_agent_client_override(agent_client)

    http = http_env['client']
    # Unauthenticated request rejected with 401.
    assert http.post('/api/agent/runs', json={'question': '查支付金额'}).status_code == 401

    created = http.post(
        '/api/agent/runs',
        headers=http_env['east_hdr'],
        json={'question': '查 2026-01 支付金额', 'source_id': http_env['src_id']},
    )
    assert created.status_code == 201
    run_id = created.json()['id']

    # Stream from after_seq=0 to terminal event.
    stream_resp = http.get(f'/api/agent/runs/{run_id}/stream?after_seq=0', headers=http_env['east_hdr'])
    assert stream_resp.status_code == 200
    assert 'text/event-stream' in stream_resp.headers['content-type']
    frames = _parse_sse(stream_resp.text)
    assert frames[-1]['event_type'] == 'done'
    assert [f['seq'] for f in frames] == list(range(1, len(frames) + 1))

    # Replay with after_seq=2 returns only strictly newer events.
    replay_resp = http.get(f'/api/agent/runs/{run_id}/stream?after_seq=2', headers=http_env['east_hdr'])
    replay_frames = _parse_sse(replay_resp.text)
    assert replay_frames[0]['seq'] == 3 and replay_frames[-1]['event_type'] == 'done'

    # Run snapshot & events JSON endpoints succeed for owner.
    run_detail = http.get(f'/api/agent/runs/{run_id}', headers=http_env['east_hdr'])
    assert run_detail.status_code == 200
    assert run_detail.json()['status'] == 'completed'
    assert run_detail.json()['verification']['passed'] is True

    events_detail = http.get(f'/api/agent/runs/{run_id}/events?after_seq=1', headers=http_env['east_hdr'])
    assert events_detail.status_code == 200
    assert events_detail.json()['items'][0]['seq'] == 2

    # Cross-user non-admin access strictly forbidden (403).
    assert http.get(f'/api/agent/runs/{run_id}', headers=http_env['north_hdr']).status_code == 403
    assert http.get(f'/api/agent/runs/{run_id}/events', headers=http_env['north_hdr']).status_code == 403
    assert http.get(f'/api/agent/runs/{run_id}/stream', headers=http_env['north_hdr']).status_code == 403


def test_agent_routes_hitl_approve_reject_and_409_conflict(http_env):
    http = http_env['client']

    # 1. Approve flow
    llm_ok = _ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='create_query_preview', arguments={
                'source_id': http_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
        ChatMessage(role='assistant', content='已确认执行，2026-01 华东区支付金额 150.00 元，共 2 单 [R2]。'),
    ])
    agent_routes.set_agent_client_override(AnalyticsAgentClient(
        lambda: main.SessionLocal(), llm_ok, stream_bridge=StreamBridge(), artifact_root=http_env['artifact_root']
    ))
    run_id = http.post('/api/agent/runs', headers=http_env['east_hdr'], json={'question': '正式查询留档'}).json()['id']
    stream_frames = _parse_sse(http.get(f'/api/agent/runs/{run_id}/stream', headers=http_env['east_hdr']).text)
    assert stream_frames[-1]['event_type'] == 'approval_required'

    appr_resp = http.post(f'/api/agent/runs/{run_id}/approve', headers=http_env['east_hdr'], json={})
    assert appr_resp.status_code == 200
    assert appr_resp.json()['status'] == 'completed'
    assert appr_resp.json()['verification']['passed'] is True
    with main.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(History)) == 1

    # 2. Reject flow
    llm_rej = _ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='create_query_preview', arguments={
                'source_id': http_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
    ])
    agent_routes.set_agent_client_override(AnalyticsAgentClient(
        lambda: main.SessionLocal(), llm_rej, stream_bridge=StreamBridge(), artifact_root=http_env['artifact_root']
    ))
    run2 = http.post('/api/agent/runs', headers=http_env['east_hdr'], json={'question': '预览但拒绝'}).json()['id']
    _parse_sse(http.get(f'/api/agent/runs/{run2}/stream', headers=http_env['east_hdr']).text)
    rej_resp = http.post(f'/api/agent/runs/{run2}/reject', headers=http_env['east_hdr'], json={'reason': '取消'})
    assert rej_resp.status_code == 200
    assert rej_resp.json()['status'] == 'cancelled'

    # 3. Region change before approve -> 409 Conflict
    llm_conflict = _ScriptedLLM([
        ChatMessage(
            role='assistant',
            tool_calls=[ToolCall(id='c1', name='create_query_preview', arguments={
                'source_id': http_env['src_id'], 'metric': 'payment_amount',
                'start_date': '2026-01-01', 'end_date': '2026-01-31',
            })],
        ),
    ])
    agent_routes.set_agent_client_override(AnalyticsAgentClient(
        lambda: main.SessionLocal(), llm_conflict, stream_bridge=StreamBridge(), artifact_root=http_env['artifact_root']
    ))
    run3 = http.post('/api/agent/runs', headers=http_env['east_hdr'], json={'question': '撤权测试'}).json()['id']
    _parse_sse(http.get(f'/api/agent/runs/{run3}/stream', headers=http_env['east_hdr']).text)

    # Admin changes east_u's region from 华东 to 华北 before approval executes.
    upd = http.put(
        f"/api/users/{http_env['east_id']}/access",
        headers=http_env['admin_hdr'],
        json={'region': '华北', 'source_ids': [http_env['src_id']], 'active': True},
    )
    assert upd.status_code == 200

    conflict = http.post(f'/api/agent/runs/{run3}/approve', headers=http_env['east_hdr'], json={})
    assert conflict.status_code == 409
    assert conflict.json()['detail']['code'] == 'approval_permission_changed'
    with main.SessionLocal() as db:
        assert db.get(AgentRun, run3).status == 'failed'
        assert db.scalar(select(func.count()).select_from(History)) == 1


def test_agent_runs_list_returns_own_history_and_isolates_users(http_env):
    llm = _ScriptedLLM([
        ChatMessage(role='assistant', content='华东第一轮结论。'),
        ChatMessage(role='assistant', content='华东第二轮结论。'),
        ChatMessage(role='assistant', content='华北结论。'),
    ])
    agent_routes.set_agent_client_override(AnalyticsAgentClient(
        lambda: main.SessionLocal(), llm, stream_bridge=StreamBridge(), artifact_root=http_env['artifact_root']
    ))
    http = http_env['client']

    r1 = http.post('/api/agent/runs', headers=http_env['east_hdr'], json={'question': '华东问题一'}).json()
    _parse_sse(http.get(f"/api/agent/runs/{r1['id']}/stream", headers=http_env['east_hdr']).text)
    r2 = http.post('/api/agent/runs', headers=http_env['east_hdr'], json={'question': '华东问题二'}).json()
    _parse_sse(http.get(f"/api/agent/runs/{r2['id']}/stream", headers=http_env['east_hdr']).text)
    r3 = http.post('/api/agent/runs', headers=http_env['north_hdr'], json={'question': '华北问题'}).json()
    _parse_sse(http.get(f"/api/agent/runs/{r3['id']}/stream", headers=http_env['north_hdr']).text)

    east_list = http.get('/api/agent/runs?limit=10', headers=http_env['east_hdr'])
    assert east_list.status_code == 200
    east_ids = [item['id'] for item in east_list.json()['items']]
    assert east_ids == [r2['id'], r1['id']]
    assert r3['id'] not in east_ids
    assert all(item['created_at'] for item in east_list.json()['items'])

    north_list = http.get('/api/agent/runs?limit=10', headers=http_env['north_hdr'])
    assert north_list.status_code == 200
    assert [item['id'] for item in north_list.json()['items']] == [r3['id']]
