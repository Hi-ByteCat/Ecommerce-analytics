# 退款对账差额审计剧本（reconciliation_audit）

适用场景：管理员核查渠道退款账单与系统退款记录的差额明细、分类汇总异常订单。

推荐只读分析步骤：
1. 先调用 `list_reconciliations` 获取目标数据源的退款对账报告列表，确认目标账期的 `report_id`。
2. 调用 `get_reconciliation_detail` 拉取系统总额、渠道总额、总差额、已匹配笔数及差异明细。
3. 将差异明细按 `amount_mismatch`（金额不符）、`system_only`（仅系统/渠道漏单）、`channel_only`（仅渠道/幽灵多记）分类汇总，列出关键 `order_id` 与差额。
4. 严格引用整数分核验通过的金额与订单号，每条数据附带 `[R#]` 证据编号。
