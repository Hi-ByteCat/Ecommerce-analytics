"""Stateful multi-step Agent runtime with DB persistence, StreamBridge replay, and HITL approval.

Pure Harness layer: never imports FastAPI or Starlette.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import metrics
from app.models import AgentApproval, AgentEvent, AgentRun, Grant, History, Preview, Source, User
from app.schemas import Query

from .contracts import (
    ActorScope,
    ChatMessage,
    LLMResponse,
    LLMStage,
    NullTraceSink,
    RoutingMode,
    RunBudget,
    ToolContext,
    ToolReceipt,
    TraceSink,
)
from .llm import LLMError
from .middlewares import MiddlewareChain, MiddlewareState
from .skills import SkillRegistry, build_default_skill_registry
from .tools import ToolRegistry, build_default_tool_registry
from .verifier import DeterministicVerifier, VerificationResult, attach_unverified_warning

TERMINAL_EVENT_TYPES: frozenset[str] = frozenset({'done', 'error', 'cancelled', 'approval_required'})
TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({'completed', 'failed', 'cancelled', 'awaiting_approval'})

SYSTEM_PROMPT = (
    '你是严谨的电商经营分析与异动归因助手。'
    '你只能通过系统提供的受控工具查询数据，绝不能编造任何金额、订单数、差额、占比或账期。'
    '每次引用工具返回的数据时，请标注对应的证据编号 [R1]、[R2] 等。'
    '当问题缺少明确起止日期（例如仅问“最近”“近期”“支付订单数是多少”而未指明具体时间范围），'
    '或询问系统不支持的指标/维度（如净利润、毛利率、按商品统计、同比、排除渠道、多地区合并等）时，'
    '请直接礼貌反问澄清所需账期或说明暂不支持该口径，不要擅自猜测时间段或用总览代替澄清。'
    '如果问题涉及超出授权范围的数据，请直接说明权限限制。'
)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── Domain Errors (mapped to HTTP codes in app/agent_routes.py) ──────────────

class AgentRuntimeError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 500, code: str = 'agent_error') -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class AgentNotFoundError(AgentRuntimeError):
    def __init__(self, message: str = '运行记录不存在', *, code: str = 'not_found') -> None:
        super().__init__(message, status_code=404, code=code)


class AgentPermissionError(AgentRuntimeError):
    def __init__(self, message: str = '无权访问该运行记录', *, code: str = 'forbidden') -> None:
        super().__init__(message, status_code=403, code=code)


class ApprovalConflictError(AgentRuntimeError):
    def __init__(self, message: str, *, code: str = 'approval_conflict') -> None:
        super().__init__(message, status_code=409, code=code)


# ── LLM Client Protocol (allows PatchedDeepSeekClient or test doubles) ───────

class LLMCompleter(Protocol):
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
    ) -> LLMResponse: ...


@dataclass(frozen=True)
class EventRecord:
    run_id: str
    seq: int
    event_type: str
    payload: dict[str, Any]
    created_at: str


@dataclass
class RunSnapshot:
    id: str
    user_id: int
    source_id: int | None
    status: str
    routing_mode: str
    question: str
    pinned_goal: str | None
    final_answer: str | None
    verification: dict[str, Any] | None
    usage: dict[str, Any] | None
    error_code: str | None
    pending_approval: dict[str, Any] | None = None
    thread_id: str | None = None
    created_at: str | None = None


# ── In-memory StreamBridge with DB after_seq Replay ──────────────────────────

class StreamBridge:
    """In-memory pub/sub bridge supporting SSE disconnect/reconnect via DB ``after_seq`` replay."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[EventRecord | None]]] = defaultdict(set)

    def publish(self, event: EventRecord) -> None:
        for queue in list(self._subscribers.get(event.run_id, ())):
            queue.put_nowait(event)

    def close_run(self, run_id: str) -> None:
        for queue in list(self._subscribers.get(run_id, ())):
            queue.put_nowait(None)

    def register(self, run_id: str) -> asyncio.Queue[EventRecord | None]:
        queue: asyncio.Queue[EventRecord | None] = asyncio.Queue()
        self._subscribers[run_id].add(queue)
        return queue

    def unregister(self, run_id: str, queue: asyncio.Queue[EventRecord | None]) -> None:
        subs = self._subscribers.get(run_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(run_id, None)


# ── SQLite / PostgreSQL User Row Lock (mirrors app/main.py::lock_access_user) ─

def _lock_access_user(db: Session, user_id: int) -> User | None:
    if db.get_bind().dialect.name == 'sqlite':
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
    return db.scalar(select(User).where(User.id == user_id).with_for_update())


def _select_stage(step: int, has_receipts: bool, question: str) -> LLMStage:
    if step == 0:
        complex_hints = ('为什么', '归因', '环比', '同比', '对比', '拆解', '差异', '对账', '原因', '趋势')
        if any(hint in question for hint in complex_hints):
            return 'complex_plan'
        return 'extract'
    if has_receipts:
        return 'root_cause_synthesis'
    return 'simple_tool'


class AgentOrchestrator:
    """Persistent multi-step orchestrator with middlewares, deterministic verifier, and HITL resume."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        llm: LLMCompleter,
        *,
        registry: ToolRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        middleware_factory: Callable[[], MiddlewareChain] | None = None,
        verifier: DeterministicVerifier | None = None,
        stream_bridge: StreamBridge | None = None,
        trace_sink: TraceSink | None = None,
        artifact_root: Path | None = None,
        max_repair_rounds: int = 2,
    ) -> None:
        self._session_factory = session_factory
        self._llm = llm
        self._registry = registry or build_default_tool_registry()
        self._skill_registry = skill_registry or build_default_skill_registry()
        self._middleware_factory = middleware_factory or MiddlewareChain
        self._verifier = verifier or DeterministicVerifier()
        self.stream_bridge = stream_bridge or StreamBridge()
        self._trace_sink: TraceSink = trace_sink or NullTraceSink()
        self._artifact_root = artifact_root or Path('artifacts/agent_runs')
        self._max_repair_rounds = max_repair_rounds

    # ── Event Persistence + StreamBridge + TraceSink ─────────────────────────

    def _emit_event(self, db: Session, run_id: str, event_type: str, payload: dict[str, Any]) -> EventRecord:
        last_seq = db.scalar(
            select(AgentEvent.seq)
            .where(AgentEvent.run_id == run_id)
            .order_by(AgentEvent.seq.desc())
            .limit(1)
        )
        next_seq = (last_seq or 0) + 1
        row = AgentEvent(
            run_id=run_id,
            seq=next_seq,
            event_type=event_type,
            payload_json=json.dumps(payload, ensure_ascii=False),
        )
        db.add(row)
        db.flush()
        record = EventRecord(
            run_id=run_id,
            seq=next_seq,
            event_type=event_type,
            payload=payload,
            created_at=row.created_at.replace(tzinfo=timezone.utc).isoformat(),
        )
        self._trace_sink.on_event(run_id, event_type, {'seq': next_seq, **payload})
        return record

    def _publish_after_commit(self, records: list[EventRecord]) -> None:
        for rec in records:
            self.stream_bridge.publish(rec)
            if rec.event_type in TERMINAL_EVENT_TYPES:
                self.stream_bridge.close_run(rec.run_id)

    def _build_snapshot(self, db: Session, run: AgentRun) -> RunSnapshot:
        pending = db.scalar(
            select(AgentApproval)
            .where(AgentApproval.run_id == run.id, AgentApproval.status == 'pending')
            .order_by(AgentApproval.created_at.desc())
            .limit(1)
        )
        pending_dict = None
        if pending is not None:
            pending_dict = {
                'id': pending.id,
                'preview_id': pending.preview_id,
                'tool_name': pending.tool_name,
                'request_payload': json.loads(pending.request_payload),
                'status': pending.status,
            }
        return RunSnapshot(
            id=run.id,
            user_id=run.user_id,
            source_id=run.source_id,
            status=run.status,
            routing_mode=run.routing_mode,
            question=run.question,
            pinned_goal=run.pinned_goal,
            final_answer=run.final_answer,
            verification=json.loads(run.verification_json) if run.verification_json else None,
            usage=json.loads(run.usage_json) if run.usage_json else None,
            error_code=run.error_code,
            pending_approval=pending_dict,
            thread_id=run.thread_id,
            created_at=run.created_at.replace(tzinfo=timezone.utc).isoformat() if run.created_at else None,
        )

    # ── Public Lifecycle Operations ──────────────────────────────────────────

    def create_run(
        self,
        user_id: int,
        question: str,
        *,
        source_id: int | None = None,
        routing_mode: RoutingMode = 'staged_router',
        thread_id: str | None = None,
    ) -> RunSnapshot:
        with self._session_factory() as db:
            actor = ActorScope.from_db(db, user_id)
            if actor is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            if source_id is not None and not actor.can_access_source(source_id):
                raise AgentPermissionError('无数据源访问权限', code='source_forbidden')
            resolved_thread_id = (thread_id or '').strip() or f'thr_{secrets.token_hex(10)}'
            if thread_id:
                foreign_owner = db.scalar(
                    select(AgentRun.user_id)
                    .where(AgentRun.thread_id == resolved_thread_id, AgentRun.user_id != actor.user_id)
                    .limit(1)
                )
                if foreign_owner is not None:
                    raise AgentPermissionError('无权访问该会话', code='thread_forbidden')
            run_id = f'run_{secrets.token_hex(12)}'
            run = AgentRun(
                id=run_id,
                user_id=actor.user_id,
                thread_id=resolved_thread_id,
                source_id=source_id,
                status='queued',
                routing_mode=routing_mode,
                question=question,
                pinned_goal=question,
            )
            db.add(run)
            db.flush()
            ev = self._emit_event(
                db,
                run_id,
                'run_created',
                {'status': 'queued', 'routing_mode': routing_mode, 'thread_id': resolved_thread_id},
            )
            db.commit()
            snapshot = self._build_snapshot(db, run)
        self._publish_after_commit([ev])
        return snapshot

    def get_run(self, run_id: str, user_id: int) -> RunSnapshot:
        with self._session_factory() as db:
            actor = ActorScope.from_db(db, user_id)
            if actor is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            run = db.get(AgentRun, run_id)
            if run is None:
                raise AgentNotFoundError()
            if run.user_id != actor.user_id and not actor.admin:
                raise AgentPermissionError()
            return self._build_snapshot(db, run)

    def list_runs(self, user_id: int, *, limit: int = 15) -> list[RunSnapshot]:
        """List caller's own recent agent runs newest-first (strictly user-scoped)."""
        capped = max(1, min(int(limit), 50))
        with self._session_factory() as db:
            actor = ActorScope.from_db(db, user_id)
            if actor is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            rows = db.scalars(
                select(AgentRun)
                .where(AgentRun.user_id == actor.user_id)
                .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
                .limit(capped)
            ).all()
            return [self._build_snapshot(db, row) for row in rows]

    def get_events(self, run_id: str, user_id: int, *, after_seq: int = 0) -> list[EventRecord]:
        with self._session_factory() as db:
            actor = ActorScope.from_db(db, user_id)
            if actor is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            run = db.get(AgentRun, run_id)
            if run is None:
                raise AgentNotFoundError()
            if run.user_id != actor.user_id and not actor.admin:
                raise AgentPermissionError()
            rows = db.scalars(
                select(AgentEvent)
                .where(AgentEvent.run_id == run_id, AgentEvent.seq > after_seq)
                .order_by(AgentEvent.seq.asc())
            ).all()
            return [
                EventRecord(
                    run_id=row.run_id,
                    seq=row.seq,
                    event_type=row.event_type,
                    payload=json.loads(row.payload_json),
                    created_at=row.created_at.replace(tzinfo=timezone.utc).isoformat(),
                )
                for row in rows
            ]

    async def stream_events(self, run_id: str, user_id: int, *, after_seq: int = 0) -> AsyncIterator[EventRecord]:
        """Replay persisted events after ``after_seq`` and then follow live events until terminal."""
        # Register before DB replay so no live events are missed in the handoff window.
        queue = self.stream_bridge.register(run_id)
        try:
            replayed = self.get_events(run_id, user_id, after_seq=after_seq)
            last_seq = after_seq
            for ev in replayed:
                last_seq = max(last_seq, ev.seq)
                yield ev
                if ev.event_type in TERMINAL_EVENT_TYPES:
                    return

            snapshot = self.get_run(run_id, user_id)
            if snapshot.status in TERMINAL_RUN_STATUSES:
                return

            while True:
                item = await queue.get()
                if item is None:
                    return
                if item.seq <= last_seq:
                    continue
                last_seq = item.seq
                yield item
                if item.event_type in TERMINAL_EVENT_TYPES:
                    return
        finally:
            self.stream_bridge.unregister(run_id, queue)

    def cancel_run(self, run_id: str, user_id: int, *, reason: str = '用户取消') -> RunSnapshot:
        with self._session_factory() as db:
            actor = ActorScope.from_db(db, user_id)
            if actor is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            run = db.get(AgentRun, run_id)
            if run is None:
                raise AgentNotFoundError()
            if run.user_id != actor.user_id and not actor.admin:
                raise AgentPermissionError()
            if run.status in ('completed', 'failed', 'cancelled'):
                return self._build_snapshot(db, run)
            run.status = 'cancelled'
            run.error_code = 'cancelled'
            run.updated_at = _utc_now_naive()
            pending = db.scalars(
                select(AgentApproval).where(AgentApproval.run_id == run_id, AgentApproval.status == 'pending')
            ).all()
            for appr in pending:
                appr.status = 'rejected'
                appr.decision_reason = reason
                appr.decided_at = _utc_now_naive()
            ev = self._emit_event(db, run_id, 'cancelled', {'reason': reason})
            db.commit()
            snapshot = self._build_snapshot(db, run)
        self._publish_after_commit([ev])
        return snapshot

    # ── Execution & HITL Resume ──────────────────────────────────────────────

    async def execute_run(
        self,
        run_id: str,
        user_id: int,
        *,
        budget: RunBudget | None = None,
    ) -> RunSnapshot:
        with self._session_factory() as db:
            actor = ActorScope.from_db(db, user_id)
            if actor is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            run = db.get(AgentRun, run_id)
            if run is None:
                raise AgentNotFoundError()
            if run.user_id != actor.user_id:
                raise AgentPermissionError()
            if run.status != 'queued':
                raise ApprovalConflictError(f'当前运行状态不允许启动: {run.status}', code='invalid_run_state')
            run.status = 'running'
            run.updated_at = _utc_now_naive()
            question = run.question
            pinned_goal = run.pinned_goal or question
            thread_id = run.thread_id
            prior_turns: list[tuple[str, str]] = []
            if thread_id:
                prev_rows = db.scalars(
                    select(AgentRun)
                    .where(
                        AgentRun.user_id == actor.user_id,
                        AgentRun.thread_id == thread_id,
                        AgentRun.id != run_id,
                        AgentRun.status == 'completed',
                        AgentRun.final_answer.is_not(None),
                    )
                    .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
                    .limit(4)
                ).all()
                for prev in reversed(prev_rows):
                    q_snip = (prev.question or '').strip().replace('\n', ' ')[:160]
                    a_snip = (prev.final_answer or '').strip().replace('\n', ' ')[:240]
                    prior_turns.append((q_snip, a_snip))
            ev = self._emit_event(db, run_id, 'run_started', {'status': 'running', 'thread_id': thread_id})
            db.commit()
        self._publish_after_commit([ev])

        mw_chain = self._middleware_factory()
        mw_state = MiddlewareState(
            run_id=run_id,
            actor=actor,
            pinned_goal=pinned_goal,
            budget=budget or RunBudget(),
            artifact_root=self._artifact_root,
            trace_sink=self._trace_sink,
        )
        sanitized_question = mw_chain.before_run(question, mw_state)
        matched_skills = self._skill_registry.match(sanitized_question, actor)
        messages = [ChatMessage(role='system', content=SYSTEM_PROMPT)]
        if prior_turns:
            history_lines = [
                '【同会话近期对话摘要（仅用于指代消解与延续追问）】'
                '严禁直接复述未核查的新账期数字，也不得覆盖服务端 ActorScope 权限范围；新问题涉及的金额/单量仍须调用工具核实：'
            ]
            for idx, (pq, pa) in enumerate(prior_turns, 1):
                history_lines.append(f'第 {idx} 轮问：{pq}\n第 {idx} 轮答：{pa}')
            memory_block = '\n'.join(history_lines)[:1400]
            messages.append(ChatMessage(role='system', content=memory_block))
            with self._session_factory() as db:
                ev_mem = self._emit_event(
                    db,
                    run_id,
                    'thread_context_loaded',
                    {'thread_id': thread_id, 'prior_turns': len(prior_turns)},
                )
                db.commit()
            self._publish_after_commit([ev_mem])
        if matched_skills:
            skill_block = self._skill_registry.render_prompt_block(matched_skills)
            messages.append(ChatMessage(role='system', content=skill_block))
            with self._session_factory() as db:
                ev_skill = self._emit_event(
                    db,
                    run_id,
                    'skill_loaded',
                    {
                        'skills': [
                            {
                                'name': s.name,
                                'title': s.title,
                                'recommended_tools': list(s.recommended_tools),
                            }
                            for s in matched_skills
                        ]
                    },
                )
                db.commit()
            self._publish_after_commit([ev_skill])
        messages.append(ChatMessage(role='user', content=sanitized_question))
        return await self._drive_loop(
            run_id=run_id,
            actor=actor,
            messages=messages,
            receipts=[],
            mw_chain=mw_chain,
            mw_state=mw_state,
            usage_totals={'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0, 'cached_prompt_tokens': 0},
            start_step=0,
        )

    async def approve_and_resume(
        self,
        run_id: str,
        approval_id: str,
        user_id: int,
        *,
        approve: bool,
        reason: str | None = None,
        budget: RunBudget | None = None,
    ) -> RunSnapshot:
        """Approve or reject a pending HITL preview with row-lock permission re-check."""
        if not approve:
            return self._reject_approval(run_id, approval_id, user_id, reason or '用户拒绝审批')

        events_to_publish: list[EventRecord] = []
        with self._session_factory() as db:
            current = _lock_access_user(db, user_id)
            if current is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')

            run = db.get(AgentRun, run_id)
            if run is None:
                raise AgentNotFoundError()
            if run.user_id != user_id:
                raise AgentPermissionError()

            approval = db.get(AgentApproval, approval_id)
            if approval is None or approval.run_id != run_id or approval.user_id != user_id:
                raise AgentNotFoundError('审批记录不存在', code='approval_not_found')

            if run.status != 'awaiting_approval' or approval.status != 'pending':
                raise ApprovalConflictError('审批已处理或运行状态已变更', code='approval_already_decided')

            preview = db.get(Preview, approval.preview_id) if approval.preview_id else None
            if preview is None or preview.user_id != user_id:
                return self._abort_approval_conflict(
                    db, run, approval, '预览不存在或归属异常', 'approval_preview_missing'
                )

            now = _utc_now_naive()
            if preview.used or preview.expires <= now:
                return self._abort_approval_conflict(
                    db, run, approval, '预览已执行或过期，请重新预览', 'approval_preview_expired'
                )

            query = Query.model_validate_json(preview.payload)
            source = db.get(Source, query.source_id)
            has_grant = current.admin or (source is not None and db.get(Grant, (current.id, source.id)) is not None)
            if (
                not current.active
                or source is None
                or not has_grant
                or preview.region != current.region
                or preview.source_version != source.version
            ):
                return self._abort_approval_conflict(
                    db, run, approval, '权限或数据版本已变化，请重新预览', 'approval_permission_changed'
                )

            claimed = db.execute(update(Preview).where(Preview.id == preview.id, Preview.used == False).values(used=True))
            if claimed.rowcount != 1:
                return self._abort_approval_conflict(
                    db, run, approval, '预览已被并发执行', 'approval_preview_already_used'
                )

            # Execute formal aggregate and record official query_history inside the same locked transaction.
            started = time.monotonic()
            fresh_user = {'id': current.id, 'region': current.region, 'admin': current.admin}
            value, count = metrics.aggregate(db, query, fresh_user)
            duration_ms = int((time.monotonic() - started) * 1000)
            history_row = History(
                user_id=current.id,
                preview_id=preview.id,
                source_id=source.id,
                source_name=source.name,
                source_version=source.version,
                definition_version=1,
                channel=query.channel,
                region=current.region,
                metric=query.metric,
                start_date=query.start_date,
                end_date=query.end_date,
                value=value,
                matched_count=count,
                duration_ms=duration_ms,
            )
            db.add(history_row)
            db.flush()

            approval.status = 'approved'
            approval.decision_reason = reason
            approval.decided_at = now
            run.status = 'running'
            run.updated_at = now

            fresh_actor = ActorScope.from_db(db, current.id)
            assert fresh_actor is not None

            exec_payload = {
                'history_id': history_row.id,
                'preview_id': preview.id,
                'source_id': source.id,
                'source_name': source.name,
                'metric': query.metric,
                'start_date': query.start_date.isoformat(),
                'end_date': query.end_date.isoformat(),
                'region_scope': current.region,
                'channel': query.channel,
                'value': format(value, '.2f'),
                'matched_count': count,
            }
            execution_id = f'exec_{secrets.token_hex(8)}'
            is_count_metric = query.metric == 'paid_orders'
            from .contracts import NumericFact

            exec_receipt = ToolReceipt(
                call_id=f'approval_{approval.id}',
                execution_id=execution_id,
                tool_name='execute_approved_preview',
                arguments=query.model_dump(mode='json'),
                ok=True,
                raw_data=exec_payload,
                display_text=json.dumps(exec_payload, ensure_ascii=False),
                facts=[
                    NumericFact(
                        label=f'{query.metric} ({query.start_date.isoformat()}..{query.end_date.isoformat()})',
                        value_str=str(count) if is_count_metric else format(value, '.2f'),
                        value_cents=None if is_count_metric else int((value * 100).to_integral_value()),
                        unit='count' if is_count_metric else 'CNY',
                        source_tool='execute_approved_preview',
                        execution_id=execution_id,
                    ),
                    NumericFact(
                        label=f'{query.metric}.matched_count',
                        value_str=str(count),
                        value_cents=None,
                        unit='count',
                        source_tool='execute_approved_preview',
                        execution_id=execution_id,
                    ),
                ],
                duration_ms=duration_ms,
            )

            checkpoint = json.loads(run.checkpoint_json or '{}')
            messages = [ChatMessage.model_validate(m) for m in checkpoint.get('messages', [])]
            receipts = [ToolReceipt.model_validate(r) for r in checkpoint.get('receipts', [])]
            usage_totals = checkpoint.get('usage_totals') or {
                'prompt_tokens': 0,
                'completion_tokens': 0,
                'total_tokens': 0,
                'cached_prompt_tokens': 0,
            }
            start_step = int(checkpoint.get('step', 0)) + 1
            receipts.append(exec_receipt)
            ok_index = sum(1 for r in receipts if r.ok)
            messages.append(
                ChatMessage(
                    role='system',
                    content=(
                        f'用户已批准预览 {preview.id}，服务端重检权限通过并完成执行，证据编号 [R{ok_index}]：'
                        f'{exec_receipt.display_text}'
                    ),
                )
            )
            pinned_goal = run.pinned_goal or run.question
            ev = self._emit_event(
                db,
                run_id,
                'approval_resolved',
                {'approval_id': approval.id, 'decision': 'approved', 'history_id': history_row.id, 'value': format(value, '.2f')},
            )
            events_to_publish.append(ev)
            db.commit()

        self._publish_after_commit(events_to_publish)

        mw_chain = self._middleware_factory()
        mw_state = MiddlewareState(
            run_id=run_id,
            actor=fresh_actor,
            pinned_goal=pinned_goal,
            budget=budget or RunBudget(),
            artifact_root=self._artifact_root,
            trace_sink=self._trace_sink,
            total_tokens=usage_totals['total_tokens'],
            tool_seq=len(receipts),
        )
        return await self._drive_loop(
            run_id=run_id,
            actor=fresh_actor,
            messages=messages,
            receipts=receipts,
            mw_chain=mw_chain,
            mw_state=mw_state,
            usage_totals=usage_totals,
            start_step=start_step,
        )

    def _reject_approval(self, run_id: str, approval_id: str, user_id: int, reason: str) -> RunSnapshot:
        with self._session_factory() as db:
            current = _lock_access_user(db, user_id)
            if current is None:
                raise AgentPermissionError('用户不存在或已停用', code='inactive_user')
            run = db.get(AgentRun, run_id)
            if run is None:
                raise AgentNotFoundError()
            if run.user_id != user_id:
                raise AgentPermissionError()
            approval = db.get(AgentApproval, approval_id)
            if approval is None or approval.run_id != run_id or approval.user_id != user_id:
                raise AgentNotFoundError('审批记录不存在', code='approval_not_found')
            if run.status != 'awaiting_approval' or approval.status != 'pending':
                raise ApprovalConflictError('审批已处理或运行状态已变更', code='approval_already_decided')
            now = _utc_now_naive()
            approval.status = 'rejected'
            approval.decision_reason = reason
            approval.decided_at = now
            run.status = 'cancelled'
            run.error_code = 'approval_rejected'
            run.updated_at = now
            ev = self._emit_event(
                db,
                run_id,
                'cancelled',
                {'approval_id': approval.id, 'decision': 'rejected', 'reason': reason},
            )
            db.commit()
            snapshot = self._build_snapshot(db, run)
        self._publish_after_commit([ev])
        return snapshot

    def _abort_approval_conflict(
        self,
        db: Session,
        run: AgentRun,
        approval: AgentApproval,
        message: str,
        code: str,
    ) -> RunSnapshot:
        now = _utc_now_naive()
        approval.status = 'rejected'
        approval.decision_reason = message
        approval.decided_at = now
        run.status = 'failed'
        run.error_code = code
        run.updated_at = now
        ev = self._emit_event(db, run.id, 'error', {'code': code, 'message': message, 'approval_id': approval.id})
        db.commit()
        self._publish_after_commit([ev])
        raise ApprovalConflictError(message, code=code)

    # ── Core State-Machine Loop ──────────────────────────────────────────────

    async def _drive_loop(
        self,
        *,
        run_id: str,
        actor: ActorScope,
        messages: list[ChatMessage],
        receipts: list[ToolReceipt],
        mw_chain: MiddlewareChain,
        mw_state: MiddlewareState,
        usage_totals: dict[str, int],
        start_step: int,
    ) -> RunSnapshot:
        tool_schemas = self._registry.openai_tool_schemas(actor)
        repair_round = 0
        final_answer: str | None = None
        last_verification: VerificationResult | None = None

        try:
            for step in range(start_step, mw_state.budget.max_steps + self._max_repair_rounds + 1):
                # Check cooperative cancellation before each step.
                with self._session_factory() as db:
                    run_row = db.get(AgentRun, run_id)
                    if run_row is None or run_row.status == 'cancelled':
                        return self._build_snapshot(db, run_row) if run_row else RunSnapshot(
                            id=run_id, user_id=actor.user_id, source_id=None, status='cancelled',
                            routing_mode='staged_router', question='', pinned_goal=None,
                            final_answer=None, verification=None, usage=usage_totals, error_code='cancelled',
                        )

                if step >= mw_state.budget.max_steps and repair_round == 0:
                    mw_state.force_final_answer = True
                    mw_state.strip_tools_for_next_call = True
                    mw_state.stop_reason = mw_state.stop_reason or 'max_steps_reached'
                    mw_state.pending_system_notes.append('已达到最大规划步数，请立即基于已有证据输出最终结论。')

                stage: LLMStage = (
                    'verifier_repair'
                    if repair_round > 0
                    else _select_stage(step, any(r.ok for r in receipts), mw_state.pinned_goal)
                )
                req_messages, req_tools = mw_chain.before_model(messages, tool_schemas, mw_state)
                if repair_round > 0:
                    req_tools = []

                llm_resp = await self._llm.complete(
                    req_messages,
                    stage=stage,
                    run_id=run_id,
                    tools=req_tools or None,
                    trace_sink=self._trace_sink,
                )
                mw_chain.after_model(llm_resp, mw_state)
                usage_totals['prompt_tokens'] += llm_resp.usage.prompt_tokens
                usage_totals['completion_tokens'] += llm_resp.usage.completion_tokens
                usage_totals['total_tokens'] += llm_resp.usage.total_tokens
                usage_totals['cached_prompt_tokens'] += llm_resp.usage.cached_prompt_tokens

                assistant_msg = llm_resp.message
                messages.append(assistant_msg)

                # Tool execution branch (only when tools were allowed in this turn).
                if assistant_msg.tool_calls and req_tools:
                    paused_snapshot = self._execute_tool_batch(
                        run_id=run_id,
                        actor=actor,
                        step=step,
                        tool_calls=assistant_msg.tool_calls,
                        messages=messages,
                        receipts=receipts,
                        mw_chain=mw_chain,
                        mw_state=mw_state,
                        usage_totals=usage_totals,
                    )
                    if paused_snapshot is not None:
                        return paused_snapshot
                    continue

                # Candidate final answer -> run deterministic verifier.
                candidate = (assistant_msg.content or '').strip()
                verification = self._verifier.verify(candidate, receipts)
                verification.repair_rounds_used = repair_round
                last_verification = verification

                with self._session_factory() as db:
                    ev = self._emit_event(
                        db,
                        run_id,
                        'verify',
                        {
                            'passed': verification.passed,
                            'repair_round': repair_round,
                            'issue_count': len(verification.issues),
                            'issues': [i.model_dump() for i in verification.issues],
                        },
                    )
                    db.commit()
                self._publish_after_commit([ev])

                if verification.passed:
                    final_answer = candidate
                    break

                if repair_round < self._max_repair_rounds:
                    repair_round += 1
                    messages.append(
                        ChatMessage(role='user', content=verification.build_repair_prompt(receipts))
                    )
                    continue

                # Exhausted 2 repair rounds -> attach explicit unverified warning and finalize.
                verification.unverified_warning = True
                final_answer = attach_unverified_warning(candidate, verification)
                break

            if final_answer is None:
                final_answer = '未能在步数限制内生成有效答复，请缩小查询范围后重试。'

            return self._complete_run(
                run_id=run_id,
                final_answer=final_answer,
                verification=last_verification,
                usage_totals=usage_totals,
                messages=messages,
                receipts=receipts,
                mw_state=mw_state,
            )
        except AgentRuntimeError as exc:
            return self._fail_run(run_id, error_code=exc.code, message=exc.message, usage_totals=usage_totals)
        except LLMError as exc:
            return self._fail_run(run_id, error_code=exc.code, message='模型服务调用失败，请稍后重试', usage_totals=usage_totals)
        except Exception:
            return self._fail_run(
                run_id,
                error_code='runtime_error',
                message='分析执行发生内部异常，已终止本次运行（不透出内部堆栈）',
                usage_totals=usage_totals,
            )

    def _execute_tool_batch(
        self,
        *,
        run_id: str,
        actor: ActorScope,
        step: int,
        tool_calls: list[Any],
        messages: list[ChatMessage],
        receipts: list[ToolReceipt],
        mw_chain: MiddlewareChain,
        mw_state: MiddlewareState,
        usage_totals: dict[str, int],
    ) -> RunSnapshot | None:
        events_to_publish: list[EventRecord] = []
        paused_snapshot: RunSnapshot | None = None

        with self._session_factory() as db:
            ctx = ToolContext(
                db=db,
                actor=actor,
                run_id=run_id,
                trace_sink=self._trace_sink,
                artifact_root=self._artifact_root,
            )
            for tc in tool_calls:
                ev_start = self._emit_event(
                    db,
                    run_id,
                    'tool_start',
                    {'step': step, 'call_id': tc.id, 'tool_name': tc.name, 'arguments': tc.arguments},
                )
                events_to_publish.append(ev_start)

                receipt = self._registry.execute(ctx, tc.id, tc.name, tc.arguments)
                receipts.append(receipt)
                projected_text = mw_chain.after_tool(receipt, mw_state)

                ref_tag = f'R{sum(1 for r in receipts if r.ok)}' if receipt.ok else None
                tool_msg_content = f'[{ref_tag}] {projected_text}' if ref_tag else projected_text
                messages.append(
                    ChatMessage(role='tool', tool_call_id=tc.id, name=tc.name, content=tool_msg_content)
                )

                res_payload: dict[str, Any] = {
                    'step': step,
                    'call_id': tc.id,
                    'execution_id': receipt.execution_id,
                    'tool_name': tc.name,
                    'ok': receipt.ok,
                    'error_code': receipt.error_code,
                    'ref': ref_tag,
                    'duration_ms': receipt.duration_ms,
                }
                if receipt.tool_name == 'run_sandbox_python' and receipt.ok and isinstance(receipt.raw_data, dict):
                    res_payload['sandbox_summary'] = {
                        'stdout': str(receipt.raw_data.get('stdout') or '')[:400],
                        'result': receipt.raw_data.get('result'),
                    }
                ev_res = self._emit_event(db, run_id, 'tool_result', res_payload)
                events_to_publish.append(ev_res)

                if receipt.ok and receipt.requires_approval and isinstance(receipt.raw_data, dict):
                    approval_id = f'appr_{secrets.token_hex(10)}'
                    approval = AgentApproval(
                        id=approval_id,
                        run_id=run_id,
                        user_id=actor.user_id,
                        preview_id=receipt.raw_data.get('preview_id'),
                        tool_name=receipt.tool_name,
                        request_payload=json.dumps(receipt.raw_data, ensure_ascii=False),
                        status='pending',
                    )
                    db.add(approval)
                    run = db.get(AgentRun, run_id)
                    assert run is not None
                    run.status = 'awaiting_approval'
                    run.usage_json = json.dumps(usage_totals, ensure_ascii=False)
                    run.checkpoint_json = json.dumps(
                        {
                            'step': step,
                            'messages': [m.model_dump() for m in messages],
                            'receipts': [r.model_dump() for r in receipts],
                            'usage_totals': usage_totals,
                        },
                        ensure_ascii=False,
                    )
                    run.updated_at = _utc_now_naive()
                    ev_appr = self._emit_event(
                        db,
                        run_id,
                        'approval_required',
                        {
                            'approval_id': approval_id,
                            'preview_id': approval.preview_id,
                            'tool_name': receipt.tool_name,
                            'preview': receipt.raw_data,
                        },
                    )
                    events_to_publish.append(ev_appr)
                    db.flush()
                    paused_snapshot = self._build_snapshot(db, run)
                    break

            db.commit()

        self._publish_after_commit(events_to_publish)
        return paused_snapshot

    def _complete_run(
        self,
        *,
        run_id: str,
        final_answer: str,
        verification: VerificationResult | None,
        usage_totals: dict[str, int],
        messages: list[ChatMessage],
        receipts: list[ToolReceipt],
        mw_state: MiddlewareState,
    ) -> RunSnapshot:
        with self._session_factory() as db:
            run = db.get(AgentRun, run_id)
            assert run is not None
            run.status = 'completed'
            run.final_answer = final_answer
            run.verification_json = verification.model_dump_json() if verification else None
            run.usage_json = json.dumps(
                {
                    **usage_totals,
                    'compaction_count': mw_state.compaction_count,
                    'externalized_artifacts': mw_state.externalized_artifacts,
                    'injection_signals': mw_state.injection_signals,
                    'stop_reason': mw_state.stop_reason,
                },
                ensure_ascii=False,
            )
            run.checkpoint_json = json.dumps(
                {
                    'messages': [m.model_dump() for m in messages],
                    'receipts': [r.model_dump() for r in receipts],
                    'usage_totals': usage_totals,
                },
                ensure_ascii=False,
            )
            run.updated_at = _utc_now_naive()
            ev = self._emit_event(
                db,
                run_id,
                'done',
                {
                    'status': 'completed',
                    'final_answer': final_answer,
                    'verified': verification.passed if verification else True,
                    'unverified_warning': verification.unverified_warning if verification else False,
                    'usage': usage_totals,
                },
            )
            db.commit()
            snapshot = self._build_snapshot(db, run)
        self._publish_after_commit([ev])
        return snapshot

    def _fail_run(
        self,
        run_id: str,
        *,
        error_code: str,
        message: str,
        usage_totals: dict[str, int],
    ) -> RunSnapshot:
        with self._session_factory() as db:
            run = db.get(AgentRun, run_id)
            assert run is not None
            run.status = 'failed'
            run.error_code = error_code
            run.usage_json = json.dumps(usage_totals, ensure_ascii=False)
            run.updated_at = _utc_now_naive()
            ev = self._emit_event(db, run_id, 'error', {'code': error_code, 'message': message})
            db.commit()
            snapshot = self._build_snapshot(db, run)
        self._publish_after_commit([ev])
        return snapshot
