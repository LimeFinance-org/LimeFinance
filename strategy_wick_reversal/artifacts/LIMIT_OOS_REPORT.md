# OOS 报告：挂限价单接下插针（只做多），冻结后一次性运行

- 区间 2025-01-01 → 2026-10-31 23:59，12 个币，1 分钟 K 线；每币 1/12 资金、1 倍名义、不复利
- 主配置：每分钟在 收盘价×(1 − 24σ) 挂买单（只对下一分钟有效）；止盈 0.8×针深，止损 1.0×针深，最长 120 分钟

## 预登记门槛

| 门槛 | 结果 |
|---|---|
| 组合净收益 > 0 | 通过 |
| Profit Factor ≥ 1.2 | 通过 |
| 最大回撤 ≤ 10% | 通过 |
| 交易数 ≥ 150 | 通过 |
| 加重成本后净收益 > 0 | 通过 |
| ≥ 7/12 币种净收益为正 | 通过 |
| 针深关系重现：每笔净收益 40σ ≥ 24σ ≥ 16σ | 未通过 |

**结论：未通过**

## 主配置结果

| 指标 | 数值 |
|---|---|
| trades | 202 |
| trades_per_day | 0.3 |
| win_rate | 0.6139 |
| avg_net_pct | 0.3793 |
| pessimistic_avg_net_pct | 0.3332 |
| avg_win_pct | 2.025 |
| avg_loss_pct | -2.236 |
| profit_factor | 1.439 |
| portfolio_net_return_pct | 6.38 |
| pessimistic_portfolio_net_pct | 5.61 |
| portfolio_max_drawdown_pct | 5.92 |
| t_by_day | 1.24 |
| worst_trade_pct | -13.09 |
| worst_day_portfolio_pct | -3.25 |
| portfolio_net_excl_top10_pct | 1.17 |
| max_consecutive_losses | 11 |
| median_hold_minutes | 6.0 |
| symbols_positive | 10 |

分币种：{'ADAUSDT': {'trades': 14, 'win_rate': 0.6429, 'sum_net_pct': 3.79}, 'AVAXUSDT': {'trades': 14, 'win_rate': 0.6429, 'sum_net_pct': -7.81}, 'BNBUSDT': {'trades': 12, 'win_rate': 0.8333, 'sum_net_pct': 11.05}, 'BTCUSDT': {'trades': 11, 'win_rate': 0.6364, 'sum_net_pct': 1.13}, 'DOGEUSDT': {'trades': 23, 'win_rate': 0.7391, 'sum_net_pct': 23.27}, 'DOTUSDT': {'trades': 9, 'win_rate': 0.7778, 'sum_net_pct': 12.34}, 'ETHUSDT': {'trades': 21, 'win_rate': 0.619, 'sum_net_pct': 17.2}, 'LINKUSDT': {'trades': 10, 'win_rate': 0.5, 'sum_net_pct': 0.18}, 'LTCUSDT': {'trades': 16, 'win_rate': 0.6875, 'sum_net_pct': 22.76}, 'SOLUSDT': {'trades': 15, 'win_rate': 0.6, 'sum_net_pct': 3.33}, 'TRXUSDT': {'trades': 40, 'win_rate': 0.4, 'sum_net_pct': -13.42}, 'XRPUSDT': {'trades': 17, 'win_rate': 0.6471, 'sum_net_pct': 2.79}}

分季度：{'2025Q1': 1.67, '2025Q2': 0.65, '2025Q3': 0.26, '2025Q4': 0.13, '2026Q1': 0.98, '2026Q2': 0.23, '2026Q3': 0.93, '2026Q4': 1.54}

平仓原因：{'tp': 97, 'stop': 45, 'timeout': 41, 'stop_fillbar': 19}

## 各针深（只做多，仅报告）

| 针深 σ | 交易数 | 胜率 | 每笔净 % | 加重成本后 % | 组合净 % | 按天 t | 盈利币种 |
|---|---|---|---|---|---|---|---|
| 16 | 563 | 0.5755 | 0.0674 | 0.0149 | 3.16 | 0.46 | 8 |
| 20 | 336 | 0.5774 | 0.1473 | 0.0997 | 4.12 | 0.69 | 7 |
| 24 | 202 | 0.6139 | 0.3793 | 0.3332 | 6.38 | 1.24 | 10 |
| 28 | 137 | 0.6058 | 0.2101 | 0.1621 | 2.4 | 0.38 | 6 |
| 32 | 100 | 0.61 | -0.0518 | -0.1012 | -0.43 | -0.06 | 6 |
| 40 | 51 | 0.5882 | -0.9903 | -1.0444 | -4.21 | -0.61 | 5 |
| 48 | 32 | 0.5625 | -1.6723 | -1.728 | -4.46 | -0.61 | 3 |

做空一侧（同配置，仅报告）：{'trades': 124, 'win_rate': 0.5081, 'avg_net_pct': -0.6364, 'portfolio_net_return_pct': -6.58}

成交需多穿过 0.1%（仅报告）：{'trades': 175, 'win_rate': 0.5486, 'avg_net_pct': 0.2363, 'portfolio_net_return_pct': 3.45}

## 审计补充（OOS 运行后追加，不改变任何结果）

- 最差的几笔都在 2025-10-10 21:14–21:20 UTC：AVAX −13.1%、ADA −9.3%、LTC −6.5%、XRP −5.8%、DOGE −5.7%；当天 22 笔合计 −39.0%（逐笔相加）。
- 同一天成交 ≥5 笔的日子合计 −5.6%，其它日子合计 +82.2%（逐笔相加）；有成交的 78 天里 67.9% 为正。
- 深针（32σ 以上）在样本外主要只在全市场暴跌时成交，因此为负，针深关系未重现。
