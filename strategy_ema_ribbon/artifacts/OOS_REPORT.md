# OOS 报告：EMA 34/60/80/200 均线带 + 3:1 盈亏比（冻结后一次性运行）

- 区间 2025-01-01 → 2026-10-31 23:59，12 个币；配置：4h / R1_align / 止损 atr3；止盈 = 3 × 止损距离
- 每笔风险 0.5% 总资金，单笔名义上限 1 倍，不复利；止损止盈在 1 分钟数据上判定

## 预登记门槛

| 门槛 | 结果 |
|---|---|
| 组合净收益 > 0 | 未通过 |
| 扣成本后平均 R > 0 | 未通过 |
| Profit Factor ≥ 1.1 | 未通过 |
| 最大回撤 ≤ 35% | 通过 |
| 交易数 ≥ 200 | 通过 |
| 平均 R 比反向对照高 ≥ 0.1 | 未通过 |
| ≥ 7/12 币种净收益为正 | 未通过 |

**结论：未通过**

## 结果

| 指标 | 数值 |
|---|---|
| trades | 635 |
| trades_per_day | 0.95 |
| win_rate | 0.1575 |
| avg_R | -0.0061 |
| avg_R_gross | 0.0306 |
| avg_cost_R | 0.0296 |
| profit_factor | 0.99 |
| portfolio_net_return_pct | -1.94 |
| portfolio_max_drawdown_pct | 25.39 |
| portfolio_net_excl_top10_pct | -16.98 |
| median_stop_pct | 6.2 |
| median_hold_hours | 150.1 |
| max_consecutive_losses | 18 |
| worst_trade_R | -1.28 |
| best_trade_R | 3.04 |

反向对照（同入场点反向）：{'trades': 579, 'trades_per_day': 0.87, 'win_rate': 0.0984, 'avg_R': -0.0816, 'avg_R_gross': -0.0528, 'avg_cost_R': 0.0284, 'portfolio_net_return_pct': -23.63, 'portfolio_max_drawdown_pct': 28.87, 'profit_factor': 0.873}

按平仓方式的 R：{'forced_end': {'size': 21.0, 'mean': 0.403, 'sum': 8.466}, 'stop': {'size': 377.0, 'mean': -1.038, 'sum': -391.335}, 'stop_gap': {'size': 1.0, 'mean': -1.029, 'sum': -1.029}, 'timeout': {'size': 136.0, 'mean': 0.612, 'sum': 83.243}, 'tp': {'size': 100.0, 'mean': 2.968, 'sum': 296.783}}

滞后（入场时波段已走过比例，中位数）：{'all': 0.628, 'winners': 0.357}

多：{'trades': 275, 'win_rate': 0.1891, 'avg_R': -0.0188, 'pnl_pct': -2.58}  空：{'trades': 360, 'win_rate': 0.1333, 'avg_R': 0.0036, 'pnl_pct': 0.64}

分币种：{'ADAUSDT': {'trades': 49, 'win_rate': 0.2245, 'avg_R': 0.1511, 'pnl_pct': 3.7}, 'AVAXUSDT': {'trades': 53, 'win_rate': 0.0943, 'avg_R': -0.1418, 'pnl_pct': -3.76}, 'BNBUSDT': {'trades': 51, 'win_rate': 0.2157, 'avg_R': 0.1809, 'pnl_pct': 4.61}, 'BTCUSDT': {'trades': 51, 'win_rate': 0.1373, 'avg_R': -0.0287, 'pnl_pct': -0.73}, 'DOGEUSDT': {'trades': 55, 'win_rate': 0.2182, 'avg_R': 0.2433, 'pnl_pct': 6.69}, 'DOTUSDT': {'trades': 55, 'win_rate': 0.1455, 'avg_R': -0.0241, 'pnl_pct': -0.66}, 'ETHUSDT': {'trades': 57, 'win_rate': 0.1579, 'avg_R': -0.0622, 'pnl_pct': -1.77}, 'LINKUSDT': {'trades': 47, 'win_rate': 0.2128, 'avg_R': 0.196, 'pnl_pct': 4.61}, 'LTCUSDT': {'trades': 55, 'win_rate': 0.0909, 'avg_R': -0.1862, 'pnl_pct': -5.12}, 'SOLUSDT': {'trades': 51, 'win_rate': 0.098, 'avg_R': -0.1775, 'pnl_pct': -4.53}, 'TRXUSDT': {'trades': 59, 'win_rate': 0.1695, 'avg_R': -0.0771, 'pnl_pct': -2.27}, 'XRPUSDT': {'trades': 52, 'win_rate': 0.1346, 'avg_R': -0.104, 'pnl_pct': -2.71}}

分季度：{'2025Q1': -10.28, '2025Q2': -2.3, '2025Q3': 4.14, '2025Q4': 10.65, '2026Q1': -9.82, '2026Q2': 2.54, '2026Q3': 2.66, '2026Q4': 0.47}

## 其它周期 / 入场方式（同止损方式，仅报告）

| 配置 | 交易数 | 平均 R | 组合净 % | 回撤 % |
|---|---|---|---|---|
| 15m|R1_align|atr3 | 9927 | -0.1269 | -594.63 | 637.05 |
| 15m|R2_pullback|atr3 | 8021 | -0.1284 | -489.64 | 507.64 |
| 15m|R3_early|atr3 | 6987 | -0.1426 | -479.2 | 491.88 |
| 1h|R1_align|atr3 | 2518 | -0.0662 | -83.04 | 115.24 |
| 1h|R2_pullback|atr3 | 2012 | -0.0995 | -100.01 | 104.31 |
| 1h|R3_early|atr3 | 1726 | -0.0966 | -83.1 | 87.66 |
| 4h|R2_pullback|atr3 | 490 | 0.0655 | 16.06 | 15.42 |
| 4h|R3_early|atr3 | 429 | 0.0351 | 7.54 | 18.55 |
