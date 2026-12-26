"""Offline unit tests for PatchedDeepSeekClient: reasoning replay, routing, retry, fallback, TraceSink."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.agent import (
    ChatMessage,
    DeepSeekConfig,
    FIFORateLimiter,
    InMemoryTraceSink,
    LLMPermanentError,
    PatchedDeepSeekClient,
    ToolCall,
    build_request_messages,
    select_model,
)


def _ok_payload(
    *,
    model: str = 'deepseek-reasoner',
    content: str | None = '结论：支付金额 150.00 元。',
    reasoning: str | None = '先核对华东区 1 月订单，再求和。',
    tool_calls: list[dict] | None = None,
) -> dict:
    msg: dict = {'role': 'assistant', 'content': content}
    if reasoning is not None:
        msg['reasoning_content'] = reasoning
    if tool_calls:
        msg['tool_calls'] = tool_calls
    return {
        'id': 'chatcmpl-test',
        'model': model,
        'choices': [{'index': 0, 'message': msg, 'finish_reason': 'tool_calls' if tool_calls else 'stop'}],
        'usage': {
            'prompt_tokens': 120,
            'completion_tokens': 45,
            'total_tokens': 165,
            'prompt_cache_hit_tokens': 80,
        },
    }


def test_stage_routing_modes():
    cfg_staged = DeepSeekConfig(api_key='sk-test', routing_mode='staged_router')
    assert select_model('extract', cfg_staged) == 'deepseek-chat'
    assert select_model('simple_tool', cfg_staged) == 'deepseek-chat'
    assert select_model('summarize', cfg_staged) == 'deepseek-chat'
    assert select_model('complex_plan', cfg_staged) == 'deepseek-reasoner'
    assert select_model('root_cause_synthesis', cfg_staged) == 'deepseek-reasoner'
    assert select_model('verifier_repair', cfg_staged) == 'deepseek-reasoner'

    cfg_chat = DeepSeekConfig(api_key='sk-test', routing_mode='chat_only')
    assert select_model('complex_plan', cfg_chat) == 'deepseek-chat'

    cfg_reasoner = DeepSeekConfig(api_key='sk-test', routing_mode='reasoner_only')
    assert select_model('extract', cfg_reasoner) == 'deepseek-reasoner'


def test_build_request_messages_replays_reasoning_and_fills_tool_placeholders():
    messages = [
        ChatMessage(role='system', content='You are an analyst.'),
        ChatMessage(role='user', content='查 1 月支付金额'),
        ChatMessage(
            role='assistant',
            content=None,
            reasoning_content='需要先调用 query_metric',
            tool_calls=[ToolCall(id='call_1', name='query_metric', arguments={'source_id': 1})],
        ),
        ChatMessage(role='tool', tool_call_id='call_1', name='query_metric', content='{"value":"150.00"}'),
        ChatMessage(
            role='assistant',
            content=None,
            reasoning_content=None,
            tool_calls=[ToolCall(id='call_2', name='breakdown_metric', arguments={'dimension': 'channel'})],
        ),
    ]
    wire = build_request_messages(messages, preserve_reasoning=True)
    assert wire[2]['content'] == ''
    assert wire[2]['reasoning_content'] == '需要先调用 query_metric'
    assert wire[4]['content'] == ''
    assert wire[4]['reasoning_content'] == ''


def test_deepseek_client_replays_reasoning_retries_transient_and_records_trace():
    seen_payloads: list[dict] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_payloads.append(json.loads(request.content.decode('utf-8')))
        if call_count == 1:
            return httpx.Response(429, headers={'Retry-After': '0'}, json={'error': 'rate_limited'})
        if call_count == 2:
            return httpx.Response(200, json={'choices': []})
        return httpx.Response(200, json=_ok_payload())

    sink = InMemoryTraceSink()
    client = PatchedDeepSeekClient(
        DeepSeekConfig(api_key='sk-secret-value', max_retries=2, retry_base_delay=0.0),
        transport=httpx.MockTransport(handler),
        trace_sink=sink,
    )
    history = [
        ChatMessage(role='user', content='分析华东区异动'),
        ChatMessage(
            role='assistant',
            content=None,
            reasoning_content='步骤1：查看总览',
            tool_calls=[ToolCall(id='call_0', name='get_overview', arguments={'source_id': 1})],
        ),
        ChatMessage(role='tool', tool_call_id='call_0', name='get_overview', content='{"paid_amount":"150.00"}'),
    ]
    resp = asyncio.run(client.complete(history, stage='root_cause_synthesis', run_id='run_1'))
    assert resp.attempts == 3
    assert resp.used_fallback is False
    assert resp.usage.cached_prompt_tokens == 80
    assert resp.message.reasoning_content == '先核对华东区 1 月订单，再求和。'
    assert seen_payloads[0]['model'] == 'deepseek-reasoner'
    assert seen_payloads[0]['messages'][1]['reasoning_content'] == '步骤1：查看总览'

    serialized_trace = json.dumps(sink.records, ensure_ascii=False)
    assert 'sk-secret-value' not in serialized_trace
    assert [r['kind'] for r in sink.records] == ['llm_start', 'llm_end']


def test_deepseek_client_never_retries_permanent_401():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={'error': 'invalid_api_key'})

    client = PatchedDeepSeekClient(
        DeepSeekConfig(api_key='bad-key', max_retries=2, retry_base_delay=0.0),
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(LLMPermanentError) as exc_info:
        asyncio.run(client.complete([ChatMessage(role='user', content='hi')], stage='extract', run_id='run_401'))
    assert exc_info.value.status_code == 401
    assert attempts == 1


def test_deepseek_client_falls_back_from_reasoner_to_chat_on_outage():
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        seen_models.append(body['model'])
        if body['model'] == 'deepseek-reasoner':
            return httpx.Response(503, json={'error': 'overloaded'})
        return httpx.Response(200, json=_ok_payload(model='deepseek-chat', reasoning=None, content='降级完成'))

    sink = InMemoryTraceSink()
    client = PatchedDeepSeekClient(
        DeepSeekConfig(api_key='sk-test', max_retries=1, retry_base_delay=0.0, enable_fallback=True),
        transport=httpx.MockTransport(handler),
        trace_sink=sink,
    )
    resp = asyncio.run(client.complete([ChatMessage(role='user', content='归因')], stage='complex_plan', run_id='run_fb'))
    assert seen_models == ['deepseek-reasoner', 'deepseek-reasoner', 'deepseek-chat']
    assert resp.used_fallback is True
    assert resp.model == 'deepseek-chat'
    assert any(r['kind'] == 'event' and r['event_type'] == 'llm_fallback' for r in sink.records)


def test_fifo_rate_limiter_preserves_arrival_order_and_monotonic_429_cooldown():
    async def scenario():
        limiter = FIFORateLimiter(max_concurrency=1)
        order: list[int] = []
        started_first = asyncio.Event()
        release_first = asyncio.Event()

        async def worker(idx: int):
            async with limiter.slot():
                order.append(idx)
                if idx == 0:
                    started_first.set()
                    await release_first.wait()

        t0 = asyncio.create_task(worker(0))
        await started_first.wait()
        t1 = asyncio.create_task(worker(1))
        await asyncio.sleep(0.005)
        t2 = asyncio.create_task(worker(2))
        await asyncio.sleep(0.005)
        t3 = asyncio.create_task(worker(3))
        await asyncio.sleep(0.005)

        release_first.set()
        await asyncio.gather(t0, t1, t2, t3)

        # Cooldown extension: shorter hint never shortens a longer active pause.
        rem_long = limiter.extend_cooldown(0.08)
        rem_after_short = limiter.extend_cooldown(0.01)
        assert rem_after_short >= rem_long - 0.02
        assert limiter.cooldown_extensions == 1
        return order

    assert asyncio.run(scenario()) == [0, 1, 2, 3]


def test_deepseek_client_updates_shared_limiter_on_429_retry_after():
    limiter = FIFORateLimiter(max_concurrency=2)
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        if hits == 1:
            return httpx.Response(429, headers={'Retry-After': '0.02'}, json={'error': 'rate_limit'})
        return httpx.Response(200, json=_ok_payload(model='deepseek-chat', reasoning=None, content='ok'))

    client = PatchedDeepSeekClient(
        DeepSeekConfig(api_key='sk-test', max_retries=2, retry_base_delay=0.01),
        transport=httpx.MockTransport(handler),
        rate_limiter=limiter,
    )
    resp = asyncio.run(client.complete([ChatMessage(role='user', content='hi')], stage='extract', run_id='r429'))
    assert resp.attempts == 2
    assert limiter.cooldown_extensions == 1
