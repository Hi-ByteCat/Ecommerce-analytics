"""Deterministic numeric, date-period, and [R#] citation verifier.

Inspired by DeerFlow 2.0's ``acceptance_checks.py``:
- Completed LLM text is never trusted on its own for financial/analytics figures.
- Only exact integer-cents values recorded in successful ``ToolReceipt`` facts and
  precomputed exact derived values (deltas, exact Decimal percentages) are accepted.
- No fuzzy mental-math tolerance: even a 0.01 CNY discrepancy fails verification.
- On failure, produces a structured repair prompt (up to 2 repair rounds); if still
  unverified, explicitly attaches an ``unverified_warning`` marker.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .contracts import NumericFact, ToolReceipt

IssueKind = Literal[
    'ungrounded_amount',
    'ungrounded_count',
    'ungrounded_percent',
    'ungrounded_date',
    'invalid_citation',
    'missing_citation',
]

_CITATION_RE = re.compile(r'\[R(\d+)\]')
_DATE_DAY_RE = re.compile(r'(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)')
_DATE_MONTH_RE = re.compile(r'(?<!\d)(\d{4}-\d{2})(?!-\d|\d)')
_PERCENT_RE = re.compile(r'(?<![\w.])([+-]?\d+(?:\.\d{1,2})?)\s*%')
_CURRENCY_RE = re.compile(
    r'(?:[¥￥]\s*([+-]?\d[\d,]*(?:\.\d{1,2})?)|'
    r'(?<![\w.-])([+-]?\d[\d,]*(?:\.\d{1,2})?)\s*(?:元|CNY|RMB))',
    re.IGNORECASE,
)
_COUNT_RE = re.compile(r'(?<![\w.-])(\d[\d,]*)\s*(?:单|笔订单|笔退款|笔|条差异|条流水)')


class VerificationIssue(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: IssueKind
    claimed: str
    detail: str


class VerificationResult(BaseModel):
    model_config = ConfigDict(extra='forbid')

    passed: bool
    checked_amounts: list[str] = Field(default_factory=list)
    checked_counts: list[int] = Field(default_factory=list)
    checked_percents: list[str] = Field(default_factory=list)
    checked_dates: list[str] = Field(default_factory=list)
    checked_citations: list[str] = Field(default_factory=list)
    issues: list[VerificationIssue] = Field(default_factory=list)
    repair_rounds_used: int = 0
    unverified_warning: bool = False

    def build_repair_prompt(self, receipts: Sequence[ToolReceipt]) -> str:
        lines = [
            '[DETERMINISTIC_VERIFIER_FEEDBACK]',
            '你的草稿未通过确定性数字与引用核验，发现以下问题：',
        ]
        for idx, issue in enumerate(self.issues, start=1):
            lines.append(f'{idx}. [{issue.kind}] 声明值={issue.claimed!r} — {issue.detail}')
        lines.append('')
        lines.append('请严格仅使用以下本轮工具返回的权威事实修正答复，并在引用数字旁标注对应编号 [R#]：')
        ok_receipts = [r for r in receipts if r.ok]
        for ref_idx, receipt in enumerate(ok_receipts, start=1):
            tag = f'[R{ref_idx}]'
            fact_parts = [f'{f.label}={f.value_str}{"元" if f.unit == "CNY" else ("%" if f.unit == "percent" else "")}' for f in receipt.facts[:12]]
            period = ''
            if isinstance(receipt.raw_data, dict):
                sd = receipt.raw_data.get('start_date')
                ed = receipt.raw_data.get('end_date')
                if sd or ed:
                    period = f' (账期: {sd}..{ed})'
            lines.append(f'- {tag} {receipt.tool_name}{period}: ' + ('; '.join(fact_parts) if fact_parts else receipt.display_text[:200]))
        return '\n'.join(lines)


def _to_cents(num_str: str) -> int | None:
    cleaned = num_str.replace(',', '').strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    scaled = dec * 100
    if scaled != scaled.to_integral_value():
        return None
    return int(scaled)


def _collect_dates(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ('start_date', 'end_date', 'month', 'day', 'refund_day') and isinstance(v, str):
                out.add(v)
                if len(v) >= 7:
                    out.add(v[:7])
            else:
                _collect_dates(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_dates(item, out)


class DeterministicVerifier:
    """Exact integer-cents, count, period, and citation verifier."""

    def build_fact_index(
        self,
        receipts: Sequence[ToolReceipt],
    ) -> dict[str, Any]:
        ok_receipts = [r for r in receipts if r.ok]
        valid_refs = {f'R{i}' for i in range(1, len(ok_receipts) + 1)}

        base_cents: list[int] = []
        allowed_cents: set[int] = set()
        base_counts: list[int] = []
        allowed_counts: set[int] = set()
        allowed_percents: set[Decimal] = set()
        allowed_dates: set[str] = set()
        has_numeric_facts = False

        for receipt in ok_receipts:
            _collect_dates(receipt.arguments, allowed_dates)
            _collect_dates(receipt.raw_data, allowed_dates)
            for fact in receipt.facts:
                has_numeric_facts = True
                if fact.unit == 'CNY' and fact.value_cents is not None:
                    base_cents.append(fact.value_cents)
                    allowed_cents.add(fact.value_cents)
                    allowed_cents.add(abs(fact.value_cents))
                elif fact.unit == 'count':
                    try:
                        c = int(fact.value_str)
                    except ValueError:
                        continue
                    base_counts.append(c)
                    allowed_counts.add(c)
                elif fact.unit == 'percent':
                    try:
                        p = Decimal(fact.value_str).quantize(Decimal('0.01'))
                    except InvalidOperation:
                        continue
                    allowed_percents.add(p)
                    allowed_percents.add(abs(p))

        # Precompute exact derived deltas and exact Decimal ratios/percentages from base facts.
        unique_cents = sorted(set(base_cents))
        for i, a in enumerate(unique_cents):
            for b in unique_cents[i + 1 :]:
                diff = a - b
                allowed_cents.add(diff)
                allowed_cents.add(-diff)
                allowed_cents.add(a + b)
                if b != 0:
                    pct = ((Decimal(a - b) / Decimal(b)) * Decimal(100)).quantize(Decimal('0.01'))
                    allowed_percents.add(pct)
                    allowed_percents.add(abs(pct))
                if a != 0:
                    pct_rev = ((Decimal(b - a) / Decimal(a)) * Decimal(100)).quantize(Decimal('0.01'))
                    allowed_percents.add(pct_rev)
                    allowed_percents.add(abs(pct_rev))

        unique_counts = sorted(set(base_counts))
        for i, a in enumerate(unique_counts):
            for b in unique_counts[i + 1 :]:
                allowed_counts.add(abs(a - b))
                allowed_counts.add(a + b)
                if b != 0:
                    pct = ((Decimal(a - b) / Decimal(b)) * Decimal(100)).quantize(Decimal('0.01'))
                    allowed_percents.add(pct)
                    allowed_percents.add(abs(pct))
                if a != 0:
                    pct_rev = ((Decimal(b - a) / Decimal(a)) * Decimal(100)).quantize(Decimal('0.01'))
                    allowed_percents.add(pct_rev)
                    allowed_percents.add(abs(pct_rev))

        return {
            'valid_refs': valid_refs,
            'allowed_cents': allowed_cents,
            'allowed_counts': allowed_counts,
            'allowed_percents': allowed_percents,
            'allowed_dates': allowed_dates,
            'has_numeric_facts': has_numeric_facts,
        }

    def verify(
        self,
        answer_text: str,
        receipts: Sequence[ToolReceipt],
        *,
        extra_allowed_dates: Sequence[str] = (),
    ) -> VerificationResult:
        index = self.build_fact_index(receipts)
        valid_refs: set[str] = index['valid_refs']
        allowed_cents: set[int] = index['allowed_cents']
        allowed_counts: set[int] = index['allowed_counts']
        allowed_percents: set[Decimal] = index['allowed_percents']
        allowed_dates: set[str] = set(index['allowed_dates']) | set(extra_allowed_dates)
        has_numeric_facts: bool = index['has_numeric_facts']

        issues: list[VerificationIssue] = []

        # 1. Citation checks: every [R#] must map to an existing successful receipt.
        raw_ref_nums = _CITATION_RE.findall(answer_text)
        checked_citations = [f'R{n}' for n in raw_ref_nums]
        for ref in checked_citations:
            if ref not in valid_refs:
                issues.append(VerificationIssue(
                    kind='invalid_citation',
                    claimed=f'[{ref}]',
                    detail=f'引用编号 [{ref}] 不存在（当前有效引用: {sorted(valid_refs) or "无"}）',
                ))

        # 2. Date / month period checks.
        checked_dates: list[str] = []
        for day_str in _DATE_DAY_RE.findall(answer_text):
            checked_dates.append(day_str)
            if allowed_dates and day_str not in allowed_dates:
                issues.append(VerificationIssue(
                    kind='ungrounded_date',
                    claimed=day_str,
                    detail=f'日期 {day_str} 未出现在本轮工具查询的账期或结果中',
                ))
        for month_str in _DATE_MONTH_RE.findall(answer_text):
            checked_dates.append(month_str)
            if allowed_dates and month_str not in allowed_dates:
                issues.append(VerificationIssue(
                    kind='ungrounded_date',
                    claimed=month_str,
                    detail=f'月份 {month_str} 未出现在本轮工具查询的账期或结果中',
                ))

        # 3. Currency amount checks (strict exact integer cents).
        checked_amounts: list[str] = []
        for m in _CURRENCY_RE.finditer(answer_text):
            raw_num = m.group(1) or m.group(2)
            assert raw_num is not None
            checked_amounts.append(raw_num)
            cents = _to_cents(raw_num)
            if cents is None or cents not in allowed_cents:
                issues.append(VerificationIssue(
                    kind='ungrounded_amount',
                    claimed=m.group(0).strip(),
                    detail='金额未命中本轮工具返回的精确整数分事实或其精确派生差值',
                ))

        # 4. Percentage checks (strict 2-decimal exact match).
        checked_percents: list[str] = []
        for raw_pct in _PERCENT_RE.findall(answer_text):
            checked_percents.append(f'{raw_pct}%')
            try:
                pct_val = Decimal(raw_pct).quantize(Decimal('0.01'))
            except InvalidOperation:
                pct_val = None
            if pct_val is None or (pct_val not in allowed_percents and abs(pct_val) not in allowed_percents):
                issues.append(VerificationIssue(
                    kind='ungrounded_percent',
                    claimed=f'{raw_pct}%',
                    detail='百分比未命中本轮工具返回的占比或精确派生变化率',
                ))

        # 5. Count checks (orders / refunds / items).
        checked_counts: list[int] = []
        for raw_cnt in _COUNT_RE.findall(answer_text):
            cnt_val = int(raw_cnt.replace(',', ''))
            checked_counts.append(cnt_val)
            if cnt_val not in allowed_counts:
                issues.append(VerificationIssue(
                    kind='ungrounded_count',
                    claimed=raw_cnt,
                    detail='数量未命中本轮工具返回的精确计数字段',
                ))

        # 6. If numeric claims were made while numeric tool receipts exist, require at least one valid [R#].
        has_claims = bool(checked_amounts or checked_counts or checked_percents)
        if has_numeric_facts and has_claims and not any(ref in valid_refs for ref in checked_citations):
            issues.append(VerificationIssue(
                kind='missing_citation',
                claimed='(no [R#])',
                detail='答复包含数值结论但缺少工具证据引用编号（如 [R1]）',
            ))

        return VerificationResult(
            passed=len(issues) == 0,
            checked_amounts=checked_amounts,
            checked_counts=checked_counts,
            checked_percents=checked_percents,
            checked_dates=checked_dates,
            checked_citations=checked_citations,
            issues=issues,
        )


def attach_unverified_warning(answer_text: str, verification: VerificationResult) -> str:
    """Append explicit unverified marker when repair rounds are exhausted."""
    summary = '; '.join(f'{i.kind}:{i.claimed}' for i in verification.issues[:5])
    warning_block = (
        '\n\n[UNVERIFIED_WARNING] 该回答在 2 轮自动修正后仍存在未通过确定性核验的字段'
        f'（{summary}），请结合原始工具结果人工复核。'
    )
    return answer_text + warning_block
