"""Tests for SkillRegistry, restricted Python sandbox tool, and Copilot frontend safety."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app import main
from app.agent import (
    ActorScope,
    AnalyticsAgentClient,
    ChatMessage,
    DeterministicVerifier,
    InMemoryTraceSink,
    LLMResponse,
    LLMUsage,
    SandboxSecurityError,
    ToolCall,
    ToolContext,
    build_default_skill_registry,
    build_default_tool_registry,
    validate_sandbox_code,
)

ORDERS_CSV = (
    'order_id,day,region,channel,amount,status,refund,refund_day\n'
    'SB-001,2026-12-10,北京,App,300.00,paid,0,\n'
    'SB-002,2026-12-11,北京,App,150.00,paid,0,\n'
    'SB-003,2026-12-12,上海,Web,90.00,paid,0,\n'
    'SB-004,2026-12-12,上海,Web,50.00,cancelled,0,\n'
)
REFUNDS_CSV = (
    'order_id,refund_id,refund_day,refund\n'
    'SB-003,RF-SB-1,2026-12-13,30.00\n'
)


@pytest.fixture
def sandbox_env(isolated_engine):
    main.init_db()
    with main.SessionLocal.begin() as db:
        admin = main.User(username='sb_admin', password_hash='unused', admin=True)
        sh = main.User(username='sb_shanghai', password_hash='unused', region='上海', admin=False)
        db.add_all([admin, sh])
        db.flush()
        admin_id, sh_id = admin.id, sh.id

    admin_caller = {'id': admin_id, 'region': None, 'admin': True}
    src_id = main.import_csv(
        main.ImportCSV(name='沙箱测试数据源', csv_text=ORDERS_CSV, refunds_csv_text=REFUNDS_CSV),
        admin_caller,
    )['id']
    with main.SessionLocal.begin() as db:
        db.add(main.Grant(user_id=sh_id, source_id=src_id))
    return {'admin_id': admin_id, 'sh_id': sh_id, 'src_id': src_id}


def test_skill_registry_keyword_matching_and_admin_isolation():
    registry = build_default_skill_registry()
    admin = ActorScope(user_id=1, region=None, admin=True, allowed_source_ids=frozenset({1}))
    analyst = ActorScope(user_id=2, region='上海', admin=False, allowed_source_ids=frozenset({1}))

    assert set(registry.skill_names) == {
        'channel_attribution',
        'refund_spike_diagnosis',
        'reconciliation_audit',
    }

    attr_skills = registry.match('对比 12 月各渠道支付贡献和环比下降归因', analyst)
    assert [s.name for s in attr_skills] == ['channel_attribution']
    assert 'breakdown_metric' in attr_skills[0].load_content()

    refund_skills = registry.match('定位 12 月上海区退款激增和跨月退款原因', analyst)
    assert any(s.name == 'refund_spike_diagnosis' for s in refund_skills)

    # Admin matches reconciliation_audit; non-admin must NOT receive admin-only skill.
    rec_admin = registry.match('核查最近一次退款对账报告的差额明细', admin)
    rec_analyst = registry.match('核查最近一次退款对账报告的差额明细', analyst)
    assert any(s.name == 'reconciliation_audit' for s in rec_admin)
    assert all(s.name != 'reconciliation_audit' for s in rec_analyst)

    rendered = registry.render_prompt_block(attr_skills)
    assert '严禁覆盖服务端 ActorScope' in rendered


@pytest.mark.parametrize(
    'bad_code,expected_code',
    [
        ('import os\nos.system("id")', 'sandbox_forbidden_import'),
        ('import subprocess\nsubprocess.run(["ls"])', 'sandbox_forbidden_import'),
        ('import socket\nsocket.socket()', 'sandbox_forbidden_import'),
        ('from urllib.request import urlopen\nurlopen("http://127.0.0.1")', 'sandbox_forbidden_import'),
        ('import requests', 'sandbox_forbidden_import'),
        ('import sqlite3', 'sandbox_forbidden_import'),
        ('eval("1+1")', 'sandbox_forbidden_builtin'),
        ('__import__("os")', 'sandbox_forbidden_builtin'),
        ('x = ().__class__.__bases__', 'sandbox_forbidden_attribute'),
    ],
)
def test_sandbox_ast_blocks_dangerous_imports_and_escapes(bad_code, expected_code):
    with pytest.raises(SandboxSecurityError) as exc_info:
        validate_sandbox_code(bad_code)
    assert exc_info.value.code == expected_code


def test_sandbox_tool_stats_isolation_timeout_and_verifier(sandbox_env, tmp_path):
    registry = build_default_tool_registry()
    sink = InMemoryTraceSink()

    with main.SessionLocal() as db:
        admin_actor = ActorScope.from_db(db, sandbox_env['admin_id'])
        sh_actor = ActorScope.from_db(db, sandbox_env['sh_id'])
        assert admin_actor is not None and sh_actor is not None

        # Non-admin direct invocation is blocked.
        sh_ctx = ToolContext(db=db, actor=sh_actor, run_id='run_sb_sh', trace_sink=sink, artifact_root=tmp_path)
        denied = registry.execute(sh_ctx, 'c_deny', 'run_sandbox_python', {
            'source_id': sandbox_env['src_id'],
            'start_date': '2026-12-01',
            'end_date': '2026-12-31',
            'code': 'RESULT = {"n": len(ORDERS)}',
        })
        assert denied.ok is False and denied.error_code == 'admin_required'

        admin_ctx = ToolContext(db=db, actor=admin_actor, run_id='run_sb_ok', trace_sink=sink, artifact_root=tmp_path)

        # 1. Valid statistical calculation inside isolated sandbox dir.
        calc_code = (
            'import statistics\n'
            'paid = [o["amount_cents"] / 100.0 for o in ORDERS if o["status"] == "paid"]\n'
            'median_val = statistics.median(paid)\n'
            'total_val = sum(paid)\n'
            'print(f"paid_count={len(paid)} median={median_val:.2f}")\n'
            'RESULT = {"paid_orders": len(paid), "paid_total": round(total_val, 2), "median_amount": round(median_val, 2)}\n'
        )
        ok_rec = registry.execute(admin_ctx, 'c_calc', 'run_sandbox_python', {
            'source_id': sandbox_env['src_id'],
            'start_date': '2026-12-01',
            'end_date': '2026-12-31',
            'code': calc_code,
        })
        assert ok_rec.ok is True
        assert ok_rec.raw_data['result'] == {'paid_orders': 3, 'paid_total': 540.0, 'median_amount': 150.0}
        assert 'median=150.00' in ok_rec.raw_data['stdout']
        # Isolated per-run sandbox directory contains only exported snapshot files.
        sb_dir = tmp_path / 'run_sb_ok' / 'sandbox' / ok_rec.execution_id
        assert (sb_dir / 'snapshot.json').is_file()
        assert (sb_dir / 'orders.csv').is_file()

        # DeterministicVerifier accepts exact figures produced by sandbox facts!
        v_res = DeterministicVerifier().verify(
            '沙箱统计显示支付订单共 3 笔，支付总额 540.00 元，订单中位数金额为 150.00 元 [R1]。',
            [ok_rec],
        )
        assert v_res.passed is True

        # 2. Dangerous import rejected at tool execution boundary.
        imp_rec = registry.execute(admin_ctx, 'c_imp', 'run_sandbox_python', {
            'source_id': sandbox_env['src_id'],
            'start_date': '2026-12-01',
            'end_date': '2026-12-31',
            'code': 'import subprocess\nRESULT = {}',
        })
        assert imp_rec.ok is False and imp_rec.error_code == 'sandbox_forbidden_import'

        # 3. Path escape & write attempts blocked inside child process.
        for escape_code in (
            'open("/etc/passwd", "r").read()',
            'open("../escape.txt", "r").read()',
            'open("hack.txt", "w").write("x")',
        ):
            esc_rec = registry.execute(admin_ctx, 'c_esc', 'run_sandbox_python', {
                'source_id': sandbox_env['src_id'],
                'start_date': '2026-12-01',
                'end_date': '2026-12-31',
                'code': escape_code,
            })
            assert esc_rec.ok is False and esc_rec.error_code == 'sandbox_permission_denied'

        # 4. Timeout circuit-breaker kills runaway loops promptly.
        timeout_rec = registry.execute(admin_ctx, 'c_to', 'run_sandbox_python', {
            'source_id': sandbox_env['src_id'],
            'start_date': '2026-12-01',
            'end_date': '2026-12-31',
            'code': 'while True:\n    pass',
            'timeout_seconds': 0.5,
        })
        assert timeout_rec.ok is False and timeout_rec.error_code == 'sandbox_timeout'


@pytest.mark.anyio
async def test_orchestrator_emits_skill_loaded_and_preserves_actor_scope(sandbox_env, tmp_path):
    captured_messages: list[list[ChatMessage]] = []

    class _SkillCheckLLM:
        def __init__(self):
            self.calls = 0

        async def complete(self, messages, *, stage, run_id, tools=None, trace_sink=None):
            captured_messages.append(list(messages))
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(
                    model='deepseek-chat',
                    stage=stage,
                    message=ChatMessage(
                        role='assistant',
                        tool_calls=[ToolCall(
                            id='tc1',
                            name='run_sandbox_python',
                            arguments={
                                'source_id': sandbox_env['src_id'],
                                'start_date': '2026-12-01',
                                'end_date': '2026-12-31',
                                'code': 'paid=[o["amount_cents"]/100 for o in ORDERS if o["status"]=="paid"]; RESULT={"paid_total": round(sum(paid), 2)}',
                            },
                        )],
                    ),
                    usage=LLMUsage(prompt_tokens=100, completion_tokens=40, total_tokens=140),
                )
            return LLMResponse(
                model='deepseek-chat',
                stage=stage,
                message=ChatMessage(role='assistant', content='2026-12 渠道归因验算显示支付总额为 540.00 元 [R1]。'),
                usage=LLMUsage(prompt_tokens=150, completion_tokens=40, total_tokens=190),
            )

    client = AnalyticsAgentClient(lambda: main.SessionLocal(), _SkillCheckLLM(), artifact_root=tmp_path)
    snap = await client.run(sandbox_env['admin_id'], '请做 12 月渠道贡献归因并验算支付总额', source_id=sandbox_env['src_id'])

    assert snap.status == 'completed'
    assert snap.verification and snap.verification['passed'] is True
    events = client.get_events(snap.id, sandbox_env['admin_id'])
    skill_events = [e for e in events if e.event_type == 'skill_loaded']
    assert len(skill_events) == 1
    assert skill_events[0].payload['skills'][0]['name'] == 'channel_attribution'
    tool_events = [e for e in events if e.event_type == 'tool_result']
    assert tool_events[0].payload['sandbox_summary']['result'] == {'paid_total': 540.0}

    # Verify both Skill playbook and durable ActorScope slot are present in system context.
    first_turn_sys = '\n'.join(m.content or '' for m in captured_messages[0] if m.role == 'system')
    assert 'channel_attribution' in first_turn_sys
    assert 'ActorScope' in first_turn_sys


def test_copilot_js_security_and_context_features():
    js_path = Path(__file__).resolve().parent.parent / 'app' / 'static' / 'copilot.js'
    src = js_path.read_text(encoding='utf-8')
    for forbidden in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval('):
        assert forbidden not in src, f'Forbidden DOM sink found in copilot.js: {forbidden}'
    for expected in ('skill_loaded', 'sandbox_summary', 'approval_required', '[UNVERIFIED_WARNING]', 'loadAgentRunInFullView', '403', '409'):
        assert expected in src
