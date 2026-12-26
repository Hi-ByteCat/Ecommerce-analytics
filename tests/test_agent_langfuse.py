"""Tests for Langfuse/JSONL TraceSink adapters, runtime error redaction, and frontend safety."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest

from app import main
from app.agent import (
    AnalyticsAgentClient,
    ChatMessage,
    JsonlTraceSink,
    LLMResponse,
    LLMUsage,
    LangfuseConfig,
    LangfuseTraceSink,
    NullTraceSink,
    ToolCall,
    ToolReceipt,
    build_trace_sink_from_env,
    sanitize_trace_data,
)
from app.models import Order, Source, User


def test_build_trace_sink_from_env_precedence_and_fallback(monkeypatch, tmp_path):
    for key in ('LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LANGFUSE_ENABLED', 'LANGFUSE_HOST', 'AGENT_TRACE_JSONL_PATH'):
        monkeypatch.delenv(key, raising=False)

    assert isinstance(build_trace_sink_from_env(), NullTraceSink)

    jsonl_file = tmp_path / 'traces' / 'agent.jsonl'
    monkeypatch.setenv('AGENT_TRACE_JSONL_PATH', str(jsonl_file))
    sink_jsonl = build_trace_sink_from_env()
    assert isinstance(sink_jsonl, JsonlTraceSink)

    monkeypatch.setenv('LANGFUSE_PUBLIC_KEY', 'pk-lf-demo-123456')
    monkeypatch.setenv('LANGFUSE_SECRET_KEY', 'sk-lf-demo-secret-999999')
    monkeypatch.setenv('LANGFUSE_HOST', 'https://langfuse.example.test/')
    sink_lf = build_trace_sink_from_env()
    assert isinstance(sink_lf, LangfuseTraceSink)
    assert sink_lf.config.host == 'https://langfuse.example.test'
    assert 'sk-lf-demo-secret-999999' not in repr(sink_lf.config)

    monkeypatch.setenv('LANGFUSE_ENABLED', 'false')
    assert isinstance(build_trace_sink_from_env(), JsonlTraceSink)


def test_jsonl_trace_sink_writes_redacted_records(tmp_path):
    out = tmp_path / 'agent_trace.jsonl'
    sink = JsonlTraceSink(out)
    sink.on_event(
        'run_1',
        'run_started',
        {
            'routing_mode': 'staged_router',
            'api_key': 'sk-should-not-appear',
            'note': 'Authorization Bearer secret_tok_abc123 and postgresql://user:pw@host/db',
        },
    )
    lines = out.read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row['payload']['api_key'] == '[REDACTED]'
    assert 'secret_tok_abc123' not in lines[0]
    assert 'postgresql://' not in lines[0]


@pytest.mark.anyio
async def test_langfuse_sink_batches_trace_generation_span_and_scores_with_redaction():
    captured_requests: list[tuple[str, str | None, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((
            str(request.url),
            request.headers.get('Authorization'),
            json.loads(request.content.decode('utf-8')),
        ))
        return httpx.Response(207, json={'successes': [{'id': 'ok'}], 'errors': []})

    cfg = LangfuseConfig(
        public_key='pk-lf-test-001',
        secret_key='sk-lf-test-secret-001',
        host='https://langfuse.internal',
        batch_size=3,
    )
    sink = LangfuseTraceSink(cfg, transport=httpx.MockTransport(handler))

    sink.on_event('run_abc', 'run_started', {'routing_mode': 'staged_router', 'password': 'raw_password'})
    sink.on_llm_start('run_abc', 'simple_tool', 'deepseek-chat', {'token': 'Bearer abcdef123456'})
    sink.on_llm_end(
        'run_abc',
        'simple_tool',
        'deepseek-chat',
        {'prompt_tokens': 120, 'completion_tokens': 30, 'total_tokens': 150, 'latency_ms': 42, 'finish_reason': 'tool_calls'},
    )
    sink.on_tool_start('run_abc', 'exec_1', 'query_metric', {'source_id': 1, 'metric': 'payment_amount'})
    sink.on_tool_end(
        'run_abc',
        ToolReceipt(
            call_id='c1',
            execution_id='exec_1',
            tool_name='query_metric',
            arguments={'source_id': 1},
            ok=True,
            duration_ms=11,
        ),
    )
    sink.on_event('run_abc', 'verify', {'passed': True, 'repair_round': 0, 'issue_count': 0})
    sink.on_event('run_abc', 'done', {'status': 'completed', 'verified': True, 'unverified_warning': False, 'usage': {'total_tokens': 150}})

    await sink.aclose()

    assert sink.failed_batches == 0
    assert sink.sent_events == 6  # trace-create(start) + generation + span + score(verify) + score(zero_halluc) + trace-create(done)
    assert len(captured_requests) >= 2

    expected_auth = 'Basic ' + base64.b64encode(b'pk-lf-test-001:sk-lf-test-secret-001').decode('ascii')
    all_items: list[dict] = []
    for url, auth_header, body in captured_requests:
        assert url == 'https://langfuse.internal/api/public/ingestion'
        assert auth_header == expected_auth
        raw_body = json.dumps(body, ensure_ascii=False)
        assert 'raw_password' not in raw_body
        assert 'abcdef123456' not in raw_body
        assert 'sk-lf-test-secret-001' not in raw_body
        all_items.extend(body['batch'])

    types = [item['type'] for item in all_items]
    assert 'trace-create' in types
    assert 'generation-create' in types
    assert 'span-create' in types
    assert types.count('score-create') == 2

    score_names = {item['body']['name']: item['body']['value'] for item in all_items if item['type'] == 'score-create'}
    assert score_names == {'deterministic_verifier': 1.0, 'zero_hallucination': 1.0}


@pytest.mark.anyio
async def test_langfuse_sink_fails_safely_on_upstream_error():
    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text='internal error')

    sink = LangfuseTraceSink(
        LangfuseConfig(public_key='pk-lf-1', secret_key='sk-lf-1', host='https://langfuse.internal', batch_size=2),
        transport=httpx.MockTransport(failing_handler),
    )
    sink.on_event('run_fail', 'run_started', {'routing_mode': 'chat_only'})
    sink.on_event('run_fail', 'error', {'code': 'llm_error', 'message': 'timeout'})
    await sink.aclose()

    assert sink.sent_batches == 0
    assert sink.failed_batches >= 1


@pytest.mark.anyio
async def test_langfuse_sink_end_to_end_with_agent_client_and_error_redaction(isolated_engine):
    main.init_db()
    with main.SessionLocal.begin() as db:
        admin = User(username='lf-admin', password_hash='unused', admin=True)
        src = Source(name='lf-src', version=1)
        db.add_all([admin, src])
        db.flush()
        db.add(Order(source_id=src.id, order_id='ORD-LF-1', day=__import__('datetime').date(2026, 10, 20), region='北京', channel='App', status='paid', amount_cents=10000, refund_cents=0))
        admin_id, src_id = admin.id, src.id

    batches: list[dict] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        batches.append(json.loads(request.content.decode('utf-8')))
        return httpx.Response(200, json={'status': 'ok'})

    sink = LangfuseTraceSink(
        LangfuseConfig(public_key='pk-lf-e2e', secret_key='sk-lf-e2e', host='https://langfuse.internal', batch_size=5),
        transport=httpx.MockTransport(ok_handler),
    )

    class _BoomLLM:
        async def complete(self, *args, **kwargs):
            raise RuntimeError('Traceback: SQL SELECT * FROM users WHERE password_hash = sk-leaked99999 /home/jiej/secret.py')

    client = AnalyticsAgentClient(lambda: main.SessionLocal(), _BoomLLM(), trace_sink=sink)
    snap = await client.run(admin_id, '查询 10 月支付金额', source_id=src_id)
    await sink.aclose()

    assert snap.status == 'failed'
    assert snap.error_code == 'runtime_error'
    events = client.get_events(snap.id, admin_id)
    err_events = [e for e in events if e.event_type == 'error']
    assert len(err_events) == 1
    msg = err_events[0].payload['message']
    assert 'Traceback' not in msg
    assert 'SELECT' not in msg
    assert 'sk-leaked99999' not in msg
    assert '/home/jiej' not in msg
    assert sink.sent_events >= 2


def test_frontend_agent_js_security_and_status_handling():
    js_path = Path(__file__).resolve().parent.parent / 'app' / 'static' / 'agent.js'
    src = js_path.read_text(encoding='utf-8')
    # Never use unsafe HTML injection sinks or eval.
    for forbidden in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval('):
        assert forbidden not in src, f'Forbidden DOM sink found in agent.js: {forbidden}'
    # Must handle [UNVERIFIED_WARNING], 403, 409, and traceback/secret sanitization.
    assert '[UNVERIFIED_WARNING]' in src
    assert 'status === 403' in src
    assert 'status === 409' in src
    assert 'sanitizeAgentText' in src
    assert 'sanitizeAgentPayload' in src
    assert 'Traceback' in src
    assert sanitize_trace_data({'secret': 'abc', 'msg': 'sk-1234567890'}) == {'secret': '[REDACTED]', 'msg': '[REDACTED]'}
