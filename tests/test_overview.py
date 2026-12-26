import hashlib
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import main
from app.models import AuditEvent, Grant, History, Preview, Source, Token, User
from app.orders import parse_orders


@pytest.fixture
def overview_client(isolated_engine):
    with TestClient(main.app) as client:
        with main.SessionLocal.begin() as db:
            db.add(User(id=1, username='viewer', password_hash='unused', region='east'))
            db.add_all([Source(id=1, name='orders'), Source(id=2, name='private')])
            db.flush()
            db.add(Grant(user_id=1, source_id=1))
            db.add(Token(user_id=1, digest=hashlib.sha256(b'viewer-token').hexdigest(),
                         expires=datetime.utcnow() + timedelta(hours=1)))
        client.headers['Authorization'] = 'Bearer viewer-token'
        yield client


def add_orders(source_id, lines, refunds=None):
    orders = parse_orders('order_id,day,region,channel,amount,status,refund,refund_day\n' + lines, refunds)
    for order in orders:
        order.source_id = source_id
    with main.SessionLocal.begin() as db:
        db.add_all(orders)


def test_overview_groups_scoped_payments_and_refund_events(overview_client):
    add_orders(1, 'a,2024-01-01,east,web,20.00,paid,0,\n'
                  'b,2026-01-10,east,web,10.01,paid,0,\n'
                  'c,2026-01-20,east,shop,20.00,paid,0,\n'
                  'd,2029-01-10,west,private,50.00,paid,7.00,2030-02-01\n'
                  'e,2029-12-31,east,shop,11.00,cancelled,0,\n',
               'order_id,refund_id,refund_day,refund\n'
               'a,r1,2026-03-30,0.15\nb,r2,2026-03-31,0.02\nb,r3,2026-03-31,0.05\n')
    add_orders(2, 'private,2033-01-02,east,private,100.00,paid,10.00,2034-02-01\n')

    url = '/api/sources/1/overview'
    response = overview_client.get(url, params={'months': 3})
    assert response.status_code == 200
    assert response.json() == {
        'start_date': '2026-01-01', 'end_date': '2026-03-31', 'paid_amount': '30.01',
        'refund_amount': '0.22', 'paid_orders': 2, 'average_order_value': '15.00',
        'months': [
            {'month': '2026-01', 'paid_amount': '30.01', 'refund_amount': '0.00'},
            {'month': '2026-02', 'paid_amount': '0.00', 'refund_amount': '0.00'},
            {'month': '2026-03', 'paid_amount': '0.00', 'refund_amount': '0.22'},
        ],
        'channels': [{'channel': 'shop', 'paid_amount': '20.00'}, {'channel': 'web', 'paid_amount': '10.01'}],
    }
    assert overview_client.get(url).json()['start_date'] == '2025-10-01'
    assert overview_client.get(url, params={'months': 12}).json()['start_date'] == '2025-04-01'
    assert overview_client.get(url, params={'months': 4}).status_code == 422
    assert overview_client.get('/api/sources/2/overview').status_code == 403
    del overview_client.headers['Authorization']
    assert overview_client.get(url).status_code == 401
    with main.SessionLocal() as db:
        for model in (Preview, History, AuditEvent):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_overview_empty_scope(overview_client):
    add_orders(1, 'w,2026-02-28,west,web,5,paid,2,2026-03-10\n')
    response = overview_client.get('/api/sources/1/overview')
    assert response.status_code == 200
    assert response.json() == {
        'start_date': None, 'end_date': None, 'paid_amount': '0.00', 'refund_amount': '0.00',
        'paid_orders': 0, 'average_order_value': '0.00', 'months': [], 'channels': [],
    }


def test_overview_supported_date_boundaries(overview_client):
    add_orders(1, 'early,0001-02-01,east,web,1,paid,0,\n')
    url = '/api/sources/1/overview'
    response = overview_client.get(url)
    assert response.status_code == 200
    early = response.json()
    assert (early['start_date'], early['end_date']) == ('0001-01-01', '0001-02-28')
    assert early['months'][-1] == {'month': '0001-02', 'paid_amount': '1.00', 'refund_amount': '0.00'}

    add_orders(1, 'late,9998-01-01,east,web,10,paid,0.01,9999-12-31\n')
    late = overview_client.get(url).json()
    assert late['end_date'] == '9999-12-31'
    assert late['months'][-1] == {'month': '9999-12', 'paid_amount': '0.00', 'refund_amount': '0.01'}
    assert (late['paid_orders'], late['average_order_value'], late['channels']) == (0, '0.00', [])
