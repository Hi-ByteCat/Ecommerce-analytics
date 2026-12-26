"""Read-only payment and refund summaries for an authorized source and region."""
from calendar import monthrange
from datetime import date
from decimal import Decimal

from sqlalchemy import extract, func, select

from .models import Order, RefundEvent


def money(cents):
    return format(Decimal(cents).scaleb(-2), '.2f')


def month_start(index):
    year, month = divmod(index, 12)
    return date(year + 1, month + 1, 1)


def summarize(db, source_id, region, months):
    scope = [Order.source_id == source_id, Order.status == 'paid']
    if region is not None:
        scope.append(Order.region == region)
    payments = select().select_from(Order).where(*scope)
    refunds = payments.join(RefundEvent, RefundEvent.order_pk == Order.id)
    latest_days = db.execute(select(
        payments.with_only_columns(func.max(Order.day)).scalar_subquery(),
        refunds.with_only_columns(func.max(RefundEvent.day)).scalar_subquery(),
    )).one()
    latest = max((day for day in latest_days if day is not None), default=None)
    result = {
        'start_date': None, 'end_date': None, 'paid_amount': '0.00', 'refund_amount': '0.00',
        'paid_orders': 0, 'average_order_value': '0.00', 'months': [], 'channels': [],
    }
    if latest is None:
        return result

    last_index = (latest.year - 1) * 12 + latest.month - 1
    first_index = max(0, last_index - months + 1)
    start = month_start(first_index)
    end = latest.replace(day=monthrange(latest.year, latest.month)[1])
    monthly = {}
    for index in range(first_index, last_index + 1):
        day = month_start(index)
        monthly[(day.year, day.month)] = {
            'month': day.isoformat()[:7], 'paid_amount': '0.00', 'refund_amount': '0.00',
        }

    paid_year, paid_month = extract('year', Order.day), extract('month', Order.day)
    paid_total, paid_count = 0, 0
    payments = payments.where(Order.day.between(start, end))
    for year, month, cents, count in db.execute(payments.with_only_columns(
        paid_year, paid_month, func.sum(Order.amount_cents), func.count(Order.id),
    ).group_by(paid_year, paid_month)):
        paid_total += cents
        paid_count += count
        monthly[(year, month)]['paid_amount'] = money(cents)

    refund_year, refund_month = extract('year', RefundEvent.day), extract('month', RefundEvent.day)
    refund_total = 0
    for year, month, cents in db.execute(refunds.where(RefundEvent.day.between(start, end)).with_only_columns(
        refund_year, refund_month, func.sum(RefundEvent.amount_cents),
    ).group_by(refund_year, refund_month)):
        refund_total += cents
        monthly[(year, month)]['refund_amount'] = money(cents)

    channel_sum = func.sum(Order.amount_cents)
    channel_rows = db.execute(payments.with_only_columns(Order.channel, channel_sum)
                              .group_by(Order.channel).order_by(channel_sum.desc(), Order.channel))
    result.update(
        start_date=start, end_date=end, paid_amount=money(paid_total), refund_amount=money(refund_total),
        paid_orders=paid_count, average_order_value=money(Decimal(paid_total) / paid_count) if paid_count else '0.00',
        months=list(monthly.values()),
        channels=[{'channel': channel, 'paid_amount': money(cents)} for channel, cents in channel_rows],
    )
    return result
