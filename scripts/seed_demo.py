"""Idempotent 6-month e-commerce demo data seeder for local exploration & presentation.

Usage:
    python scripts/seed_demo.py              # Seed once (skips cleanly if already seeded)
    python scripts/seed_demo.py --reset      # Clear existing database tables and re-seed

Seeded demo accounts (local development only):
    - admin    / AdminPass123!     (admin, all regions & all sources)
    - shanghai / ShanghaiPass123!  (analyst, region='上海', source #1 only)
    - beijing  / BeijingPass123!   (analyst, region='北京', source #1 only)
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PRIMARY_SOURCE_NAME = '2026下半年全渠道电商主数据'
EXEC_SOURCE_NAME = '大促高管专项快照（未授权普通账号）'


def seed_demo(*, reset: bool = False, database_url: str | None = None) -> dict[str, int | bool]:
    """Populate the target database with a reproducible 6-month e-commerce dataset."""
    from app import main, metrics
    from app.models import AuditEvent, Base, Bootstrap, Grant, History, Source, User
    from app.schemas import ChannelBill, ImportCSV, Query

    if database_url:
        eng = create_engine(
            database_url,
            connect_args={'check_same_thread': False} if database_url.startswith('sqlite') else {},
        )
        main.engine = eng
        main.SessionLocal = sessionmaker(bind=eng)

    if reset:
        Base.metadata.drop_all(main.engine)
    main.init_db()

    with main.SessionLocal() as db:
        existing = db.scalar(select(Source).where(Source.name == PRIMARY_SOURCE_NAME))
        if existing is not None:
            return {'skipped': True, 'source_id': existing.id, 'orders': 0, 'refunds': 0}

    rng = random.Random(20261226)
    with main.SessionLocal.begin() as db:
        if db.get(Bootstrap, 1) is None:
            db.add(Bootstrap(id=1))
        admin = db.scalar(select(User).where(User.username == 'admin'))
        if admin is None:
            admin = User(username='admin', password_hash=main.hash_password('AdminPass123!'), admin=True, active=True)
            db.add(admin)
        shanghai = db.scalar(select(User).where(User.username == 'shanghai'))
        if shanghai is None:
            shanghai = User(username='shanghai', password_hash=main.hash_password('ShanghaiPass123!'), region='上海', admin=False, active=True)
            db.add(shanghai)
        beijing = db.scalar(select(User).where(User.username == 'beijing'))
        if beijing is None:
            beijing = User(username='beijing', password_hash=main.hash_password('BeijingPass123!'), region='北京', admin=False, active=True)
            db.add(beijing)
        db.flush()
        admin_id, shanghai_id, beijing_id = admin.id, shanghai.id, beijing.id

    admin_caller = {'id': admin_id, 'region': None, 'admin': True}

    regions = ['上海', '北京', '广州', '深圳', '杭州']
    channels = ['App', '小程序', 'Web', '直播带货']
    region_weights = [0.28, 0.26, 0.16, 0.16, 0.14]
    channel_weights = [0.38, 0.27, 0.17, 0.18]
    channel_base_price = {'App': 320, '小程序': 210, 'Web': 260, '直播带货': 180}

    order_lines = ['order_id,day,region,channel,amount,status,refund,refund_day']
    refund_lines = ['order_id,refund_id,refund_day,refund']
    bill_nov_lines = ['order_id,refund_id,refund_day,refund']
    bill_dec_lines = ['order_id,refund_id,refund_day,refund']

    cur = date(2026, 7, 1)
    end_day = date(2026, 12, 26)
    order_seq = 1000
    refund_seq = 5000
    nov_refunds: list[tuple[str, str, str, int]] = []
    dec_refunds: list[tuple[str, str, str, int]] = []

    while cur <= end_day:
        month = cur.month
        if month in (7, 8):
            daily_n = rng.randint(3, 4)
        elif month == 9:
            daily_n = rng.randint(3, 5)
        elif month == 10:
            daily_n = rng.randint(4, 6)
        elif month == 11:
            daily_n = rng.randint(7, 10) if cur.day <= 15 else rng.randint(4, 6)
        else:
            if date(2026, 12, 7) <= cur <= date(2026, 12, 13):
                daily_n = 7
            elif date(2026, 12, 14) <= cur <= date(2026, 12, 20):
                daily_n = 4
            else:
                daily_n = rng.randint(4, 5)

        for _ in range(daily_n):
            order_seq += 1
            oid = f'ORD-{cur.strftime("%Y%m")}-{order_seq:04d}'

            if date(2026, 12, 7) <= cur <= date(2026, 12, 13):
                region = rng.choices(regions, weights=[0.24, 0.36, 0.14, 0.14, 0.12], k=1)[0]
                channel = rng.choices(channels, weights=[0.44, 0.22, 0.12, 0.22], k=1)[0]
                price_mult = 1.18 if (region == '北京' or channel == 'App') else 1.0
            elif date(2026, 12, 14) <= cur <= date(2026, 12, 20):
                region = rng.choices(regions, weights=[0.42, 0.10, 0.16, 0.16, 0.16], k=1)[0]
                channel = rng.choices(channels, weights=[0.18, 0.44, 0.24, 0.14], k=1)[0]
                price_mult = 0.72 if (region == '北京' or channel in ('App', '直播带货')) else 1.02
            else:
                region = rng.choices(regions, weights=region_weights, k=1)[0]
                channel = rng.choices(channels, weights=channel_weights, k=1)[0]
                price_mult = 1.25 if (month == 11 and cur.day <= 15) else 1.0

            status = 'cancelled' if rng.random() < 0.06 else 'paid'
            base = channel_base_price[channel] * price_mult
            amount_cents = int(round(rng.uniform(base * 0.65, base * 1.45) * 100))
            order_lines.append(f'{oid},{cur.isoformat()},{region},{channel},{amount_cents / 100:.2f},{status},0,')

            if status != 'paid':
                continue

            r_prob = 0.10
            if month == 11 and cur.day >= 22:
                r_prob = 0.22
            elif date(2026, 12, 14) <= cur <= date(2026, 12, 20) and region == '上海':
                r_prob = 0.45

            if rng.random() < r_prob:
                refund_seq += 1
                rid = f'RF-{refund_seq:05d}'
                if month == 11 and cur.day >= 22:
                    rday = min(end_day, date(2026, 12, rng.randint(14, 19)))
                elif date(2026, 12, 14) <= cur <= date(2026, 12, 20):
                    rday = min(date(2026, 12, 20), cur + timedelta(days=rng.randint(0, 2)))
                else:
                    rday = min(end_day, cur + timedelta(days=rng.randint(1, 5)))
                ratio = rng.choice([0.35, 0.50, 0.80, 1.00])
                ref_cents = max(100, min(amount_cents, int(round(amount_cents * ratio))))
                refund_lines.append(f'{oid},{rid},{rday.isoformat()},{ref_cents / 100:.2f}')
                if date(2026, 11, 1) <= rday <= date(2026, 11, 30):
                    nov_refunds.append((oid, rid, rday.isoformat(), ref_cents))
                elif date(2026, 12, 1) <= rday <= date(2026, 12, 26):
                    dec_refunds.append((oid, rid, rday.isoformat(), ref_cents))

        cur += timedelta(days=1)

    for idx, (oid, rid, rday, cents) in enumerate(nov_refunds):
        bill_cents = cents - 500 if idx == 0 and cents > 500 else cents
        bill_nov_lines.append(f'{oid},{rid},{rday},{bill_cents / 100:.2f}')

    for idx, (oid, rid, rday, cents) in enumerate(dec_refunds):
        if idx in (1, 4, 7):
            continue
        if idx in (0, 2, 5, 8, 10):
            delta = 1500 if idx % 2 == 0 else -800
            bill_cents = max(100, cents - delta)
        else:
            bill_cents = cents
        bill_dec_lines.append(f'{oid},{rid},{rday},{bill_cents / 100:.2f}')

    bill_dec_lines.append('ORD-PHANTOM-901,RF-EXT-901,2026-12-18,128.00')
    bill_dec_lines.append('ORD-PHANTOM-902,RF-EXT-902,2026-12-19,64.50')

    src1 = main.import_csv(
        ImportCSV(
            name=PRIMARY_SOURCE_NAME,
            csv_text='\n'.join(order_lines) + '\n',
            refunds_csv_text='\n'.join(refund_lines) + '\n',
        ),
        admin_caller,
    )['id']

    exec_orders = [
        'order_id,day,region,channel,amount,status,refund,refund_day',
        'VIP-001,2026-12-12,北京,App,12800.00,paid,0,',
        'VIP-002,2026-12-15,上海,Web,9600.00,paid,0,',
        'VIP-003,2026-12-18,深圳,App,15400.00,paid,0,',
    ]
    main.import_csv(ImportCSV(name=EXEC_SOURCE_NAME, csv_text='\n'.join(exec_orders) + '\n'), admin_caller)

    with main.SessionLocal.begin() as db:
        db.add(Grant(user_id=shanghai_id, source_id=src1))
        db.add(Grant(user_id=beijing_id, source_id=src1))

    main.reconcile_refunds(
        src1,
        ChannelBill(start_date=date(2026, 11, 1), end_date=date(2026, 11, 30), csv_text='\n'.join(bill_nov_lines) + '\n'),
        admin_caller,
    )
    main.reconcile_refunds(
        src1,
        ChannelBill(start_date=date(2026, 12, 1), end_date=date(2026, 12, 26), csv_text='\n'.join(bill_dec_lines) + '\n'),
        admin_caller,
    )

    sample_queries = [
        (admin_id, None, True, 'payment_amount', date(2026, 12, 7), date(2026, 12, 13), None),
        (admin_id, None, True, 'payment_amount', date(2026, 12, 14), date(2026, 12, 20), None),
        (admin_id, None, True, 'refund_amount', date(2026, 12, 14), date(2026, 12, 20), None),
        (admin_id, None, True, 'average_order_value', date(2026, 11, 1), date(2026, 11, 30), 'App'),
        (shanghai_id, '上海', False, 'payment_amount', date(2026, 12, 14), date(2026, 12, 20), None),
    ]
    with main.SessionLocal.begin() as db:
        src_obj = db.get(Source, src1)
        assert src_obj is not None
        for uid, reg, is_adm, mname, s_d, e_d, ch in sample_queries:
            q = Query(source_id=src1, metric=mname, start_date=s_d, end_date=e_d, channel=ch)
            val, cnt = metrics.aggregate(db, q, {'id': uid, 'region': reg, 'admin': is_adm})
            db.add(History(
                user_id=uid, source_id=src1, source_name=src_obj.name, source_version=src_obj.version,
                definition_version=1, channel=ch, region=reg, metric=mname,
                start_date=s_d, end_date=e_d, value=val, matched_count=cnt, duration_ms=rng.randint(8, 24),
            ))
        db.add_all([
            AuditEvent(actor_id=admin_id, action='source.import', outcome='ok', status_code=201,
                       details=json.dumps({'source_id': src1, 'rows': len(order_lines) - 1}, ensure_ascii=False), duration_ms=145),
            AuditEvent(actor_id=admin_id, action='refund.reconcile', outcome='ok', status_code=201,
                       details=json.dumps({'source_id': src1, 'matched_count': 11}, ensure_ascii=False), duration_ms=68),
            AuditEvent(actor_id=shanghai_id, action='query.execute', outcome='denied', status_code=403,
                       details=json.dumps({'source_id': 2, 'reason': '未授权访问高管账套'}, ensure_ascii=False), duration_ms=9),
            AuditEvent(actor_id=shanghai_id, action='query.execute', outcome='conflict', status_code=409,
                       details=json.dumps({'source_id': src1, 'reason': '确认期间账号地区权限发生变更'}, ensure_ascii=False), duration_ms=14),
        ])

    return {
        'skipped': False,
        'source_id': src1,
        'orders': len(order_lines) - 1,
        'refunds': len(refund_lines) - 1,
    }


def main_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Seed 6-month e-commerce demo data idempotently.')
    parser.add_argument('--reset', action='store_true', help='Drop existing tables before re-seeding.')
    parser.add_argument('--database-url', default=None, help='Override DATABASE_URL.')
    args = parser.parse_args(argv)
    db_url = args.database_url or os.environ.get('DATABASE_URL')
    res = seed_demo(reset=args.reset, database_url=db_url)
    if res['skipped']:
        print(f"Demo data already present (source_id={res['source_id']}); pass --reset to rebuild.")
    else:
        print(f"Seeded demo data: source_id={res['source_id']}, orders={res['orders']}, refunds={res['refunds']}.")
    return 0


if __name__ == '__main__':
    raise SystemExit(main_cli())
