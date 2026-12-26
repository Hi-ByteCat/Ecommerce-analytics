"""Restricted Python analytics sandbox for controlled statistical computations.

Defense-in-depth layers:
1. AST static validation: strict stdlib allowlist, rejects os/subprocess/socket/urllib/requests/sqlite3/etc.
   and blocks eval/exec/__import__/dunder attribute escapes.
2. Scoped snapshot export: writes only ActorScope-authorized JSON/CSV rows into
   ``artifacts/agent_runs/{run_id}/sandbox/{execution_id}/``; never touches production DB files.
3. Subprocess isolation: launches ``python -I -S`` with stripped env (zero API keys or DB URLs),
   cwd locked to sandbox_dir, read-only path-jailed ``open()``, memory/CPU rlimits, hard timeout (<=5s),
   and capped stdout/stderr bytes.
"""
from __future__ import annotations

import ast
import csv
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Order, RefundEvent, Source

from .contracts import ActorScope, NumericFact

ALLOWED_STDLIB_IMPORTS: frozenset[str] = frozenset({
    'bisect',
    'collections',
    'csv',
    'datetime',
    'decimal',
    'fractions',
    'functools',
    'heapq',
    'itertools',
    'json',
    'math',
    'operator',
    're',
    'statistics',
    'string',
    'typing',
})

FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset({
    '__import__',
    'breakpoint',
    'compile',
    'delattr',
    'eval',
    'exec',
    'globals',
    'input',
    'locals',
    'memoryview',
    'setattr',
    'vars',
})

FORBIDDEN_DUNDER_ATTRS: frozenset[str] = frozenset({
    '__bases__',
    '__builtins__',
    '__class__',
    '__code__',
    '__dict__',
    '__globals__',
    '__import__',
    '__loader__',
    '__mro__',
    '__spec__',
    '__subclasses__',
})

MAX_TIMEOUT_SECONDS = 5.0
MAX_OUTPUT_BYTES = 8192
MAX_MEMORY_BYTES = 256 * 1024 * 1024  # 256 MB address space cap
MAX_SNAPSHOT_ROWS = 10000
RESULT_SENTINEL = '__SANDBOX_RESULT_JSON__:'


class SandboxSecurityError(ValueError):
    """Raised when sandbox code violates AST static safety rules."""

    def __init__(self, message: str, *, code: str = 'sandbox_security_violation') -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SandboxRunResult:
    ok: bool
    sandbox_dir: str
    stdout: str
    stderr: str
    result: dict[str, Any] | list[Any] | None
    timed_out: bool = False
    error_code: str | None = None
    error_message: str | None = None
    truncated: bool = False


def validate_sandbox_code(code: str) -> None:
    """Statically inspect Python code with AST before launching any subprocess."""
    if not code or not code.strip():
        raise SandboxSecurityError('沙箱代码不能为空', code='sandbox_empty_code')
    if len(code) > 4000:
        raise SandboxSecurityError('沙箱代码长度超过 4000 字符上限', code='sandbox_code_too_long')
    try:
        tree = ast.parse(code, mode='exec')
    except SyntaxError as exc:
        raise SandboxSecurityError(f'沙箱代码存在语法错误: line {exc.lineno}', code='sandbox_syntax_error') from exc

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split('.')[0]
                if root_mod not in ALLOWED_STDLIB_IMPORTS:
                    raise SandboxSecurityError(
                        f'沙箱禁止导入模块: {alias.name}',
                        code='sandbox_forbidden_import',
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                raise SandboxSecurityError('沙箱禁止相对导入', code='sandbox_forbidden_import')
            root_mod = (node.module or '').split('.')[0]
            if root_mod not in ALLOWED_STDLIB_IMPORTS:
                raise SandboxSecurityError(
                    f'沙箱禁止导入模块: {node.module}',
                    code='sandbox_forbidden_import',
                )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALL_NAMES:
                raise SandboxSecurityError(
                    f'沙箱禁止调用危险内置函数: {node.func.id}',
                    code='sandbox_forbidden_builtin',
                )
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_DUNDER_ATTRS or (node.attr.startswith('__') and node.attr.endswith('__')):
                raise SandboxSecurityError(
                    f'沙箱禁止访问受限属性: {node.attr}',
                    code='sandbox_forbidden_attribute',
                )


def export_scoped_snapshot(
    db: Session,
    *,
    actor: ActorScope,
    source: Source,
    start_date: date,
    end_date: date,
    sandbox_dir: Path,
) -> dict[str, Any]:
    """Export ActorScope-filtered order and refund rows into isolated sandbox_dir."""
    sandbox_dir.mkdir(parents=True, exist_ok=True)

    order_stmt = (
        select(Order)
        .where(
            Order.source_id == source.id,
            Order.day >= start_date,
            Order.day <= end_date,
        )
        .order_by(Order.day.asc(), Order.id.asc())
        .limit(MAX_SNAPSHOT_ROWS)
    )
    if actor.region is not None:
        order_stmt = order_stmt.where(Order.region == actor.region)
    order_rows = list(db.scalars(order_stmt).all())

    refund_stmt = (
        select(RefundEvent, Order.order_id, Order.region, Order.channel)
        .join(Order, Order.id == RefundEvent.order_pk)
        .where(
            Order.source_id == source.id,
            RefundEvent.day >= start_date,
            RefundEvent.day <= end_date,
        )
        .order_by(RefundEvent.day.asc(), RefundEvent.id.asc())
        .limit(MAX_SNAPSHOT_ROWS)
    )
    if actor.region is not None:
        refund_stmt = refund_stmt.where(Order.region == actor.region)
    refund_rows = list(db.execute(refund_stmt).all())

    orders_data = [
        {
            'order_id': o.order_id,
            'day': o.day.isoformat(),
            'region': o.region,
            'channel': o.channel,
            'status': o.status,
            'amount_cents': o.amount_cents,
            'amount': f'{Decimal(o.amount_cents).scaleb(-2):.2f}',
        }
        for o in order_rows
    ]
    refunds_data = [
        {
            'order_id': oid,
            'refund_id': ev.refund_id,
            'day': ev.day.isoformat(),
            'region': reg,
            'channel': ch,
            'amount_cents': ev.amount_cents,
            'amount': f'{Decimal(ev.amount_cents).scaleb(-2):.2f}',
        }
        for ev, oid, reg, ch in refund_rows
    ]

    snapshot = {
        'source_id': source.id,
        'source_name': source.name,
        'region_scope': actor.region,
        'start_date': start_date.isoformat(),
        'end_date': end_date.isoformat(),
        'order_count': len(orders_data),
        'refund_count': len(refunds_data),
        'orders': orders_data,
        'refunds': refunds_data,
    }
    (sandbox_dir / 'snapshot.json').write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')

    with (sandbox_dir / 'orders.csv').open('w', encoding='utf-8', newline='') as fh:
        writer = csv.DictWriter(fh, fieldnames=['order_id', 'day', 'region', 'channel', 'status', 'amount_cents', 'amount'])
        writer.writeheader()
        writer.writerows(orders_data)

    return {
        'order_count': len(orders_data),
        'refund_count': len(refunds_data),
        'files': ['snapshot.json', 'orders.csv'],
    }


def _build_runner_script(user_code: str, sandbox_dir: Path, timeout_seconds: float) -> str:
    # Runner locks open() to sandbox_dir (read-only), restricts __import__ to ALLOWED_STDLIB_IMPORTS,
    # applies resource limits inside the child process, and emits RESULT JSON safely.
    allowed_list = sorted(ALLOWED_STDLIB_IMPORTS)
    cpu_limit = max(1, int(timeout_seconds) + 1)
    return (
        'import builtins, json, os, sys\n'
        'try:\n'
        '    import resource\n'
        f'    resource.setrlimit(resource.RLIMIT_CPU, ({cpu_limit}, {cpu_limit}))\n'
        f'    resource.setrlimit(resource.RLIMIT_AS, ({MAX_MEMORY_BYTES}, {MAX_MEMORY_BYTES}))\n'
        '    resource.setrlimit(resource.RLIMIT_FSIZE, (1048576, 1048576))\n'
        'except Exception:\n'
        '    pass\n'
        f'_SANDBOX_ROOT = os.path.realpath({str(sandbox_dir.resolve())!r})\n'
        f'_ALLOWED_IMPORTS = set({allowed_list!r})\n'
        '_ORIG_OPEN = builtins.open\n'
        '_ORIG_IMPORT = builtins.__import__\n'
        'def _safe_open(file, mode="r", *args, **kwargs):\n'
        '    if any(flag in str(mode) for flag in ("w", "a", "x", "+")):\n'
        '        raise PermissionError("sandbox only permits read-only file access")\n'
        '    if isinstance(file, int):\n'
        '        raise PermissionError("sandbox forbids raw file descriptors")\n'
        '    target = os.path.realpath(os.path.join(_SANDBOX_ROOT, str(file)))\n'
        '    if not (target == _SANDBOX_ROOT or target.startswith(_SANDBOX_ROOT + os.sep)):\n'
        '        raise PermissionError("sandbox path escape blocked")\n'
        '    return _ORIG_OPEN(target, mode, *args, **kwargs)\n'
        'def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):\n'
        '    if level != 0:\n'
        '        raise ImportError("sandbox forbids relative import")\n'
        '    root = str(name).split(".")[0]\n'
        '    if root not in _ALLOWED_IMPORTS:\n'
        '        raise ImportError(f"sandbox forbids import: {name}")\n'
        '    return _ORIG_IMPORT(name, globals, locals, fromlist, level)\n'
        'with _ORIG_OPEN(os.path.join(_SANDBOX_ROOT, "snapshot.json"), "r", encoding="utf-8") as _fh:\n'
        '    DATA = json.load(_fh)\n'
        'ORDERS = DATA["orders"]\n'
        'REFUNDS = DATA["refunds"]\n'
        '_SAFE_BUILTINS = {\n'
        '    k: getattr(builtins, k)\n'
        '    for k in (\n'
        '        "abs", "all", "any", "bool", "dict", "divmod", "enumerate", "filter",\n'
        '        "float", "frozenset", "int", "isinstance", "len", "list", "map", "max",\n'
        '        "min", "pow", "print", "range", "reversed", "round", "set", "slice",\n'
        '        "sorted", "str", "sum", "tuple", "zip", "Exception", "ValueError",\n'
        '        "KeyError", "IndexError", "ZeroDivisionError", "TypeError",\n'
        '    )\n'
        '}\n'
        '_SAFE_BUILTINS["open"] = _safe_open\n'
        '_SAFE_BUILTINS["__import__"] = _safe_import\n'
        '_NS = {"__builtins__": _SAFE_BUILTINS, "DATA": DATA, "ORDERS": ORDERS, "REFUNDS": REFUNDS, "RESULT": {}}\n'
        f'exec(compile({user_code!r}, "<sandbox>", "exec"), _NS, _NS)\n'
        '_res = _NS.get("RESULT")\n'
        'if _res is not None:\n'
        f'    print({RESULT_SENTINEL!r} + json.dumps(_res, ensure_ascii=False, default=str))\n'
    )


def execute_sandbox_code(
    code: str,
    *,
    sandbox_dir: Path,
    timeout_seconds: float = MAX_TIMEOUT_SECONDS,
) -> SandboxRunResult:
    """Validate and execute Python analytics code inside an isolated subprocess."""
    validate_sandbox_code(code)
    effective_timeout = max(0.5, min(float(timeout_seconds), MAX_TIMEOUT_SECONDS))
    runner = _build_runner_script(code, sandbox_dir, effective_timeout)
    clean_env = {
        'PATH': '/usr/bin:/bin',
        'PYTHONIOENCODING': 'utf-8',
        'LANG': 'C.UTF-8',
    }
    try:
        proc = subprocess.run(
            [sys.executable, '-I', '-S', '-c', runner],
            cwd=str(sandbox_dir.resolve()),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=effective_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return SandboxRunResult(
            ok=False,
            sandbox_dir=str(sandbox_dir),
            stdout='',
            stderr='',
            result=None,
            timed_out=True,
            error_code='sandbox_timeout',
            error_message=f'沙箱执行超时（上限 {effective_timeout:.1f}s），已强制终止子进程',
        )

    raw_stdout = proc.stdout or ''
    raw_stderr = proc.stderr or ''
    truncated = False
    if len(raw_stdout.encode('utf-8')) > MAX_OUTPUT_BYTES:
        raw_stdout = raw_stdout.encode('utf-8')[:MAX_OUTPUT_BYTES].decode('utf-8', errors='ignore')
        truncated = True
    if len(raw_stderr.encode('utf-8')) > MAX_OUTPUT_BYTES:
        raw_stderr = raw_stderr.encode('utf-8')[:MAX_OUTPUT_BYTES].decode('utf-8', errors='ignore')
        truncated = True

    parsed_result: dict[str, Any] | list[Any] | None = None
    clean_stdout_lines: list[str] = []
    for line in raw_stdout.splitlines():
        if line.startswith(RESULT_SENTINEL):
            try:
                parsed_result = json.loads(line[len(RESULT_SENTINEL):])
            except json.JSONDecodeError:
                parsed_result = None
        else:
            clean_stdout_lines.append(line)
    clean_stdout = '\n'.join(clean_stdout_lines).strip()

    if proc.returncode != 0:
        err_line = raw_stderr.strip().splitlines()[-1] if raw_stderr.strip() else f'exit_code={proc.returncode}'
        err_code = 'sandbox_permission_denied' if 'PermissionError' in err_line or 'ImportError' in err_line else 'sandbox_runtime_error'
        return SandboxRunResult(
            ok=False,
            sandbox_dir=str(sandbox_dir),
            stdout=clean_stdout,
            stderr=err_line[:400],
            result=None,
            error_code=err_code,
            error_message=err_line[:400],
            truncated=truncated,
        )

    return SandboxRunResult(
        ok=True,
        sandbox_dir=str(sandbox_dir),
        stdout=clean_stdout,
        stderr='',
        result=parsed_result,
        truncated=truncated,
    )


def extract_sandbox_facts(result_obj: Any, execution_id: str, prefix: str = 'sandbox') -> list[NumericFact]:
    """Extract verifiable numeric facts from structured sandbox RESULT dict."""
    facts: list[NumericFact] = []
    if not isinstance(result_obj, dict):
        return facts
    for key, val in list(result_obj.items())[:50]:
        if isinstance(val, bool) or val is None:
            continue
        label = f'{prefix}.{key}'
        if isinstance(val, int):
            facts.append(NumericFact(
                label=label,
                value_str=str(val),
                value_cents=None,
                unit='count',
                source_tool='run_sandbox_python',
                execution_id=execution_id,
            ))
        elif isinstance(val, float):
            dec = Decimal(str(val)).quantize(Decimal('0.01'))
            unit = 'percent' if any(tok in str(key).lower() for tok in ('pct', 'rate', 'ratio', 'share')) else 'CNY'
            facts.append(NumericFact(
                label=label,
                value_str=format(dec, '.2f'),
                value_cents=None if unit == 'percent' else int((dec * 100).to_integral_value()),
                unit=unit,
                source_tool='run_sandbox_python',
                execution_id=execution_id,
            ))
        elif isinstance(val, str):
            try:
                dec = Decimal(val)
            except Exception:
                continue
            if not dec.is_finite():
                continue
            q = dec.quantize(Decimal('0.01'))
            unit = 'percent' if any(tok in str(key).lower() for tok in ('pct', 'rate', 'ratio', 'share')) else 'CNY'
            facts.append(NumericFact(
                label=label,
                value_str=format(q, '.2f'),
                value_cents=None if unit == 'percent' else int((q * 100).to_integral_value()),
                unit=unit,
                source_tool='run_sandbox_python',
                execution_id=execution_id,
            ))
    return facts
