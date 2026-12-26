"""Unit tests for metrics.breakdown(), ActorScope, and controlled agent tools."""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app import main, metrics
from app.agent import (
    ActorScope,
    InMemoryTraceSink,
    ToolContext,
    build_default_tool_registry,
)
from app.models import Preview

ORDERS_CSV = (
    'order_id,day,region,channel,amount,status,refund,refund_day\n'
    'O-001,2026-01-10,华东,App,100.00,paid,0,\n'
    'O-002,2026-01-12,华东,网页,50.00,paid,0,\n'
    'O-003,2026-01-15,华北,App,300.00,paid,0,\n'
    'O-004,2026-01-16,华北,网页,200.00,cancelled,0,\n'
)
REFUNDS_CSV = (
    'order_id,refund_id,refund_day,refund\n'
    'O-001,R-01,2026-01-31,10.01\n'
    'O-001,R-02,2026-02-01,19.99\n'
    'O-003,R-03,2026-02-01,40.00\n'
)
BILL_CSV = (
    'order_id,refund_id,refund\n'
    'O-001,R-01,10.01\n'
    'O-001,R-02,17.99\n'
    'O-003,R-03,40.00\n'
)


@pytest.fixture
def seeded_env(isolated_engine):
    main.init_db()
    with main.SessionLocal.begin() as db:
        admin_row = main.User(username='admin', password_hash='unused', admin=True)
        east_row = main.User(username='east_analyst', password_hash='unused', region='华东', admin=False)
        inactive_row = main.User(username='disabled', password_hash='unused', region='华东', admin=False, active=False)
        db.add_all([admin_row, east_row, inactive_row])
        db.flush()
        admin_id, east_id, inactive_id = admin_row.id, east_row.id, inactive_row.id

    admin_caller = {'id': admin_id, 'region': None, 'admin': True}
    src1 = main.import_csv(
        main.ImportCSV(name='主快照', csv_text=ORDERS_CSV, refunds_csv_text=REFUNDS_CSV),
        admin_caller,
    )['id']
    src2 = main.import_csv(
        main.ImportCSV(name='未授权快照', csv_text=ORDERS_CSV),
        admin_caller,
    )['id']
    with main.SessionLocal.begin() as db:
        db.add(main.Grant(user_id=east_id, source_id=src1))
    report = main.reconcile_refunds(src1, main.ChannelBill(csv_text=BILL_CSV), admin_caller)
    return {
        'admin_id': admin_id,
        'east_id': east_id,
        'inactive_id': inactive_id,
        'src1': src1,
        'src2': src2,
        'report_id': report['id'],
    }


def test_metrics_breakdown_channel_region_and_scope(seeded_env):
    with main.SessionLocal() as db:
        admin_user = {'id': seeded_env['admin_id'], 'region': None, 'admin': True}
        east_user = {'id': seeded_env['east_id'], 'region': '华东', 'admin': False}

        by_channel = metrics.breakdown(
            db,
            source_id=seeded_env['src1'],
            metric='payment_amount',
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 31),
            dimension='channel',
            user=admin_user,
        )
        assert by_channel['total_value'] == '450.00'
        assert by_channel['total_value_cents'] == 45000
        assert by_channel['total_count'] == 3
        assert [(g['key'], g['value'], g['count']) for g in by_channel['groups']] == [
            ('App', '400.00', 2),
            ('网页', '50.00', 1),
        ]

        # Regional analyst asking for region breakdown still sees only their own region.
        east_regions = metrics.breakdown(
            db,
            source_id=seeded_env['src1'],
            metric='refund_amount',
            start_date=date(2026, 2, 1),
            end_date=date(2026, 2, 28),
            dimension='region',
            user=east_user,
        )
        assert east_regions['total_value'] == '19.99'
        assert east_regions['total_count'] == 1
        assert [(g['key'], g['value'], g['share_pct']) for g in east_regions['groups']] == [
            ('华东', '19.99', '100.00'),
        ]


def test_actor_scope_and_tool_privilege_isolation(seeded_env):
    registry = build_default_tool_registry()
    sink = InMemoryTraceSink()

    with main.SessionLocal() as db:
        assert ActorScope.from_db(db, seeded_env['inactive_id']) is None
        east_actor = ActorScope.from_db(db, seeded_env['east_id'])
        admin_actor = ActorScope.from_db(db, seeded_env['admin_id'])
        assert east_actor is not None and admin_actor is not None

        # Non-admin tool catalog hides admin-only reconciliation tools.
        east_tool_names = {s['function']['name'] for s in registry.openai_tool_schemas(east_actor)}
        assert 'list_reconciliations' not in east_tool_names
        assert 'get_reconciliation_detail' not in east_tool_names

        east_ctx = ToolContext(db=db, actor=east_actor, run_id='run_east', trace_sink=sink)

        # 1. list_sources only returns granted source.
        r_sources = registry.execute(east_ctx, 'c1', 'list_sources', {})
        assert r_sources.ok is True
        assert [s['id'] for s in r_sources.raw_data['sources']] == [seeded_env['src1']]

        # 2. Ungranted source is denied.
        r_denied = registry.execute(east_ctx, 'c2', 'query_metric', {
            'source_id': seeded_env['src2'],
            'metric': 'payment_amount',
            'start_date': '2026-01-01',
            'end_date': '2026-01-31',
        })
        assert r_denied.ok is False and r_denied.error_code == 'permission_denied'

        # 3. Attempt to smuggle region / user_id / raw SQL is rejected by strict schema.
        for bad_args in (
            {'source_id': seeded_env['src1'], 'metric': 'payment_amount', 'start_date': '2026-01-01', 'end_date': '2026-01-31', 'region': '华北'},
            {'source_id': seeded_env['src1'], 'metric': 'payment_amount', 'start_date': '2026-01-01', 'end_date': '2026-01-31', 'user_id': 1},
            {'source_id': seeded_env['src1'], 'metric': 'payment_amount', 'start_date': '2026-01-01', 'end_date': '2026-01-31', 'sql': 'SELECT 1'},
        ):
            r_smuggle = registry.execute(east_ctx, 'c3', 'query_metric', bad_args)
            assert r_smuggle.ok is False and r_smuggle.error_code == 'invalid_arguments'

        # 4. Valid query is strictly scoped to 华东 (150.00, not global 450.00).
        r_metric = registry.execute(east_ctx, 'c4', 'query_metric', {
            'source_id': seeded_env['src1'],
            'metric': 'payment_amount',
            'start_date': '2026-01-01',
            'end_date': '2026-01-31',
        })
        assert r_metric.ok is True
        assert r_metric.raw_data['value'] == '150.00'
        assert r_metric.raw_data['region_scope'] == '华东'
        assert any(f.value_cents == 15000 and f.unit == 'CNY' for f in r_metric.facts)

        # 5. Non-admin direct invocation of admin tool is blocked even if bypassed schema list.
        r_admin_block = registry.execute(east_ctx, 'c5', 'get_reconciliation_detail', {
            'report_id': seeded_env['report_id'],
        })
        assert r_admin_block.ok is False and r_admin_block.error_code == 'admin_required'

        # 6. Preview creation marks requires_approval=True and binds to actor region.
        r_preview = registry.execute(east_ctx, 'c6', 'create_query_preview', {
            'source_id': seeded_env['src1'],
            'metric': 'refund_amount',
            'start_date': '2026-02-01',
            'end_date': '2026-02-28',
        })
        assert r_preview.ok is True and r_preview.requires_approval is True
        preview_row = db.scalar(select(Preview).where(Preview.id == r_preview.raw_data['preview_id']))
        assert preview_row is not None and preview_row.region == '华东' and preview_row.user_id == east_actor.user_id

        # 7. Admin can inspect reconciliation detail with exact integer-cents facts.
        admin_ctx = ToolContext(db=db, actor=admin_actor, run_id='run_admin', trace_sink=sink)
        r_rec = registry.execute(admin_ctx, 'c7', 'get_reconciliation_detail', {
            'report_id': seeded_env['report_id'],
        })
        assert r_rec.ok is True
        assert r_rec.raw_data['difference'] == '2.00'
        assert any(f.value_cents == 200 and f.label.endswith('.difference') for f in r_rec.facts)

    assert any(rec['kind'] == 'tool_start' for rec in sink.records)
    assert any(rec['kind'] == 'tool_end' and rec['ok'] is True for rec in sink.records)
