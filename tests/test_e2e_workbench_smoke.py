"""End-to-end HTTP/SSE/Static workbench smoke test covering the full user journey."""
from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from app import main
from app.agent import AnalyticsAgentClient, ChatMessage, LLMResponse, LLMUsage, ToolCall
from app.agent_routes import set_agent_client_override


def _parse_sse(raw_text: str) -> list[dict]:
    events = []
    for block in raw_text.split('\n\n'):
        for line in block.splitlines():
            if line.startswith('data:'):
                events.append(json.loads(line[5:].strip()))
    return events


def test_e2e_workbench_journey_overview_audit_multiturn_and_hitl(isolated_engine, monkeypatch):
    monkeypatch.setenv('SETUP_TOKEN', 'smoke-setup-token-123456')
    main.init_db()

    class _SmokeLLM:
        def __init__(self):
            self.step = 0

        async def complete(self, messages, *, stage, run_id, tools=None, trace_sink=None):
            self.step += 1
            if self.step == 1:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(
                        role='assistant',
                        tool_calls=[ToolCall(
                            id='tc1',
                            name='query_metric',
                            arguments={'source_id': 1, 'metric': 'payment_amount', 'start_date': '2026-12-01', 'end_date': '2026-12-31'},
                        )],
                    ),
                    usage=LLMUsage(prompt_tokens=90, completion_tokens=30, total_tokens=120),
                )
            if self.step == 2:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(role='assistant', content='2026-12 支付总额为 500.00 元 [R1]。'),
                    usage=LLMUsage(prompt_tokens=120, completion_tokens=25, total_tokens=145),
                )
            if self.step == 3:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(
                        role='assistant',
                        tool_calls=[ToolCall(
                            id='tc2',
                            name='create_query_preview',
                            arguments={'source_id': 1, 'metric': 'payment_amount', 'start_date': '2026-12-01', 'end_date': '2026-12-31'},
                        )],
                    ),
                    usage=LLMUsage(prompt_tokens=120, completion_tokens=30, total_tokens=150),
                )
            return LLMResponse(
                model='deepseek-chat',
                stage=stage,
                message=ChatMessage(role='assistant', content='已确认执行并留档，支付总额 500.00 元 [R1]。'),
                usage=LLMUsage(prompt_tokens=140, completion_tokens=30, total_tokens=170),
            )

    agent_client = AnalyticsAgentClient(lambda: main.SessionLocal(), _SmokeLLM())
    set_agent_client_override(agent_client)

    try:
        with TestClient(main.app) as http:
            # 1. Workbench HTML and static JS bundles serve 200.
            assert http.get('/').status_code == 200
            for asset in ('/static/app.js', '/static/shell.js', '/static/agent.js', '/static/copilot.js'):
                assert http.get(asset).status_code == 200

            # 2. Setup admin and login.
            r_setup = http.post(
                '/api/setup',
                headers={'X-Setup-Token': 'smoke-setup-token-123456'},
                json={'username': 'smoke_admin', 'password': 'SmokeAdminPassword123!'},
            )
            assert r_setup.status_code == 201
            r_login = http.post('/api/login', json={'username': 'smoke_admin', 'password': 'SmokeAdminPassword123!'})
            assert r_login.status_code == 200
            headers = {'Authorization': 'Bearer ' + r_login.json()['access_token']}

            # 3. Import source, check overview and audit endpoints (must return clean JSON 200).
            csv_text = (
                'order_id,day,region,channel,amount,status,refund,refund_day\n'
                'SM-1,2026-12-15,上海,App,300.00,paid,0,\n'
                'SM-2,2026-12-16,北京,Web,200.00,paid,0,\n'
            )
            r_imp = http.post('/api/sources/import', headers=headers, json={'name': '冒烟主数据', 'csv_text': csv_text})
            assert r_imp.status_code == 201
            src_id = r_imp.json()['id']

            r_ov = http.get(f'/api/sources/{src_id}/overview?months=6', headers=headers)
            assert r_ov.status_code == 200 and r_ov.json()['paid_amount'] == '500.00'

            r_audit = http.get('/api/audit', headers=headers)
            assert r_audit.status_code == 200 and len(r_audit.json()['items']) >= 1

            # 4. Turn 1 Agent run + SSE stream.
            r1 = http.post('/api/agent/runs', headers=headers, json={'question': '2026-12 支付总额是多少？', 'source_id': src_id})
            assert r1.status_code == 201
            run1 = r1.json()
            assert run1['thread_id']
            s1 = http.get(f"/api/agent/runs/{run1['id']}/stream?after_seq=0", headers=headers)
            assert s1.status_code == 200
            ev1 = _parse_sse(s1.text)
            assert any(e['event_type'] == 'done' and '500.00' in e['payload']['final_answer'] for e in ev1)

            # 5. Turn 2 follow-up in same thread triggers HITL preview -> approve -> formal history!
            r2 = http.post(
                '/api/agent/runs',
                headers=headers,
                json={'question': '把刚才的统计生成确认方案并留档', 'source_id': src_id, 'thread_id': run1['thread_id']},
            )
            assert r2.status_code == 201
            run2_id = r2.json()['id']
            s2 = http.get(f'/api/agent/runs/{run2_id}/stream?after_seq=0', headers=headers)
            ev2 = _parse_sse(s2.text)
            assert any(e['event_type'] == 'thread_context_loaded' for e in ev2)
            assert any(e['event_type'] == 'approval_required' for e in ev2)

            r_appr = http.post(f'/api/agent/runs/{run2_id}/approve', headers=headers, json={})
            assert r_appr.status_code == 200
            assert r_appr.json()['status'] == 'completed'

            r_hist = http.get('/api/history?limit=20', headers=headers)
            assert r_hist.status_code == 200 and len(r_hist.json()['items']) == 1
    finally:
        set_agent_client_override(None)


def test_seed_demo_script_is_idempotent_and_audit_json_valid(isolated_engine):
    from scripts.seed_demo import seed_demo
    from app.models import AuditEvent

    first = seed_demo(reset=False)
    assert first['skipped'] is False
    assert first['orders'] >= 800
    assert first['refunds'] >= 70

    second = seed_demo(reset=False)
    assert second['skipped'] is True

    with main.SessionLocal() as db:
        rows = db.query(AuditEvent).all()
        assert len(rows) >= 4
        for row in rows:
            assert isinstance(json.loads(row.details), dict)
