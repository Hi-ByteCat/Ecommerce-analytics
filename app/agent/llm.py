"""DeepSeek OpenAI-compatible adapter with reasoning replay, stage routing, and single-layer retry.

Adapted from DeerFlow 2.0's PatchedChatDeepSeek & model factory wire rules:
- Preserves and replays ``reasoning_content`` across multi-turn tool-call conversations.
- Supplies empty string content/reasoning placeholders required by DeepSeek tool history.
- Guards against empty ``choices`` responses before indexing.
- Applies single-layer retry with timeout only on transient failures (429/5xx/timeout/network).
- Emits thin TraceSink callbacks ready for Langfuse integration.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from .contracts import (
    ChatMessage,
    LLMResponse,
    LLMStage,
    LLMUsage,
    NullTraceSink,
    RoutingMode,
    ToolCall,
    TraceSink,
)

FAST_STAGES: frozenset[LLMStage] = frozenset({'extract', 'simple_tool', 'summarize'})
REASONING_STAGES: frozenset[LLMStage] = frozenset({'complex_plan', 'root_cause_synthesis', 'verifier_repair'})
TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})


class LLMError(RuntimeError):
    def __init__(self, message: str, *, code: str = 'llm_error', status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class LLMTransientError(LLMError):
    def __init__(
        self,
        message: str,
        *,
        code: str = 'llm_transient_error',
        status_code: int | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message, code=code, status_code=status_code)
        self.retry_after = retry_after


class LLMPermanentError(LLMError):
    pass


class EmptyModelResponseError(LLMTransientError):
    def __init__(self, message: str = 'Provider returned an empty choices list'):
        super().__init__(message, code='empty_model_response')


class FIFORateLimiter:
    """Strict FIFO concurrency & RPM admission limiter with shared HTTP 429 cooldown.

    Guarantees arrival-order admission (no overtaking) and ensures shorter 429 hints
    never shorten an active cooldown window.
    """

    def __init__(
        self,
        *,
        max_concurrency: int = 4,
        requests_per_minute: int | None = None,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError('max_concurrency must be >= 1')
        if requests_per_minute is not None and requests_per_minute < 1:
            raise ValueError('requests_per_minute must be >= 1')
        self.max_concurrency = max_concurrency
        self.requests_per_minute = requests_per_minute
        self._lock = asyncio.Lock()
        self._waiters: deque[asyncio.Event] = deque()
        self._in_flight = 0
        self._request_times: deque[float] = deque()
        self._cooldown_until = 0.0
        self.cooldown_extensions = 0

    def extend_cooldown(self, delay_seconds: float) -> float:
        now = time.monotonic()
        target = now + max(0.0, delay_seconds)
        if target > self._cooldown_until:
            self._cooldown_until = target
            self.cooldown_extensions += 1
        return max(0.0, self._cooldown_until - now)

    def _wake_head(self) -> None:
        if self._waiters:
            self._waiters[0].set()

    async def acquire(self) -> None:
        my_event = asyncio.Event()
        async with self._lock:
            self._waiters.append(my_event)
            if self._waiters[0] is my_event:
                my_event.set()

        try:
            while True:
                await my_event.wait()
                wait_delay = 0.0
                async with self._lock:
                    if not self._waiters or self._waiters[0] is not my_event:
                        my_event.clear()
                        continue

                    now = time.monotonic()
                    if self.requests_per_minute is not None:
                        cutoff = now - 60.0
                        while self._request_times and self._request_times[0] <= cutoff:
                            self._request_times.popleft()

                    if self._in_flight >= self.max_concurrency:
                        my_event.clear()
                        continue

                    if now < self._cooldown_until:
                        wait_delay = self._cooldown_until - now
                    elif self.requests_per_minute is not None and len(self._request_times) >= self.requests_per_minute:
                        wait_delay = max(0.0, self._request_times[0] + 60.0 - now)
                    else:
                        self._waiters.popleft()
                        self._in_flight += 1
                        if self.requests_per_minute is not None:
                            self._request_times.append(now)
                        self._wake_head()
                        return

                if wait_delay > 0:
                    await asyncio.sleep(wait_delay)
        except BaseException:
            async with self._lock:
                try:
                    self._waiters.remove(my_event)
                except ValueError:
                    pass
                self._wake_head()
            raise

    async def release(self) -> None:
        async with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            self._wake_head()

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        await self.acquire()
        try:
            yield
        finally:
            await self.release()


@dataclass(frozen=True)
class DeepSeekConfig:
    api_key: str
    api_base: str = 'https://api.deepseek.com'
    chat_model: str = 'deepseek-chat'
    reasoner_model: str = 'deepseek-reasoner'
    routing_mode: RoutingMode = 'staged_router'
    timeout_seconds: float = 60.0
    max_retries: int = 2
    retry_base_delay: float = 0.5
    max_retry_delay: float = 10.0
    enable_fallback: bool = True

    @classmethod
    def from_env(cls, *, routing_mode: RoutingMode | None = None) -> DeepSeekConfig:
        api_key = os.environ.get('DEEPSEEK_API_KEY', '').strip()
        if not api_key:
            raise LLMPermanentError('DEEPSEEK_API_KEY is not configured', code='missing_api_key')
        mode = routing_mode or os.environ.get('AGENT_ROUTING_MODE', 'staged_router')
        if mode not in ('chat_only', 'reasoner_only', 'staged_router'):
            raise ValueError(f'Unsupported routing_mode: {mode}')
        return cls(
            api_key=api_key,
            api_base=os.environ.get('DEEPSEEK_API_BASE', 'https://api.deepseek.com').rstrip('/'),
            chat_model=os.environ.get('DEEPSEEK_CHAT_MODEL', 'deepseek-chat'),
            reasoner_model=os.environ.get('DEEPSEEK_REASONER_MODEL', 'deepseek-reasoner'),
            routing_mode=mode,  # type: ignore[arg-type]
            timeout_seconds=float(os.environ.get('AGENT_LLM_TIMEOUT_SECONDS', '60.0')),
            max_retries=int(os.environ.get('AGENT_LLM_MAX_RETRIES', '2')),
        )


def select_model(stage: LLMStage, config: DeepSeekConfig) -> str:
    if config.routing_mode == 'chat_only':
        return config.chat_model
    if config.routing_mode == 'reasoner_only':
        return config.reasoner_model
    if stage in REASONING_STAGES:
        return config.reasoner_model
    return config.chat_model


def build_request_messages(messages: Sequence[ChatMessage], *, preserve_reasoning: bool) -> list[dict[str, Any]]:
    """Serialize internal messages to DeepSeek's wire format with reasoning_content replay."""
    serialized: list[dict[str, Any]] = []
    for msg in messages:
        entry: dict[str, Any] = {'role': msg.role}
        if msg.role == 'assistant':
            has_tools = bool(msg.tool_calls)
            if has_tools:
                entry['content'] = '' if msg.content is None else msg.content
                entry['tool_calls'] = [
                    {
                        'id': tc.id,
                        'type': 'function',
                        'function': {
                            'name': tc.name,
                            'arguments': json.dumps(tc.arguments, ensure_ascii=False, separators=(',', ':')),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            else:
                entry['content'] = '' if msg.content is None else msg.content

            if msg.reasoning_content is not None:
                entry['reasoning_content'] = msg.reasoning_content
            elif preserve_reasoning and has_tools:
                # DeepSeek thinking mode requires reasoning_content on historical tool-call turns.
                entry['reasoning_content'] = ''
        elif msg.role == 'tool':
            entry['content'] = '' if msg.content is None else msg.content
            if msg.tool_call_id:
                entry['tool_call_id'] = msg.tool_call_id
            if msg.name:
                entry['name'] = msg.name
        else:
            entry['content'] = '' if msg.content is None else msg.content
        serialized.append(entry)
    return serialized


def _parse_retry_after(header_value: str | None, max_delay: float) -> float | None:
    if not header_value:
        return None
    try:
        delay = float(header_value.strip())
    except ValueError:
        return None
    if delay < 0:
        return 0.0
    return min(delay, max_delay)


def _extract_usage(raw_usage: Any) -> LLMUsage:
    if not isinstance(raw_usage, dict):
        return LLMUsage()
    prompt_tokens = int(raw_usage.get('prompt_tokens') or 0)
    completion_tokens = int(raw_usage.get('completion_tokens') or 0)
    total_tokens = int(raw_usage.get('total_tokens') or (prompt_tokens + completion_tokens))
    cached = 0
    details = raw_usage.get('prompt_tokens_details')
    if isinstance(details, dict) and details.get('cached_tokens') is not None:
        cached = int(details['cached_tokens'])
    elif raw_usage.get('prompt_cache_hit_tokens') is not None:
        cached = int(raw_usage['prompt_cache_hit_tokens'])
    return LLMUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached_prompt_tokens=max(0, cached),
    )


def _parse_tool_calls(raw_calls: Any) -> list[ToolCall]:
    if not isinstance(raw_calls, list):
        return []
    parsed: list[ToolCall] = []
    for index, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get('function') or {}
        name = fn.get('name')
        if not isinstance(name, str) or not name.strip():
            continue
        call_id = item.get('id')
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = f'call_{index}'
        raw_args = fn.get('arguments')
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                decoded = json.loads(raw_args)
                args = decoded if isinstance(decoded, dict) else {'_raw': decoded}
            except json.JSONDecodeError:
                args = {'_invalid_json': raw_args}
        else:
            args = {}
        parsed.append(ToolCall(id=call_id, name=name, arguments=args))
    return parsed


def _parse_completion_payload(
    data: dict[str, Any],
    *,
    requested_model: str,
    stage: LLMStage,
    latency_ms: int,
    attempts: int,
    used_fallback: bool,
) -> LLMResponse:
    choices = data.get('choices')
    if not isinstance(choices, list) or not choices:
        raise EmptyModelResponseError()
    first = choices[0] or {}
    raw_msg = first.get('message') or {}
    tool_calls = _parse_tool_calls(raw_msg.get('tool_calls'))
    reasoning = raw_msg.get('reasoning_content')
    if reasoning is not None and not isinstance(reasoning, str):
        reasoning = str(reasoning)
    content = raw_msg.get('content')
    if content is not None and not isinstance(content, str):
        content = str(content)
    message = ChatMessage(
        role='assistant',
        content=content,
        reasoning_content=reasoning,
        tool_calls=tool_calls,
    )
    return LLMResponse(
        model=str(data.get('model') or requested_model),
        stage=stage,
        message=message,
        finish_reason=first.get('finish_reason'),
        usage=_extract_usage(data.get('usage')),
        latency_ms=latency_ms,
        attempts=attempts,
        used_fallback=used_fallback,
    )


class PatchedDeepSeekClient:
    """Async DeepSeek client with single-layer retry, timeout, reasoning replay, and TraceSink."""

    def __init__(
        self,
        config: DeepSeekConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        trace_sink: TraceSink | None = None,
        rate_limiter: FIFORateLimiter | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._trace_sink: TraceSink = trace_sink or NullTraceSink()
        self._rate_limiter = rate_limiter

    def _endpoint_url(self) -> str:
        base = self.config.api_base.rstrip('/')
        if base.endswith('/chat/completions'):
            return base
        return f'{base}/chat/completions'

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        stage: LLMStage,
        run_id: str = '',
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        trace_sink: TraceSink | None = None,
    ) -> LLMResponse:
        sink = trace_sink or self._trace_sink
        primary_model = select_model(stage, self.config)
        try:
            return await self._call_with_retry(
                model=primary_model,
                stage=stage,
                run_id=run_id,
                messages=messages,
                tools=tools,
                temperature=temperature,
                max_tokens=max_tokens,
                sink=sink,
                used_fallback=False,
            )
        except LLMTransientError:
            if (
                self.config.enable_fallback
                and primary_model == self.config.reasoner_model
                and self.config.chat_model != primary_model
            ):
                sink.on_event(
                    run_id,
                    'llm_fallback',
                    {'stage': stage, 'from_model': primary_model, 'to_model': self.config.chat_model},
                )
                return await self._call_with_retry(
                    model=self.config.chat_model,
                    stage=stage,
                    run_id=run_id,
                    messages=messages,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    sink=sink,
                    used_fallback=True,
                )
            raise

    async def _call_with_retry(
        self,
        *,
        model: str,
        stage: LLMStage,
        run_id: str,
        messages: Sequence[ChatMessage],
        tools: Sequence[dict[str, Any]] | None,
        temperature: float | None,
        max_tokens: int | None,
        sink: TraceSink,
        used_fallback: bool,
    ) -> LLMResponse:
        preserve_reasoning = model == self.config.reasoner_model
        payload: dict[str, Any] = {
            'model': model,
            'messages': build_request_messages(messages, preserve_reasoning=preserve_reasoning),
        }
        if tools:
            payload['tools'] = list(tools)
            payload['tool_choice'] = 'auto'
        if max_tokens is not None:
            payload['max_tokens'] = max_tokens
        # DeepSeek reasoner ignores/rejects temperature in some versions; only send for non-reasoner.
        if temperature is not None and not preserve_reasoning:
            payload['temperature'] = temperature

        sink.on_llm_start(
            run_id,
            stage,
            model,
            {
                'message_count': len(messages),
                'tool_count': len(tools) if tools else 0,
                'used_fallback': used_fallback,
            },
        )

        started = time.monotonic()
        max_attempts = max(1, self.config.max_retries + 1)
        last_error: LLMError | None = None

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.timeout_seconds),
            transport=self._transport,
        ) as client:
            for attempt in range(1, max_attempts + 1):
                try:
                    if self._rate_limiter is not None:
                        async with self._rate_limiter.slot():
                            resp = await client.post(
                                self._endpoint_url(),
                                headers={
                                    'Authorization': f'Bearer {self.config.api_key}',
                                    'Content-Type': 'application/json',
                                },
                                json=payload,
                            )
                    else:
                        resp = await client.post(
                            self._endpoint_url(),
                            headers={
                                'Authorization': f'Bearer {self.config.api_key}',
                                'Content-Type': 'application/json',
                            },
                            json=payload,
                        )
                    if resp.status_code in TRANSIENT_STATUS_CODES:
                        retry_after = _parse_retry_after(
                            resp.headers.get('Retry-After'),
                            self.config.max_retry_delay,
                        )
                        if resp.status_code == 429 and self._rate_limiter is not None:
                            cooldown = (
                                retry_after
                                if retry_after is not None
                                else min(self.config.retry_base_delay * (2 ** (attempt - 1)), self.config.max_retry_delay)
                            )
                            self._rate_limiter.extend_cooldown(cooldown)
                        raise LLMTransientError(
                            f'Transient HTTP {resp.status_code} from provider',
                            code=f'http_{resp.status_code}',
                            status_code=resp.status_code,
                            retry_after=retry_after,
                        )
                    if resp.status_code >= 400:
                        raise LLMPermanentError(
                            f'Permanent HTTP {resp.status_code} from provider',
                            code=f'http_{resp.status_code}',
                            status_code=resp.status_code,
                        )
                    data = resp.json()
                    latency_ms = int((time.monotonic() - started) * 1000)
                    parsed = _parse_completion_payload(
                        data,
                        requested_model=model,
                        stage=stage,
                        latency_ms=latency_ms,
                        attempts=attempt,
                        used_fallback=used_fallback,
                    )
                    sink.on_llm_end(
                        run_id,
                        stage,
                        parsed.model,
                        {
                            'ok': True,
                            'latency_ms': parsed.latency_ms,
                            'attempts': parsed.attempts,
                            'used_fallback': parsed.used_fallback,
                            'finish_reason': parsed.finish_reason,
                            'usage': parsed.usage.model_dump(),
                            'tool_calls': [tc.name for tc in parsed.message.tool_calls],
                        },
                    )
                    return parsed
                except httpx.TimeoutException as exc:
                    last_error = LLMTransientError(f'Provider timeout: {exc}', code='timeout')
                except httpx.NetworkError as exc:
                    last_error = LLMTransientError(f'Provider network error: {exc}', code='network_error')
                except LLMTransientError as exc:
                    last_error = exc
                except LLMPermanentError as exc:
                    sink.on_llm_end(
                        run_id,
                        stage,
                        model,
                        {
                            'ok': False,
                            'error_code': exc.code,
                            'status_code': exc.status_code,
                            'attempts': attempt,
                            'latency_ms': int((time.monotonic() - started) * 1000),
                        },
                    )
                    raise

                if attempt < max_attempts:
                    delay = (
                        last_error.retry_after
                        if isinstance(last_error, LLMTransientError) and last_error.retry_after is not None
                        else min(self.config.retry_base_delay * (2 ** (attempt - 1)), self.config.max_retry_delay)
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)

        assert last_error is not None
        sink.on_llm_end(
            run_id,
            stage,
            model,
            {
                'ok': False,
                'error_code': last_error.code,
                'status_code': last_error.status_code,
                'attempts': max_attempts,
                'latency_ms': int((time.monotonic() - started) * 1000),
            },
        )
        raise last_error
