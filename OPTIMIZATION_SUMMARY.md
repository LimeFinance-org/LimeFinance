# 严格回测与优化总结

结论：截至目前没有任何配置同时满足“100 个币每天至少 50 个信号、胜率至少 70%、净收益高”。所有结果都明确 `real_orders_allowed=false`，不建议接入实盘下单。

## 关键回测结果

| 轮次 | 数据/逻辑 | OOS 最大胜率 | OOS 最大净收益 | OOS 最高频率 | 结论 |
|---|---|---:|---:|---:|---|
| v2 round2 | 原始追加数据，4 天 | 48.1% | +40.6 | 104/天 | FAIL；边界低周期断档 |
| v2 round3 | 修复断档后的清洗数据，5 天 | 48.4% | +21.9 | 103.5/天 | FAIL |
| v3 | ADX、趋势持续、回踩确认，5 天 | 50.9% | -16.2 | 129.7/天 | FAIL |
| v4 | 低 ADX 区间反转/假突破，5 天 | 53.8% | +65.8 | 115.3/天 | FAIL |
| v5 | 假突破窗口和实体/成交量扩展，新时段 10h45m | 55.8% | +97.8 | 108.8/天 | 方向性改善，但窗口太短且胜率不达标 |
| v6 | 更强假突破确认，仅开发集探索 | 59.3% | +89.4 | 5.8/天 | 胜率提高但信号量崩溃，尚未进入 OOS |

v5 的最好配置并不是合格策略：55.8% 胜率、约 78/天、+97.8 个百分点；由于 OOS 只有 10 小时 45 分，不能当作长期收益证明。

## 已修复的实盘不吻合问题

- 旧 `s1` 回测使用当前 K 线收盘形成信号，却在同一根 K 线开盘成交，造成未来数据泄漏。修正为下一根连续 K 线开盘成交后，旧策略的胜率从约 78%/88% 降到约 20%/21%。
- 旧空头收益公式会夸大收益；已改为线性空头收益。
- 旧逻辑允许同一根 K 线止损后再次开仓，且没有正确处理跳空止损、同柱止盈止损优先级和成交费用。
- 原始低周期数据在开发/OOS边界存在断档；已从 Binance Vision 补齐 1m/3m/5m 共 300 个文件、14,803 根 K 线，并重新验证时间连续性。
- 新引擎已通过下一根开盘成交、高周期收盘对齐、空头收益和费用滑点单元测试。

## 可复核文件

- [旧 s1 审计目标：step24_cross_vs_state.py](C:\Users\baby\Desktop\LimeFinance\s1\step24_cross_vs_state.py)
- [旧 s1 导出目标：step25_export_trades.py](C:\Users\baby\Desktop\LimeFinance\s1\step25_export_trades.py)
- [v2 round2 报告](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v2_round2\results\FINAL_REPORT.md)
- [v2 round3 清洗数据报告](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v2_round3\results\FINAL_REPORT.md)
- [v3 报告](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v3\results\FINAL_REPORT.md)
- [v4 报告](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v4\results\FINAL_REPORT.md)
- [v5 报告](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v5\results\FINAL_REPORT.md)
- [v5 OOS 汇总](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v5\results\oos_summary.csv)
- [v6 开发集候选汇总](C:\Users\baby\Desktop\LimeFinance\strategy_systematic_v6_explore\results\selection_dev.csv)

在 1:1 固定止盈止损下，费用和滑点会进一步抬高盈亏平衡胜率；例如 1% 档成本后通常需要约 56% 以上胜率，15% 档也仍需约 50.4% 以上。当前独立 OOS 没有达到 70%，因此不能把开发集中的正收益当作稳定优势。
