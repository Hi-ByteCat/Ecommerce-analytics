"""Thin FastAPI App-layer routes for the Agent Harness.

All business orchestration, middleware, verification, and HITL transaction checks live in
``app/agent/`` (pure Harness layer). This module only handles HTTP/SSE transport, auth
injection, background task tracking, and domain-error -> HTTP status mapping.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query as QueryParam
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.agent import (
    AgentNotFoundError,
    AgentPermissionError,
    AgentRuntimeError,
    AnalyticsAgentClient,
    ApprovalConflictError,
    DeepSeekConfig,
    LLMPermanentError,
    PatchedDeepSeekClient,
    RoutingMode,
    RunBudget,
    RunSnapshot,
    StreamBridge,
    TraceSink,
    build_trace_sink_from_env,
)


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    question: str = Field(..., min_length=1, max_length=2000)
    source_id: int | None = Field(default=None, ge=1)
    routing_mode: RoutingMode = 'staged_router'
    thread_id: str | None = Field(default=None, min_length=1, max_length=64)
    max_steps: int = Field(default=8, ge=1, le=20)
    max_total_tokens: int = Field(default=24000, ge=500, le=200000)


class ApprovalDecisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    approval_id: str | None = Field(default=None, min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=500)


def _snapshot_to_dict(snap: RunSnapshot) -> dict[str, Any]:
    return {
        'id': snap.id,
        'thread_id': snap.thread_id,
        'user_id': snap.user_id,
        'source_id': snap.source_id,
        'status': snap.status,
        'routing_mode': snap.routing_mode,
        'question': snap.question,
        'pinned_goal': snap.pinned_goal,
        'final_answer': snap.final_answer,
        'verification': snap.verification,
        'usage': snap.usage,
        'error_code': snap.error_code,
        'pending_approval': snap.pending_approval,
        'created_at': snap.created_at,
    }


def _raise_http(exc: AgentRuntimeError) -> None:
    raise HTTPException(status_code=exc.status_code, detail={'code': exc.code, 'message': exc.message}) from exc


_shared_bridge = StreamBridge()
_shared_trace_sink: TraceSink | None = None
_client_override: AnalyticsAgentClient | None = None
_active_tasks: set[asyncio.Task[Any]] = set()


def _get_trace_sink() -> TraceSink:
    global _shared_trace_sink
    if _shared_trace_sink is None:
        _shared_trace_sink = build_trace_sink_from_env()
    return _shared_trace_sink


def set_agent_client_override(client: AnalyticsAgentClient | None) -> None:
    """Test hook to inject a mock-LLM AnalyticsAgentClient without monkeypatching FastAPI routes."""
    global _client_override
    _client_override = client


def _resolve_client(session_factory: Callable[[], Session], routing_mode: RoutingMode = 'staged_router') -> AnalyticsAgentClient:
    if _client_override is not None:
        return _client_override
    try:
        cfg = DeepSeekConfig.from_env(routing_mode=routing_mode)
    except LLMPermanentError as exc:
        raise HTTPException(status_code=503, detail={'code': exc.code, 'message': '模型未配置，请先在服务端设置 DEEPSEEK_API_KEY'}) from exc
    sink = _get_trace_sink()
    return AnalyticsAgentClient(
        session_factory,
        PatchedDeepSeekClient(cfg, trace_sink=sink),
        stream_bridge=_shared_bridge,
        trace_sink=sink,
    )


def create_agent_router(
    session_factory: Callable[[], Session],
    require_user: Callable[..., dict[str, Any]],
) -> APIRouter:
    router = APIRouter(prefix='/api/agent', tags=['agent'])

    @router.post('/runs', status_code=201)
    async def create_run(body: CreateRunRequest, user=Depends(require_user)):
        client = _resolve_client(session_factory, routing_mode=body.routing_mode)
        budget = RunBudget(max_steps=body.max_steps, max_total_tokens=body.max_total_tokens)
        try:
            snap = client.create_run(
                user['id'],
                body.question,
                source_id=body.source_id,
                routing_mode=body.routing_mode,
                thread_id=body.thread_id,
            )
        except AgentRuntimeError as exc:
            _raise_http(exc)

        task = asyncio.create_task(client.execute_run(snap.id, user['id'], budget=budget))
        _active_tasks.add(task)
        task.add_done_callback(_active_tasks.discard)
        return _snapshot_to_dict(snap)

    @router.get('/runs')
    def list_runs(
        limit: int = QueryParam(default=15, ge=1, le=50),
        user=Depends(require_user),
    ):
        client = _client_override or AnalyticsAgentClient(session_factory, _UnavailableLLM(), stream_bridge=_shared_bridge)
        try:
            runs = client.list_runs(user['id'], limit=limit)
            return {'items': [_snapshot_to_dict(r) for r in runs]}
        except AgentRuntimeError as exc:
            _raise_http(exc)

    @router.get('/runs/{run_id}')
    def get_run(run_id: str, user=Depends(require_user)):
        client = _client_override or AnalyticsAgentClient(session_factory, _UnavailableLLM(), stream_bridge=_shared_bridge)
        try:
            return _snapshot_to_dict(client.get_run(run_id, user['id']))
        except AgentRuntimeError as exc:
            _raise_http(exc)

    @router.get('/runs/{run_id}/events')
    def get_run_events(
        run_id: str,
        after_seq: int = QueryParam(default=0, ge=0),
        user=Depends(require_user),
    ):
        client = _client_override or AnalyticsAgentClient(session_factory, _UnavailableLLM(), stream_bridge=_shared_bridge)
        try:
            events = client.get_events(run_id, user['id'], after_seq=after_seq)
        except AgentRuntimeError as exc:
            _raise_http(exc)
        return {
            'run_id': run_id,
            'items': [
                {
                    'seq': ev.seq,
                    'event_type': ev.event_type,
                    'payload': ev.payload,
                    'created_at': ev.created_at,
                }
                for ev in events
            ],
        }

    @router.get('/runs/{run_id}/stream')
    async def stream_run_events(
        run_id: str,
        after_seq: int = QueryParam(default=0, ge=0),
        user=Depends(require_user),
    ):
        client = _client_override or AnalyticsAgentClient(session_factory, _UnavailableLLM(), stream_bridge=_shared_bridge)
        # Validate access eagerly before starting the SSE response stream.
        try:
            client.get_run(run_id, user['id'])
        except AgentRuntimeError as exc:
            _raise_http(exc)

        async def sse_generator():
            async for ev in client.stream_events(run_id, user['id'], after_seq=after_seq):
                data = json.dumps(
                    {
                        'run_id': ev.run_id,
                        'seq': ev.seq,
                        'event_type': ev.event_type,
                        'payload': ev.payload,
                        'created_at': ev.created_at,
                    },
                    ensure_ascii=False,
                )
                yield f'id: {ev.seq}\nevent: {ev.event_type}\ndata: {data}\n\n'

        return StreamingResponse(
            sse_generator(),
            media_type='text/event-stream',
            headers={
                'Cache-Control': 'no-cache',
                'Connection': 'keep-alive',
                'X-Accel-Buffering': 'no',
            },
        )

    @router.post('/runs/{run_id}/approve')
    async def approve_run(run_id: str, body: ApprovalDecisionRequest | None = None, user=Depends(require_user)):
        req = body or ApprovalDecisionRequest()
        client = _resolve_client(session_factory)
        approval_id = req.approval_id
        if not approval_id:
            try:
                snap = client.get_run(run_id, user['id'])
            except AgentRuntimeError as exc:
                _raise_http(exc)
            if not snap.pending_approval:
                raise HTTPException(status_code=409, detail={'code': 'no_pending_approval', 'message': '当前运行没有待审批的预览'})
            approval_id = snap.pending_approval['id']
        try:
            resumed = await client.approve(run_id, approval_id, user['id'], approve=True, reason=req.reason)
            return _snapshot_to_dict(resumed)
        except ApprovalConflictError as exc:
            _raise_http(exc)
        except AgentRuntimeError as exc:
            _raise_http(exc)

    @router.post('/runs/{run_id}/reject')
    async def reject_run(run_id: str, body: ApprovalDecisionRequest | None = None, user=Depends(require_user)):
        req = body or ApprovalDecisionRequest()
        client = _client_override or AnalyticsAgentClient(session_factory, _UnavailableLLM(), stream_bridge=_shared_bridge)
        approval_id = req.approval_id
        if not approval_id:
            try:
                snap = client.get_run(run_id, user['id'])
            except AgentRuntimeError as exc:
                _raise_http(exc)
            if not snap.pending_approval:
                raise HTTPException(status_code=409, detail={'code': 'no_pending_approval', 'message': '当前运行没有待审批的预览'})
            approval_id = snap.pending_approval['id']
        try:
            cancelled = await client.approve(run_id, approval_id, user['id'], approve=False, reason=req.reason)
            return _snapshot_to_dict(cancelled)
        except AgentRuntimeError as exc:
            _raise_http(exc)

    @router.post('/runs/{run_id}/cancel')
    def cancel_run(run_id: str, user=Depends(require_user)):
        client = _client_override or AnalyticsAgentClient(session_factory, _UnavailableLLM(), stream_bridge=_shared_bridge)
        try:
            return _snapshot_to_dict(client.cancel(run_id, user['id']))
        except AgentRuntimeError as exc:
            _raise_http(exc)

    return router


class _UnavailableLLM:
    """Placeholder completer used only by read-only GET/reject/cancel endpoints."""

    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise AgentRuntimeError('LLM not initialized for read-only route', status_code=503, code='llm_unavailable')
