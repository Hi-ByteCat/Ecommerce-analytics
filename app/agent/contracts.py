"""Pure data contracts, server-enforced actor scope, and observability callbacks.

This module belongs to the Agent Harness layer and must never import FastAPI or Starlette.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Grant, Source, User

RoutingMode = Literal['chat_only', 'reasoner_only', 'staged_router']
LLMStage = Literal[
    'extract',
    'simple_tool',
    'summarize',
    'complex_plan',
    'root_cause_synthesis',
    'verifier_repair',
]
FactUnit = Literal['CNY', 'count', 'percent']


@dataclass(frozen=True)
class ActorScope:
    """Server-owned authorization scope injected into every agent tool call.

    Never construct this from LLM tool arguments or untrusted client body fields.
    """

    user_id: int
    region: str | None
    admin: bool
    allowed_source_ids: frozenset[int] = field(default_factory=frozenset)

    def can_access_source(self, source_id: int) -> bool:
        return self.admin or source_id in self.allowed_source_ids

    def to_user_dict(self) -> dict[str, Any]:
        return {'id': self.user_id, 'region': self.region, 'admin': self.admin}

    @classmethod
    def from_db(cls, db: Session, user_id: int) -> ActorScope | None:
        user = db.get(User, user_id)
        if user is None or not user.active:
            return None
        if user.admin:
            source_ids = frozenset(db.scalars(select(Source.id)).all())
        else:
            source_ids = frozenset(db.scalars(select(Grant.source_id).where(Grant.user_id == user.id)).all())
        return cls(
            user_id=user.id,
            region=user.region,
            admin=user.admin,
            allowed_source_ids=source_ids,
        )


class ToolCall(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra='forbid')

    role: Literal['system', 'user', 'assistant', 'tool']
    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


class LLMUsage(BaseModel):
    model_config = ConfigDict(extra='forbid')

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_prompt_tokens: int = 0


class LLMResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    model: str
    stage: LLMStage
    message: ChatMessage
    finish_reason: str | None = None
    usage: LLMUsage = Field(default_factory=LLMUsage)
    latency_ms: int = 0
    attempts: int = 1
    used_fallback: bool = False


class NumericFact(BaseModel):
    """Exact numerical fact recorded from a deterministic tool execution."""

    model_config = ConfigDict(extra='forbid')

    label: str
    value_str: str
    value_cents: int | None = None
    unit: FactUnit
    source_tool: str
    execution_id: str


class ToolReceipt(BaseModel):
    """Immutable record of one tool call, keeping raw data separate from model projection."""

    model_config = ConfigDict(extra='forbid')

    call_id: str
    execution_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    ok: bool
    error_code: str | None = None
    raw_data: dict[str, Any] | list[Any] | None = None
    display_text: str = ''
    facts: list[NumericFact] = Field(default_factory=list)
    duration_ms: int = 0
    requires_approval: bool = False


class RunBudget(BaseModel):
    model_config = ConfigDict(extra='forbid')

    max_steps: int = Field(default=8, ge=1, le=32)
    max_total_tokens: int = Field(default=24000, ge=500, le=500000)
    warn_ratio: float = Field(default=0.8, gt=0.0, lt=1.0)
    timeout_seconds: float = Field(default=90.0, gt=0.0, le=600.0)


@runtime_checkable
class TraceSink(Protocol):
    """Thin observability callback protocol ready for Langfuse or structured logging."""

    def on_llm_start(self, run_id: str, stage: LLMStage, model: str, request_meta: dict[str, Any]) -> None: ...

    def on_llm_end(self, run_id: str, stage: LLMStage, model: str, response_meta: dict[str, Any]) -> None: ...

    def on_tool_start(self, run_id: str, execution_id: str, tool_name: str, arguments: dict[str, Any]) -> None: ...

    def on_tool_end(self, run_id: str, receipt: ToolReceipt) -> None: ...

    def on_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None: ...


class NullTraceSink:
    """Default no-op TraceSink."""

    def on_llm_start(self, run_id: str, stage: LLMStage, model: str, request_meta: dict[str, Any]) -> None:
        return None

    def on_llm_end(self, run_id: str, stage: LLMStage, model: str, response_meta: dict[str, Any]) -> None:
        return None

    def on_tool_start(self, run_id: str, execution_id: str, tool_name: str, arguments: dict[str, Any]) -> None:
        return None

    def on_tool_end(self, run_id: str, receipt: ToolReceipt) -> None:
        return None

    def on_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        return None


class InMemoryTraceSink:
    """Captures structured spans in memory for tests, local debugging, and offline evals."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def on_llm_start(self, run_id: str, stage: LLMStage, model: str, request_meta: dict[str, Any]) -> None:
        self.records.append({
            'kind': 'llm_start',
            'run_id': run_id,
            'stage': stage,
            'model': model,
            'meta': dict(request_meta),
        })

    def on_llm_end(self, run_id: str, stage: LLMStage, model: str, response_meta: dict[str, Any]) -> None:
        self.records.append({
            'kind': 'llm_end',
            'run_id': run_id,
            'stage': stage,
            'model': model,
            'meta': dict(response_meta),
        })

    def on_tool_start(self, run_id: str, execution_id: str, tool_name: str, arguments: dict[str, Any]) -> None:
        self.records.append({
            'kind': 'tool_start',
            'run_id': run_id,
            'execution_id': execution_id,
            'tool_name': tool_name,
            'arguments': dict(arguments),
        })

    def on_tool_end(self, run_id: str, receipt: ToolReceipt) -> None:
        self.records.append({
            'kind': 'tool_end',
            'run_id': run_id,
            'execution_id': receipt.execution_id,
            'tool_name': receipt.tool_name,
            'ok': receipt.ok,
            'error_code': receipt.error_code,
            'duration_ms': receipt.duration_ms,
        })

    def on_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self.records.append({
            'kind': 'event',
            'run_id': run_id,
            'event_type': event_type,
            'payload': dict(payload),
        })


@dataclass
class ToolContext:
    db: Session
    actor: ActorScope
    run_id: str
    trace_sink: TraceSink = field(default_factory=NullTraceSink)
    artifact_root: Path = field(default_factory=lambda: Path('artifacts/agent_runs'))
