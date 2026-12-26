"""Fixed metric definitions shared by previews, history, and controlled agent tools."""
from decimal import Decimal

from sqlalchemy import func, select

from .models import Order, RefundEvent


def _money_str(cents: int) -> str:
    return format(Decimal(cents).scaleb(-2), '.2f')


def aggregate(db, data, user):
    if data.metric == 'refund_amount':
        stmt = select(func.count(Order.id.distinct()), func.coalesce(func.sum(RefundEvent.amount_cents), 0))
        stmt = stmt.select_from(Order).join(RefundEvent, RefundEvent.order_pk == Order.id)
        day = RefundEvent.day
    else:
        stmt = select(func.count(Order.id), func.coalesce(func.sum(Order.amount_cents), 0))
        day = Order.day
    stmt = stmt.where(day.between(data.start_date, data.end_date), Order.status == 'paid',
                      Order.source_id == data.source_id)
    if user['region'] is not None:
        stmt = stmt.where(Order.region == user['region'])
    if data.channel:
        stmt = stmt.where(Order.channel == data.channel)
    count, total_cents = db.execute(stmt).one()
    value = Decimal(total_cents).scaleb(-2)
    if data.metric == 'paid_orders':
        value = Decimal(count)
    elif data.metric == 'average_order_value' and count:
        value /= count
    return value.quantize(Decimal('.01')), count


def breakdown(db, source_id, metric, start_date, end_date, dimension, user, channel=None):
    """Read-only metric breakdown grouped by channel or region under server-enforced scope."""
    if metric not in ('payment_amount', 'paid_orders', 'average_order_value', 'refund_amount'):
        raise ValueError(f'Unsupported metric: {metric}')
    if dimension not in ('channel', 'region'):
        raise ValueError(f'Unsupported dimension: {dimension}')
    if start_date > end_date or (end_date - start_date).days > 3660:
        raise ValueError('日期范围无效或超过十年')

    group_col = Order.channel if dimension == 'channel' else Order.region
    if metric == 'refund_amount':
        stmt = select(
            group_col,
            func.count(Order.id.distinct()),
            func.coalesce(func.sum(RefundEvent.amount_cents), 0),
        ).select_from(Order).join(RefundEvent, RefundEvent.order_pk == Order.id)
        day = RefundEvent.day
    else:
        stmt = select(
            group_col,
            func.count(Order.id),
            func.coalesce(func.sum(Order.amount_cents), 0),
        ).select_from(Order)
        day = Order.day

    stmt = stmt.where(
        day.between(start_date, end_date),
        Order.status == 'paid',
        Order.source_id == source_id,
    )
    if user['region'] is not None:
        stmt = stmt.where(Order.region == user['region'])
    if channel:
        stmt = stmt.where(Order.channel == channel)

    raw_rows = db.execute(stmt.group_by(group_col)).all()

    total_count = sum(int(count) for _, count, _ in raw_rows)
    total_cents = sum(int(cents) for _, _, cents in raw_rows)

    if metric == 'paid_orders':
        total_value = Decimal(total_count).quantize(Decimal('.01'))
        total_value_cents = None
    elif metric == 'average_order_value':
        total_value = (Decimal(total_cents).scaleb(-2) / total_count).quantize(Decimal('.01')) if total_count else Decimal('0.00')
        total_value_cents = int(total_value * 100)
    else:
        total_value = Decimal(total_cents).scaleb(-2).quantize(Decimal('.01'))
        total_value_cents = total_cents

    groups = []
    for key, count, cents in raw_rows:
        count = int(count)
        cents = int(cents)
        if metric == 'paid_orders':
            group_val = Decimal(count).quantize(Decimal('.01'))
            group_cents = None
            share = format((Decimal(count) * 100 / total_count).quantize(Decimal('.01')), '.2f') if total_count else '0.00'
            sort_num = Decimal(count)
        elif metric == 'average_order_value':
            group_val = (Decimal(cents).scaleb(-2) / count).quantize(Decimal('.01')) if count else Decimal('0.00')
            group_cents = int(group_val * 100)
            share = None
            sort_num = group_val
        else:
            group_val = Decimal(cents).scaleb(-2).quantize(Decimal('.01'))
            group_cents = cents
            share = format((Decimal(cents) * 100 / total_cents).quantize(Decimal('.01')), '.2f') if total_cents else '0.00'
            sort_num = Decimal(cents)

        groups.append({
            'key': key,
            'value': format(group_val, '.2f'),
            'value_cents': group_cents,
            'count': count,
            'share_pct': share,
            '_sort_num': sort_num,
        })

    groups.sort(key=lambda item: (-item['_sort_num'], item['key']))
    for item in groups:
        del item['_sort_num']

    return {
        'source_id': source_id,
        'metric': metric,
        'dimension': dimension,
        'start_date': start_date.isoformat(),
        'end_date': end_date.isoformat(),
        'region_scope': user['region'],
        'channel_filter': channel,
        'total_value': format(total_value, '.2f'),
        'total_value_cents': total_value_cents,
        'total_count': total_count,
        'groups': groups,
    }
