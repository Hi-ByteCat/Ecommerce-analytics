"""Controlled analytical toolbelt with zero raw SQL and server-enforced ActorScope.

Security invariants:
- No tool accepts ``region``, ``user_id``, or raw SQL parameters (``extra='forbid'`` rejects smuggling).
- Every query filters by ``ctx.actor.region`` and checks ``ctx.actor.can_access_source(source_id)``.
- Reconciliation tools strictly require ``ctx.actor.admin`` at both schema exposure and execution time.
- Every tool call returns a structured ``ToolReceipt`` carrying exact integer-cents facts for verification.
"""
from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app import metrics, overview
from app.models import Preview, Reconciliation, Source
from app.schemas import Query

from .contracts import ActorScope, NumericFact, ToolContext, ToolReceipt
from .sandbox import (
    SandboxSecurityError,
    execute_sandbox_code,
    export_scoped_snapshot,
    extract_sandbox_facts,
)


class _SandboxFailureError(RuntimeError):
    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _money_to_cents(value_str: str | None) -> int | None:
    if value_str is None:
        return None
    return int((Decimal(value_str) * 100).to_integral_value())


# ── Strict Pydantic Tool Argument Contracts (extra='forbid') ─────────────────

class ListSourcesArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')


class QueryMetricArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: int = Field(..., ge=1, description='Authorized data source ID')
    metric: Literal['payment_amount', 'paid_orders', 'average_order_value', 'refund_amount']
    start_date: date
    end_date: date
    channel: str | None = Field(default=None, max_length=80)


class GetOverviewArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: int = Field(..., ge=1, description='Authorized data source ID')
    months: Literal[3, 6, 12] = Field(default=6, description='Lookback window in months (3, 6, or 12)')


class BreakdownMetricArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: int = Field(..., ge=1, description='Authorized data source ID')
    metric: Literal['payment_amount', 'paid_orders', 'average_order_value', 'refund_amount']
    start_date: date
    end_date: date
    dimension: Literal['channel', 'region'] = Field(..., description='Grouping dimension: channel or region')
    channel: str | None = Field(default=None, max_length=80)


class ListReconciliationsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: int = Field(..., ge=1, description='Data source ID (admin only)')
    limit: int = Field(default=10, ge=1, le=50)


class GetReconciliationDetailArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    report_id: int = Field(..., ge=1, description='Reconciliation report ID (admin only)')


class CreateQueryPreviewArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: int = Field(..., ge=1, description='Authorized data source ID')
    metric: Literal['payment_amount', 'paid_orders', 'average_order_value', 'refund_amount']
    start_date: date
    end_date: date
    channel: str | None = Field(default=None, max_length=80)


class RunSandboxPythonArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')

    source_id: int = Field(..., ge=1, description='Authorized data source ID to export read-only snapshot (admin only)')
    start_date: date
    end_date: date
    code: str = Field(..., min_length=1, max_length=4000, description='Restricted Python code computing statistics from DATA/ORDERS/REFUNDS and storing structured output in RESULT')
    timeout_seconds: float = Field(default=5.0, ge=0.5, le=5.0, description='Subprocess timeout capped at 5 seconds')


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[ToolContext, BaseModel, str], tuple[dict[str, Any], list[NumericFact], bool]]
    admin_only: bool = False

    def to_openai_schema(self) -> dict[str, Any]:
        schema = self.args_model.model_json_schema()
        schema.pop('title', None)
        return {
            'type': 'function',
            'function': {
                'name': self.name,
                'description': self.description,
                'parameters': schema,
            },
        }


# ── Tool Implementations ─────────────────────────────────────────────────────

def _ensure_source(ctx: ToolContext, source_id: int) -> Source | None:
    if not ctx.actor.can_access_source(source_id):
        return None
    return ctx.db.get(Source, source_id)


def _validate_date_range(start_date: date, end_date: date) -> str | None:
    if start_date > end_date or (end_date - start_date).days > 3660:
        return '日期范围无效或超过十年'
    return None


def _handle_list_sources(ctx: ToolContext, args: BaseModel, execution_id: str):
    stmt = select(Source).order_by(Source.id)
    if not ctx.actor.admin:
        if not ctx.actor.allowed_source_ids:
            sources = []
        else:
            sources = list(ctx.db.scalars(stmt.where(Source.id.in_(ctx.actor.allowed_source_ids))))
    else:
        sources = list(ctx.db.scalars(stmt))
    payload = {
        'region_scope': ctx.actor.region,
        'sources': [{'id': s.id, 'name': s.name, 'version': s.version} for s in sources],
    }
    return payload, [], False


def _handle_query_metric(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, QueryMetricArgs)
    date_err = _validate_date_range(args.start_date, args.end_date)
    if date_err:
        raise ValueError(date_err)
    source = _ensure_source(ctx, args.source_id)
    if source is None:
        raise PermissionError('无数据源访问权限')
    query = Query(
        source_id=args.source_id,
        metric=args.metric,
        start_date=args.start_date,
        end_date=args.end_date,
        channel=args.channel,
    )
    value, count = metrics.aggregate(ctx.db, query, ctx.actor.to_user_dict())
    value_str = format(value, '.2f')
    is_count_metric = args.metric == 'paid_orders'
    facts = [
        NumericFact(
            label=f'{args.metric} ({args.start_date.isoformat()}..{args.end_date.isoformat()})',
            value_str=str(count) if is_count_metric else value_str,
            value_cents=None if is_count_metric else _money_to_cents(value_str),
            unit='count' if is_count_metric else 'CNY',
            source_tool='query_metric',
            execution_id=execution_id,
        ),
        NumericFact(
            label=f'{args.metric}.matched_count',
            value_str=str(count),
            value_cents=None,
            unit='count',
            source_tool='query_metric',
            execution_id=execution_id,
        ),
    ]
    payload = {
        'source_id': source.id,
        'source_name': source.name,
        'source_version': source.version,
        'definition_version': 1,
        'metric': args.metric,
        'date_basis': '退款发生日' if args.metric == 'refund_amount' else '支付日',
        'start_date': args.start_date.isoformat(),
        'end_date': args.end_date.isoformat(),
        'region_scope': ctx.actor.region,
        'channel': args.channel,
        'value': value_str,
        'matched_count': count,
    }
    return payload, facts, False


def _handle_get_overview(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, GetOverviewArgs)
    source = _ensure_source(ctx, args.source_id)
    if source is None:
        raise PermissionError('无数据源访问权限')
    summary = overview.summarize(ctx.db, args.source_id, ctx.actor.region, args.months)
    data = {
        **summary,
        'start_date': summary['start_date'].isoformat() if summary['start_date'] else None,
        'end_date': summary['end_date'].isoformat() if summary['end_date'] else None,
        'source_id': source.id,
        'source_name': source.name,
        'region_scope': ctx.actor.region,
    }
    facts = [
        NumericFact(
            label='overview.paid_amount',
            value_str=data['paid_amount'],
            value_cents=_money_to_cents(data['paid_amount']),
            unit='CNY',
            source_tool='get_overview',
            execution_id=execution_id,
        ),
        NumericFact(
            label='overview.refund_amount',
            value_str=data['refund_amount'],
            value_cents=_money_to_cents(data['refund_amount']),
            unit='CNY',
            source_tool='get_overview',
            execution_id=execution_id,
        ),
        NumericFact(
            label='overview.paid_orders',
            value_str=str(data['paid_orders']),
            value_cents=None,
            unit='count',
            source_tool='get_overview',
            execution_id=execution_id,
        ),
        NumericFact(
            label='overview.average_order_value',
            value_str=data['average_order_value'],
            value_cents=_money_to_cents(data['average_order_value']),
            unit='CNY',
            source_tool='get_overview',
            execution_id=execution_id,
        ),
    ]
    for item in data['months']:
        facts.append(NumericFact(
            label=f"overview.month.{item['month']}.paid_amount",
            value_str=item['paid_amount'],
            value_cents=_money_to_cents(item['paid_amount']),
            unit='CNY',
            source_tool='get_overview',
            execution_id=execution_id,
        ))
        facts.append(NumericFact(
            label=f"overview.month.{item['month']}.refund_amount",
            value_str=item['refund_amount'],
            value_cents=_money_to_cents(item['refund_amount']),
            unit='CNY',
            source_tool='get_overview',
            execution_id=execution_id,
        ))
    for ch in data['channels']:
        facts.append(NumericFact(
            label=f"overview.channel.{ch['channel']}.paid_amount",
            value_str=ch['paid_amount'],
            value_cents=_money_to_cents(ch['paid_amount']),
            unit='CNY',
            source_tool='get_overview',
            execution_id=execution_id,
        ))
    return data, facts, False


def _handle_breakdown_metric(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, BreakdownMetricArgs)
    date_err = _validate_date_range(args.start_date, args.end_date)
    if date_err:
        raise ValueError(date_err)
    source = _ensure_source(ctx, args.source_id)
    if source is None:
        raise PermissionError('无数据源访问权限')
    result = metrics.breakdown(
        ctx.db,
        source_id=args.source_id,
        metric=args.metric,
        start_date=args.start_date,
        end_date=args.end_date,
        dimension=args.dimension,
        user=ctx.actor.to_user_dict(),
        channel=args.channel,
    )
    result['source_name'] = source.name
    is_count_metric = args.metric == 'paid_orders'
    facts: list[NumericFact] = [
        NumericFact(
            label=f'breakdown.{args.metric}.total',
            value_str=str(result['total_count']) if is_count_metric else result['total_value'],
            value_cents=None if is_count_metric else result['total_value_cents'],
            unit='count' if is_count_metric else 'CNY',
            source_tool='breakdown_metric',
            execution_id=execution_id,
        ),
        NumericFact(
            label=f'breakdown.{args.metric}.total_count',
            value_str=str(result['total_count']),
            value_cents=None,
            unit='count',
            source_tool='breakdown_metric',
            execution_id=execution_id,
        ),
    ]
    for grp in result['groups']:
        facts.append(NumericFact(
            label=f"breakdown.{args.dimension}.{grp['key']}.{args.metric}",
            value_str=str(grp['count']) if is_count_metric else grp['value'],
            value_cents=None if is_count_metric else grp['value_cents'],
            unit='count' if is_count_metric else 'CNY',
            source_tool='breakdown_metric',
            execution_id=execution_id,
        ))
        if grp['share_pct'] is not None:
            facts.append(NumericFact(
                label=f"breakdown.{args.dimension}.{grp['key']}.share_pct",
                value_str=grp['share_pct'],
                value_cents=None,
                unit='percent',
                source_tool='breakdown_metric',
                execution_id=execution_id,
            ))
    return result, facts, False


def _handle_list_reconciliations(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, ListReconciliationsArgs)
    if not ctx.actor.admin:
        raise PermissionError('需要管理员权限')
    source = ctx.db.get(Source, args.source_id)
    if source is None:
        raise LookupError('数据源不存在')
    rows = ctx.db.scalars(
        select(Reconciliation)
        .where(Reconciliation.source_id == args.source_id)
        .order_by(Reconciliation.created_at.desc(), Reconciliation.id.desc())
        .limit(args.limit)
    ).all()
    items = []
    for rec in rows:
        report = json.loads(rec.report)
        items.append({
            'id': rec.id,
            'source_id': rec.source_id,
            'start_date': rec.start_date.isoformat() if rec.start_date else None,
            'end_date': rec.end_date.isoformat() if rec.end_date else None,
            'created_at': rec.created_at.replace(tzinfo=timezone.utc).isoformat(),
            'system_total': report.get('system_total'),
            'channel_total': report.get('channel_total'),
            'difference': report.get('difference'),
            'matched': report.get('matched'),
            'discrepancy_count': len(report.get('items') or []),
        })
    return {'source_id': args.source_id, 'source_name': source.name, 'reports': items}, [], False


def _handle_get_reconciliation_detail(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, GetReconciliationDetailArgs)
    if not ctx.actor.admin:
        raise PermissionError('需要管理员权限')
    rec = ctx.db.get(Reconciliation, args.report_id)
    if rec is None:
        raise LookupError('对账报告不存在')
    report = json.loads(rec.report)
    payload = {
        'id': rec.id,
        'source_id': rec.source_id,
        'start_date': rec.start_date.isoformat() if rec.start_date else None,
        'end_date': rec.end_date.isoformat() if rec.end_date else None,
        'created_at': rec.created_at.replace(tzinfo=timezone.utc).isoformat(),
        **report,
    }
    facts = [
        NumericFact(
            label=f'reconciliation.{rec.id}.system_total',
            value_str=report['system_total'],
            value_cents=_money_to_cents(report['system_total']),
            unit='CNY',
            source_tool='get_reconciliation_detail',
            execution_id=execution_id,
        ),
        NumericFact(
            label=f'reconciliation.{rec.id}.channel_total',
            value_str=report['channel_total'],
            value_cents=_money_to_cents(report['channel_total']),
            unit='CNY',
            source_tool='get_reconciliation_detail',
            execution_id=execution_id,
        ),
        NumericFact(
            label=f'reconciliation.{rec.id}.difference',
            value_str=report['difference'],
            value_cents=_money_to_cents(report['difference']),
            unit='CNY',
            source_tool='get_reconciliation_detail',
            execution_id=execution_id,
        ),
        NumericFact(
            label=f'reconciliation.{rec.id}.matched',
            value_str=str(report['matched']),
            value_cents=None,
            unit='count',
            source_tool='get_reconciliation_detail',
            execution_id=execution_id,
        ),
    ]
    for item in report.get('items') or []:
        oid = item.get('order_id', '')
        rid = item.get('refund_id') or 'none'
        for field_name in ('system_amount', 'channel_amount', 'difference'):
            val = item.get(field_name)
            if val is not None:
                facts.append(NumericFact(
                    label=f'reconciliation.{rec.id}.{oid}.{rid}.{field_name}',
                    value_str=val,
                    value_cents=_money_to_cents(val),
                    unit='CNY',
                    source_tool='get_reconciliation_detail',
                    execution_id=execution_id,
                ))
    return payload, facts, False


def _handle_create_query_preview(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, CreateQueryPreviewArgs)
    date_err = _validate_date_range(args.start_date, args.end_date)
    if date_err:
        raise ValueError(date_err)
    source = _ensure_source(ctx, args.source_id)
    if source is None:
        raise PermissionError('无数据源访问权限')
    query = Query(
        source_id=args.source_id,
        metric=args.metric,
        start_date=args.start_date,
        end_date=args.end_date,
        channel=args.channel,
    )
    preview = Preview(
        id=secrets.token_urlsafe(24),
        user_id=ctx.actor.user_id,
        payload=query.model_dump_json(),
        region=ctx.actor.region,
        source_version=source.version,
        expires=_utc_now_naive() + timedelta(minutes=5),
    )
    ctx.db.add(preview)
    ctx.db.flush()
    payload = {
        'preview_id': preview.id,
        'source_id': source.id,
        'source_name': source.name,
        'source_version': source.version,
        'region_scope': preview.region,
        'metric': args.metric,
        'start_date': args.start_date.isoformat(),
        'end_date': args.end_date.isoformat(),
        'channel': args.channel,
        'expires': preview.expires.replace(tzinfo=timezone.utc).isoformat(),
    }
    return payload, [], True


def _handle_run_sandbox_python(ctx: ToolContext, args: BaseModel, execution_id: str):
    assert isinstance(args, RunSandboxPythonArgs)
    if not ctx.actor.admin:
        raise PermissionError('沙箱计算仅限管理员权限执行')
    date_err = _validate_date_range(args.start_date, args.end_date)
    if date_err:
        raise ValueError(date_err)
    source = _ensure_source(ctx, args.source_id)
    if source is None:
        raise PermissionError('无数据源访问权限')

    sandbox_dir = ctx.artifact_root / ctx.run_id / 'sandbox' / execution_id
    snap_meta = export_scoped_snapshot(
        ctx.db,
        actor=ctx.actor,
        source=source,
        start_date=args.start_date,
        end_date=args.end_date,
        sandbox_dir=sandbox_dir,
    )
    run_res = execute_sandbox_code(
        args.code,
        sandbox_dir=sandbox_dir,
        timeout_seconds=args.timeout_seconds,
    )
    if not run_res.ok:
        raise _SandboxFailureError(
            run_res.error_message or '沙箱执行失败',
            code=run_res.error_code or 'sandbox_runtime_error',
        )
    facts = extract_sandbox_facts(run_res.result, execution_id)
    payload = {
        'source_id': source.id,
        'source_name': source.name,
        'region_scope': ctx.actor.region,
        'start_date': args.start_date.isoformat(),
        'end_date': args.end_date.isoformat(),
        'snapshot': snap_meta,
        'stdout': run_res.stdout,
        'result': run_res.result,
        'truncated': run_res.truncated,
    }
    return payload, facts, False


# ── Registry & Execution Dispatcher ──────────────────────────────────────────

class ToolRegistry:
    """Registry of controlled analytical tools with defense-in-depth scope enforcement."""

    def __init__(self, specs: list[ToolSpec]) -> None:
        self._specs: dict[str, ToolSpec] = {spec.name: spec for spec in specs}

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(self._specs.keys())

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def openai_tool_schemas(self, actor: ActorScope) -> list[dict[str, Any]]:
        return [
            spec.to_openai_schema()
            for spec in self._specs.values()
            if not spec.admin_only or actor.admin
        ]

    def execute(self, ctx: ToolContext, call_id: str, tool_name: str, raw_arguments: dict[str, Any]) -> ToolReceipt:
        execution_id = f'exec_{secrets.token_hex(8)}'
        started = time.monotonic()
        safe_args = dict(raw_arguments) if isinstance(raw_arguments, dict) else {}
        ctx.trace_sink.on_tool_start(ctx.run_id, execution_id, tool_name, safe_args)

        spec = self._specs.get(tool_name)
        if spec is None:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=safe_args,
                ok=False,
                error_code='unknown_tool',
                display_text=json.dumps({'error': 'unknown_tool', 'message': f'未知工具: {tool_name}'}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            ctx.trace_sink.on_tool_end(ctx.run_id, receipt)
            return receipt

        if spec.admin_only and not ctx.actor.admin:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=safe_args,
                ok=False,
                error_code='admin_required',
                display_text=json.dumps({'error': 'admin_required', 'message': '需要管理员权限'}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            ctx.trace_sink.on_tool_end(ctx.run_id, receipt)
            return receipt

        try:
            validated = spec.args_model.model_validate(safe_args)
        except ValidationError as exc:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=safe_args,
                ok=False,
                error_code='invalid_arguments',
                display_text=json.dumps(
                    {
                        'error': 'invalid_arguments',
                        'message': '工具参数校验失败（不允许传入未声明字段或非法范围）',
                        'fields': ['.'.join(str(p) for p in err.get('loc', ())) for err in exc.errors()],
                    },
                    ensure_ascii=False,
                ),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            ctx.trace_sink.on_tool_end(ctx.run_id, receipt)
            return receipt

        try:
            raw_data, facts, requires_approval = spec.handler(ctx, validated, execution_id)
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=validated.model_dump(mode='json'),
                ok=True,
                raw_data=raw_data,
                display_text=json.dumps(raw_data, ensure_ascii=False),
                facts=facts,
                duration_ms=int((time.monotonic() - started) * 1000),
                requires_approval=requires_approval,
            )
        except PermissionError as exc:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=validated.model_dump(mode='json'),
                ok=False,
                error_code='permission_denied',
                display_text=json.dumps({'error': 'permission_denied', 'message': str(exc)}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except LookupError as exc:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=validated.model_dump(mode='json'),
                ok=False,
                error_code='not_found',
                display_text=json.dumps({'error': 'not_found', 'message': str(exc)}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except SandboxSecurityError as exc:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=validated.model_dump(mode='json'),
                ok=False,
                error_code=exc.code,
                display_text=json.dumps({'error': exc.code, 'message': str(exc)}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except _SandboxFailureError as exc:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=validated.model_dump(mode='json'),
                ok=False,
                error_code=exc.code,
                display_text=json.dumps({'error': exc.code, 'message': str(exc)}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except ValueError as exc:
            receipt = ToolReceipt(
                call_id=call_id,
                execution_id=execution_id,
                tool_name=tool_name,
                arguments=validated.model_dump(mode='json'),
                ok=False,
                error_code='invalid_arguments',
                display_text=json.dumps({'error': 'invalid_arguments', 'message': str(exc)}, ensure_ascii=False),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        ctx.trace_sink.on_tool_end(ctx.run_id, receipt)
        return receipt


def build_default_tool_registry() -> ToolRegistry:
    return ToolRegistry([
        ToolSpec(
            name='list_sources',
            description='List immutable order data sources authorized for the current user.',
            args_model=ListSourcesArgs,
            handler=_handle_list_sources,
        ),
        ToolSpec(
            name='query_metric',
            description='Query one fixed e-commerce metric (payment_amount, paid_orders, average_order_value, or refund_amount) over a date range within the caller scope.',
            args_model=QueryMetricArgs,
            handler=_handle_query_metric,
        ),
        ToolSpec(
            name='get_overview',
            description='Get multi-month paid/refund trends and channel distribution for an authorized data source.',
            args_model=GetOverviewArgs,
            handler=_handle_get_overview,
        ),
        ToolSpec(
            name='breakdown_metric',
            description='Break down a metric by channel or region over a date range to support attribution and contribution analysis.',
            args_model=BreakdownMetricArgs,
            handler=_handle_breakdown_metric,
        ),
        ToolSpec(
            name='list_reconciliations',
            description='List refund reconciliation report history for a data source (admin only).',
            args_model=ListReconciliationsArgs,
            handler=_handle_list_reconciliations,
            admin_only=True,
        ),
        ToolSpec(
            name='get_reconciliation_detail',
            description='Inspect full item-level discrepancies for a specific refund reconciliation report (admin only).',
            args_model=GetReconciliationDetailArgs,
            handler=_handle_get_reconciliation_detail,
            admin_only=True,
        ),
        ToolSpec(
            name='create_query_preview',
            description='Create a 5-minute single-use query preview bound to caller permissions for human approval before recording formal query history.',
            args_model=CreateQueryPreviewArgs,
            handler=_handle_create_query_preview,
        ),
        ToolSpec(
            name='run_sandbox_python',
            description='Run restricted read-only Python analytics on an ActorScope-exported JSON/CSV snapshot inside an isolated per-run sandbox directory with strict import allowlist and <=5s timeout (admin only).',
            args_model=RunSandboxPythonArgs,
            handler=_handle_run_sandbox_python,
            admin_only=True,
        ),
    ])
