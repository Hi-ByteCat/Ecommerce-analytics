# 退款激增与跨月退款诊断剧本（refund_spike_diagnosis）

适用场景：退款金额异常升高、需要区分当期退款与跨月退款，并定位主要来源地区或渠道。

推荐只读分析步骤：
1. 调用 `query_metric`（`metric='refund_amount'`）对比当前期与前期退款总额（注意退款口径按退款发生日统计）。
2. 调用 `breakdown_metric`（`metric='refund_amount'`，分别按 `region` 与 `channel`）拆解退款增量来源。
3. 必要时调用 `get_overview` 查看近月支付与退款趋势，判断是否存在前期订单在当期集中退款的跨月特征。
4. 若为管理员且需核对对账差额，可进一步联动对账工具；最终结论严禁编造数字，全部引用 `[R#]`。
