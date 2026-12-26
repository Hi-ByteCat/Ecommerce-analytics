"""Lightweight Langfuse & JSONL TraceSink adapters for the Agent Harness.

Design constraints:
- Pure Harness layer: never imports FastAPI or Starlette.
- Non-blocking & fail-safe: tracing failures never abort or alter analytics runs.
- Secret-safe: redacts sensitive keys/tokens before emitting and never exposes secrets in repr().
- Graceful fallback: returns NullTraceSink or JsonlTraceSink when Langfuse env vars are absent.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .contracts import LLMStage, NullTraceSink, ToolReceipt, TraceSink

_SENSITIVE_KEY_RE = re.compile(
    r'(api[_-]?key|secret|password|passwd|token|authorization|cookie|dsn|database_url|private_key)',
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r'(Bearer\s+[A-Za-z0-9._\-~+/]+=*|sk-[A-Za-z0-9_\-]{6,}|sk-lf-[A-Za-z0-9_\-]{6,}|pk-lf-[A-Za-z0-9_\-]{6,}|postgres(?:ql)?://[^\s"\']+)',
    re.IGNORECASE,
)
_TERMINAL_EVENTS = frozenset({'done', 'error', 'cancelled'})


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_trace_data(value: Any, *, max_depth: int = 6, max_str_len: int = 1000) -> Any:
    """Recursively redact secrets/tokens and cap string length for safe trace export."""
    if max_depth <= 0:
        return '[TRUNCATED]'
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SENSITIVE_KEY_RE.search(key_str):
                cleaned[key_str] = '[REDACTED]'
            else:
                cleaned[key_str] = sanitize_trace_data(v, max_depth=max_depth - 1, max_str_len=max_str_len)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_trace_data(item, max_depth=max_depth - 1, max_str_len=max_str_len) for item in value[:50]]
    if isinstance(value, str):
        redacted = _SECRET_VALUE_RE.sub('[REDACTED]', value)
        if len(redacted) > max_str_len:
            return redacted[:max_str_len] + '…'
        return redacted
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitize_trace_data(str(value), max_depth=max_depth - 1, max_str_len=max_str_len)


class JsonlTraceSink:
    """Local append-only JSONL TraceSink fallback with secret redaction."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _write(self, record: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            safe = sanitize_trace_data(record)
            with self.path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(safe, ensure_ascii=False) + '\n')
        except OSError:
            return None

    def on_llm_start(self, run_id: str, stage: LLMStage, model: str, request_meta: dict[str, Any]) -> None:
        self._write({'ts': _utc_iso(), 'kind': 'llm_start', 'run_id': run_id, 'stage': stage, 'model': model, 'meta': request_meta})

    def on_llm_end(self, run_id: str, stage: LLMStage, model: str, response_meta: dict[str, Any]) -> None:
        self._write({'ts': _utc_iso(), 'kind': 'llm_end', 'run_id': run_id, 'stage': stage, 'model': model, 'meta': response_meta})

    def on_tool_start(self, run_id: str, execution_id: str, tool_name: str, arguments: dict[str, Any]) -> None:
        self._write({
            'ts': _utc_iso(),
            'kind': 'tool_start',
            'run_id': run_id,
            'execution_id': execution_id,
            'tool_name': tool_name,
            'arguments': arguments,
        })

    def on_tool_end(self, run_id: str, receipt: ToolReceipt) -> None:
        self._write({
            'ts': _utc_iso(),
            'kind': 'tool_end',
            'run_id': run_id,
            'execution_id': receipt.execution_id,
            'tool_name': receipt.tool_name,
            'ok': receipt.ok,
            'error_code': receipt.error_code,
            'duration_ms': receipt.duration_ms,
            'fact_count': len(receipt.facts),
        })

    def on_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self._write({'ts': _utc_iso(), 'kind': 'event', 'run_id': run_id, 'event_type': event_type, 'payload': payload})


@dataclass(frozen=True)
class LangfuseConfig:
    public_key: str
    secret_key: str = ''
    host: str = 'https://cloud.langfuse.com'
    batch_size: int = 10
    max_queue_size: int = 500
    timeout_seconds: float = 5.0
    enabled: bool = True

    def __repr__(self) -> str:
        return (
            f'LangfuseConfig(host={self.host!r}, public_key={self.public_key[:6]!r}..., '
            f'secret_key=[REDACTED], batch_size={self.batch_size}, enabled={self.enabled})'
        )

    @classmethod
    def from_env(cls) -> LangfuseConfig | None:
        enabled_flag = os.getenv('LANGFUSE_ENABLED', 'true').strip().lower()
        if enabled_flag in {'0', 'false', 'no', 'off'}:
            return None
        public_key = os.getenv('LANGFUSE_PUBLIC_KEY', '').strip()
        secret_key = os.getenv('LANGFUSE_SECRET_KEY', '').strip()
        if not public_key or not secret_key:
            return None
        host = os.getenv('LANGFUSE_HOST', 'https://cloud.langfuse.com').strip().rstrip('/')
        batch_size = max(1, int(os.getenv('LANGFUSE_BATCH_SIZE', '10')))
        timeout_seconds = max(0.5, float(os.getenv('LANGFUSE_TIMEOUT_SECONDS', '5.0')))
        return cls(
            public_key=public_key,
            secret_key=secret_key,
            host=host or 'https://cloud.langfuse.com',
            batch_size=batch_size,
            timeout_seconds=timeout_seconds,
            enabled=True,
        )


class LangfuseTraceSink:
    """Async/batched TraceSink targeting Langfuse's `/api/public/ingestion` endpoint.

    Maps Harness callbacks to Langfuse ingestion objects:
    - `run_started` / `done` -> `trace-create`
    - `on_llm_start` + `on_llm_end` -> `generation-create`
    - `on_tool_start` + `on_tool_end` -> `span-create`
    - `verify` / `done` -> `score-create` (`deterministic_verifier`, `zero_hallucination`)
    - governance/security events -> `event-create`
    """

    def __init__(
        self,
        config: LangfuseConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._buffer: deque[dict[str, Any]] = deque()
        self._pending_llm: dict[tuple[str, str], deque[dict[str, Any]]] = {}
        self._pending_tools: dict[tuple[str, str], dict[str, Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._flush_lock: asyncio.Lock | None = None
        self.sent_batches: int = 0
        self.sent_events: int = 0
        self.failed_batches: int = 0
        self.dropped_events: int = 0

    def _enqueue(self, item_type: str, body: dict[str, Any], *, flush_hint: bool = False) -> None:
        if not self.config.enabled:
            return
        if len(self._buffer) >= self.config.max_queue_size:
            self._buffer.popleft()
            self.dropped_events += 1
        self._buffer.append({
            'id': str(uuid.uuid4()),
            'type': item_type,
            'timestamp': _utc_iso(),
            'body': sanitize_trace_data(body),
        })
        if flush_hint or len(self._buffer) >= self.config.batch_size:
            self._schedule_background_flush()

    def _schedule_background_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.flush())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_llm_start(self, run_id: str, stage: LLMStage, model: str, request_meta: dict[str, Any]) -> None:
        key = (run_id, stage)
        self._pending_llm.setdefault(key, deque()).append({
            'id': str(uuid.uuid4()),
            'startTime': _utc_iso(),
            'model': model,
            'request_meta': dict(request_meta),
        })

    def on_llm_end(self, run_id: str, stage: LLMStage, model: str, response_meta: dict[str, Any]) -> None:
        key = (run_id, stage)
        started = self._pending_llm.get(key).popleft() if self._pending_llm.get(key) else None
        if key in self._pending_llm and not self._pending_llm[key]:
            self._pending_llm.pop(key, None)
        now = _utc_iso()
        body: dict[str, Any] = {
            'id': started['id'] if started else str(uuid.uuid4()),
            'traceId': run_id,
            'name': f'llm.{stage}',
            'model': model,
            'startTime': started['startTime'] if started else now,
            'endTime': now,
            'input': started['request_meta'] if started else {},
            'output': {
                'finish_reason': response_meta.get('finish_reason'),
                'used_fallback': response_meta.get('used_fallback', False),
                'latency_ms': response_meta.get('latency_ms', 0),
                'attempts': response_meta.get('attempts', 1),
            },
            'usage': {
                'input': int(response_meta.get('prompt_tokens') or 0),
                'output': int(response_meta.get('completion_tokens') or 0),
                'total': int(response_meta.get('total_tokens') or 0),
            },
        }
        self._enqueue('generation-create', body)

    def on_tool_start(self, run_id: str, execution_id: str, tool_name: str, arguments: dict[str, Any]) -> None:
        self._pending_tools[(run_id, execution_id)] = {
            'startTime': _utc_iso(),
            'tool_name': tool_name,
            'arguments': dict(arguments),
        }

    def on_tool_end(self, run_id: str, receipt: ToolReceipt) -> None:
        started = self._pending_tools.pop((run_id, receipt.execution_id), None)
        now = _utc_iso()
        body: dict[str, Any] = {
            'id': receipt.execution_id,
            'traceId': run_id,
            'name': f'tool.{receipt.tool_name}',
            'startTime': started['startTime'] if started else now,
            'endTime': now,
            'input': started['arguments'] if started else receipt.arguments,
            'output': {
                'ok': receipt.ok,
                'error_code': receipt.error_code,
                'duration_ms': receipt.duration_ms,
                'fact_count': len(receipt.facts),
                'requires_approval': receipt.requires_approval,
            },
            'level': 'DEFAULT' if receipt.ok else 'WARNING',
        }
        self._enqueue('span-create', body)

    def on_event(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        flush_now = event_type in _TERMINAL_EVENTS
        if event_type == 'run_started':
            self._enqueue(
                'trace-create',
                {
                    'id': run_id,
                    'name': 'ecommerce-analytics-agent',
                    'metadata': payload,
                    'tags': ['ecommerce-agent', str(payload.get('routing_mode') or 'staged_router')],
                },
            )
            return
        if event_type == 'verify':
            passed = bool(payload.get('passed'))
            self._enqueue(
                'score-create',
                {
                    'id': str(uuid.uuid4()),
                    'traceId': run_id,
                    'name': 'deterministic_verifier',
                    'value': 1.0 if passed else 0.0,
                    'comment': f"round={payload.get('repair_round', 0)}, issues={payload.get('issue_count', 0)}",
                },
            )
            return
        if event_type == 'done':
            verified = bool(payload.get('verified')) and not bool(payload.get('unverified_warning'))
            self._enqueue(
                'score-create',
                {
                    'id': str(uuid.uuid4()),
                    'traceId': run_id,
                    'name': 'zero_hallucination',
                    'value': 1.0 if verified else 0.0,
                    'comment': 'unverified_warning' if payload.get('unverified_warning') else 'verified',
                },
            )
            self._enqueue(
                'trace-create',
                {
                    'id': run_id,
                    'name': 'ecommerce-analytics-agent',
                    'output': {
                        'status': payload.get('status', 'completed'),
                        'verified': bool(payload.get('verified')),
                        'unverified_warning': bool(payload.get('unverified_warning')),
                        'usage': payload.get('usage') or {},
                    },
                },
                flush_hint=True,
            )
            return

        self._enqueue(
            'event-create',
            {
                'id': str(uuid.uuid4()),
                'traceId': run_id,
                'name': f'agent.{event_type}',
                'level': 'ERROR' if event_type == 'error' else 'WARNING' if event_type in {'security_signal', 'loop_break', 'loop_warning'} else 'DEFAULT',
                'metadata': payload,
            },
            flush_hint=flush_now,
        )

    async def flush(self) -> int:
        """Flush buffered ingestion items to Langfuse. Never raises into caller."""
        if not self._buffer or not self.config.enabled:
            return 0
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        total_sent = 0
        async with self._flush_lock:
            while self._buffer:
                batch: list[dict[str, Any]] = []
                while self._buffer and len(batch) < self.config.batch_size:
                    batch.append(self._buffer.popleft())
                ok = await self._post_batch(batch)
                if ok:
                    self.sent_batches += 1
                    self.sent_events += len(batch)
                    total_sent += len(batch)
                else:
                    self.failed_batches += 1
        return total_sent

    async def _post_batch(self, batch: list[dict[str, Any]]) -> bool:
        url = f'{self.config.host}/api/public/ingestion'
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.timeout_seconds),
                transport=self._transport,
            ) as client:
                resp = await client.post(
                    url,
                    auth=(self.config.public_key, self.config.secret_key),
                    json={'batch': batch},
                    headers={'Content-Type': 'application/json'},
                )
            return 200 <= resp.status_code < 300
        except Exception:
            return False

    async def aclose(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        await self.flush()


def build_trace_sink_from_env(
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TraceSink:
    """Resolve TraceSink from environment variables with safe fallback.

    Precedence:
    1. `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` (unless `LANGFUSE_ENABLED=false`) -> `LangfuseTraceSink`
    2. `AGENT_TRACE_JSONL_PATH` -> `JsonlTraceSink`
    3. Default -> `NullTraceSink`
    """
    cfg = LangfuseConfig.from_env()
    if cfg is not None:
        return LangfuseTraceSink(cfg, transport=transport)
    jsonl_path = os.getenv('AGENT_TRACE_JSONL_PATH', '').strip()
    if jsonl_path:
        return JsonlTraceSink(jsonl_path)
    return NullTraceSink()
