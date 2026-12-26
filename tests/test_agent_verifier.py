"""Unit tests for DeterministicVerifier: exact cents, derived deltas, dates, and [R#] citations."""
from __future__ import annotations

from app.agent import (
    DeterministicVerifier,
    NumericFact,
    ToolReceipt,
    attach_unverified_warning,
)


def _sample_receipts() -> list[ToolReceipt]:
    r1 = ToolReceipt(
        call_id='c1',
        execution_id='e1',
        tool_name='query_metric',
        arguments={'source_id': 1, 'metric': 'payment_amount', 'start_date': '2026-01-01', 'end_date': '2026-01-31'},
        ok=True,
        raw_data={'start_date': '2026-01-01', 'end_date': '2026-01-31', 'value': '450.00', 'matched_count': 3},
        facts=[
            NumericFact(label='payment_amount', value_str='450.00', value_cents=45000, unit='CNY', source_tool='query_metric', execution_id='e1'),
            NumericFact(label='payment_amount.matched_count', value_str='3', unit='count', source_tool='query_metric', execution_id='e1'),
        ],
    )
    r2 = ToolReceipt(
        call_id='c2',
        execution_id='e2',
        tool_name='breakdown_metric',
        arguments={'source_id': 1, 'metric': 'payment_amount', 'start_date': '2026-01-01', 'end_date': '2026-01-31', 'dimension': 'channel'},
        ok=True,
        raw_data={'start_date': '2026-01-01', 'end_date': '2026-01-31', 'total_value': '450.00', 'total_count': 3},
        facts=[
            NumericFact(label='breakdown.channel.App', value_str='400.00', value_cents=40000, unit='CNY', source_tool='breakdown_metric', execution_id='e2'),
            NumericFact(label='breakdown.channel.App.share', value_str='88.89', unit='percent', source_tool='breakdown_metric', execution_id='e2'),
            NumericFact(label='breakdown.channel.网页', value_str='50.00', value_cents=5000, unit='CNY', source_tool='breakdown_metric', execution_id='e2'),
            NumericFact(label='breakdown.channel.网页.share', value_str='11.11', unit='percent', source_tool='breakdown_metric', execution_id='e2'),
        ],
    )
    return [r1, r2]


def test_verifier_passes_exact_facts_derived_deltas_and_citations():
    verifier = DeterministicVerifier()
    receipts = _sample_receipts()
    answer = (
        '2026-01-01 至 2026-01-31 支付金额为 450.00 元，共 3 单 [R1]。'
        '按渠道拆解：App 为 400.00 元（占比 88.89%），网页为 50.00 元（占比 11.11%），'
        'App 较网页高出 350.00 元 [R2]。'
    )
    result = verifier.verify(answer, receipts)
    assert result.passed is True
    assert result.issues == []
    assert set(result.checked_citations) == {'R1', 'R2'}


def test_verifier_rejects_one_cent_discrepancy_and_bad_count_date_citation():
    verifier = DeterministicVerifier()
    receipts = _sample_receipts()
    bad_answer = (
        '2025-12-01 至 2026-01-31 支付金额为 450.01 元，共 5 单，占比 90.00% [R9]。'
    )
    result = verifier.verify(bad_answer, receipts)
    assert result.passed is False
    kinds = {issue.kind for issue in result.issues}
    assert {'ungrounded_amount', 'ungrounded_count', 'ungrounded_percent', 'ungrounded_date', 'invalid_citation', 'missing_citation'} <= kinds

    repair_prompt = result.build_repair_prompt(receipts)
    assert '[DETERMINISTIC_VERIFIER_FEEDBACK]' in repair_prompt
    assert '[R1]' in repair_prompt and '450.00元' in repair_prompt

    warned = attach_unverified_warning(bad_answer, result)
    assert '[UNVERIFIED_WARNING]' in warned


def test_verifier_flags_missing_citation_when_numeric_claims_present():
    verifier = DeterministicVerifier()
    receipts = _sample_receipts()
    result = verifier.verify('2026-01 支付金额为 450.00 元，共 3 单。', receipts)
    assert result.passed is False
    assert [i.kind for i in result.issues] == ['missing_citation']
