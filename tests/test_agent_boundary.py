"""Architecture boundary, tool schema contract, and v5->v6 migration tests."""
from __future__ import annotations

import ast
from pathlib import Path

from sqlalchemy import inspect, select

from app import main, migrate
from app.agent import ActorScope, build_default_tool_registry
from app.models import AgentApproval, AgentEvent, AgentRun, User

AGENT_DIR = Path(__file__).resolve().parent.parent / 'app' / 'agent'
FORBIDDEN_IMPORT_PREFIXES = (
    'fastapi',
    'starlette',
    'app.main',
    'app.audit',
    'app.reconciliation',
    'app.agent_routes',
)
FORBIDDEN_TOOL_PARAMS = {
    'region',
    'user_id',
    'actor_id',
    'admin',
    'sql',
    'raw_sql',
    'query_sql',
    'database_url',
}


def _collect_imports(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            for alias in node.names:
                found.add(f'{node.module}.{alias.name}')
    return found


def test_agent_package_never_imports_web_layer():
    py_files = sorted(AGENT_DIR.rglob('*.py'))
    assert py_files, 'Expected Python modules under app/agent/'
    violations: list[str] = []
    for py_file in py_files:
        for imported in _collect_imports(py_file):
            for prefix in FORBIDDEN_IMPORT_PREFIXES:
                if imported == prefix or imported.startswith(prefix + '.'):
                    violations.append(f'{py_file.relative_to(AGENT_DIR.parent.parent)} imports {imported}')
    assert violations == []


def test_tool_schemas_never_expose_scope_override_or_raw_sql():
    registry = build_default_tool_registry()
    admin_scope = ActorScope(user_id=1, region=None, admin=True, allowed_source_ids=frozenset({1}))
    schemas = registry.openai_tool_schemas(admin_scope)
    assert len(schemas) == 8
    non_admin_scope = ActorScope(user_id=2, region='上海', admin=False, allowed_source_ids=frozenset({1}))
    non_admin_names = {s['function']['name'] for s in registry.openai_tool_schemas(non_admin_scope)}
    assert 'run_sandbox_python' not in non_admin_names
    for entry in schemas:
        fn = entry['function']
        params = fn['parameters']
        props = set((params.get('properties') or {}).keys())
        assert not (props & FORBIDDEN_TOOL_PARAMS), f"{fn['name']} exposed forbidden params: {props & FORBIDDEN_TOOL_PARAMS}"
        assert params.get('additionalProperties') is False, f"{fn['name']} must forbid extra parameters"


def test_v5_to_v6_migration_adds_agent_tables_idempotently(isolated_engine):
    main.init_db()
    with isolated_engine.begin() as conn:
        conn.exec_driver_sql('DROP TABLE agent_approvals')
        conn.exec_driver_sql('DROP TABLE agent_events')
        conn.exec_driver_sql('DROP TABLE agent_runs')
        conn.exec_driver_sql('UPDATE schema_version SET version=5')

    assert migrate.upgrade(isolated_engine) == migrate.VERSION
    assert migrate.upgrade(isolated_engine) == migrate.VERSION

    inspector = inspect(isolated_engine)
    tables = set(inspector.get_table_names())
    assert {'agent_runs', 'agent_events', 'agent_approvals'} <= tables

    with main.SessionLocal.begin() as db:
        user = User(username='migrated-admin', password_hash='unused', admin=True)
        db.add(user)
        db.flush()
        run = AgentRun(id='run_v6_check', user_id=user.id, question='检查 1 月支付金额')
        db.add(run)
        db.flush()
        db.add(AgentEvent(run_id=run.id, seq=1, event_type='plan', payload_json='{"step":1}'))
        db.add(AgentApproval(
            id='appr_v6_check',
            run_id=run.id,
            user_id=user.id,
            tool_name='create_query_preview',
            request_payload='{}',
        ))

    with main.SessionLocal() as db:
        assert db.scalar(select(AgentRun.status).where(AgentRun.id == 'run_v6_check')) == 'queued'
        assert db.scalar(select(AgentEvent.event_type).where(AgentEvent.run_id == 'run_v6_check')) == 'plan'
        assert db.scalar(select(AgentApproval.status).where(AgentApproval.id == 'appr_v6_check')) == 'pending'


def test_v6_agent_tables_compile_valid_postgresql_ddl():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    pg_dialect = postgresql.dialect()
    for model in (AgentRun, AgentEvent, AgentApproval):
        ddl = str(CreateTable(model.__table__).compile(dialect=pg_dialect))
        assert f'CREATE TABLE {model.__tablename__}' in ddl
        for idx in model.__table__.indexes:
            idx_ddl = str(CreateIndex(idx).compile(dialect=pg_dialect))
            assert 'CREATE INDEX' in idx_ddl
