# v2 最终检验：两组从未查看的数据

冻结配置：{'tf': '4h', 'entry': 'M_align', 'stop': 'ema80', 'htf': 'none', 'be': 0.0}（止盈固定 = 3 × 止损距离；每笔风险 0.5%）

## 时间留出：原 12 个币 2020-07 → 2021-12

| 门槛 | 结果 |
|---|---|
| 交易数 ≥ 100 | 通过 |
| 平均 R ≥ 0.05 | 通过 |
| Profit Factor ≥ 1.15 | 通过 |
| 最大回撤 ≤ 30.0% | 通过 |
| 盈利币种占比 ≥ 60% | 通过 |
| 平均 R 比反向对照高 ≥ 0.1 | 通过 |

**通过**

| 指标 | 数值 |
|---|---|
| trades | 415 |
| trades_per_month | 23.0 |
| tp_rate | 0.294 |
| win_rate | 0.3639 |
| avg_R | 0.2371 |
| avg_cost_R | 0.0215 |
| realized_payoff | 2.367 |
| avg_win_R | 2.493 |
| avg_loss_R | -1.053 |
| profit_factor | 1.354 |
| portfolio_net_return_pct | 49.2 |
| portfolio_max_drawdown_pct | 14.39 |
| portfolio_net_excl_top10_pct | 33.68 |
| max_consecutive_losses | 14 |
| median_stop_pct | 7.974 |
| median_hold_hours | 110.0 |

反向对照：平均 R -0.1585，组合 -32.57%

按平仓方式：{'forced_end': {'n': 10, 'sum_R': 9.4}, 'stop': {'n': 256, 'sum_R': -274.2}, 'stop_gap': {'n': 1, 'sum_R': -1.1}, 'timeout': {'n': 26, 'sum_R': 12.7}, 'tp': {'n': 122, 'sum_R': 351.5}}

多：{'trades': 285, 'avg_R': 0.3741, 'pnl_pct': 53.31}  空：{'trades': 130, 'avg_R': -0.0632, 'pnl_pct': -4.11}

分币种：{'ADAUSDT': 13.45, 'AVAXUSDT': 0.17, 'BNBUSDT': 6.91, 'BTCUSDT': 5.95, 'DOGEUSDT': 1.41, 'DOTUSDT': 1.11, 'ETHUSDT': 4.67, 'LINKUSDT': 0.93, 'LTCUSDT': 8.3, 'SOLUSDT': 7.18, 'TRXUSDT': 0.17, 'XRPUSDT': -1.05}

分季度：{'2020Q3': 3.95, '2020Q4': 1.26, '2021Q1': 8.54, '2021Q2': 1.38, '2021Q3': 17.25, '2021Q4': 12.1, '2022Q1': 4.71}

## 币种留出：14 个新币 2025-01 → 2026-10

| 门槛 | 结果 |
|---|---|
| 交易数 ≥ 100 | 通过 |
| 平均 R ≥ 0.05 | 未通过 |
| Profit Factor ≥ 1.15 | 未通过 |
| 最大回撤 ≤ 30.0% | 未通过 |
| 盈利币种占比 ≥ 60% | 未通过 |
| 平均 R 比反向对照高 ≥ 0.1 | 未通过 |

**未通过**

| 指标 | 数值 |
|---|---|
| trades | 698 |
| trades_per_month | 31.8 |
| tp_rate | 0.2163 |
| win_rate | 0.298 |
| avg_R | 0.0115 |
| avg_cost_R | 0.028 |
| realized_payoff | 2.394 |
| avg_win_R | 2.437 |
| avg_loss_R | -1.018 |
| profit_factor | 1.016 |
| portfolio_net_return_pct | 4.02 |
| portfolio_max_drawdown_pct | 51.12 |
| portfolio_net_excl_top10_pct | -11.16 |
| max_consecutive_losses | 26 |
| median_stop_pct | 6.475 |
| median_hold_hours | 90.7 |

反向对照：平均 R -0.0875，组合 -28.82%

按平仓方式：{'forced_end': {'n': 18, 'sum_R': 3.5}, 'stop': {'n': 476, 'sum_R': -493.9}, 'stop_gap': {'n': 2, 'sum_R': -2.1}, 'timeout': {'n': 51, 'sum_R': 51.2}, 'tp': {'n': 151, 'sum_R': 449.4}}

多：{'trades': 268, 'avg_R': -0.217, 'pnl_pct': -29.07}  空：{'trades': 430, 'avg_R': 0.1539, 'pnl_pct': 33.1}

分币种：{'AAVEUSDT': 4.54, 'APTUSDT': -4.32, 'ARBUSDT': 6.9, 'ATOMUSDT': 0.18, 'BCHUSDT': -0.51, 'ETCUSDT': -4.19, 'FILUSDT': -2.45, 'ICPUSDT': 0.69, 'INJUSDT': 8.49, 'NEARUSDT': 2.44, 'OPUSDT': -1.39, 'SUIUSDT': -4.21, 'UNIUSDT': 5.25, 'XLMUSDT': -7.4}

分季度：{'2025Q1': 11.64, '2025Q2': -6.92, '2025Q3': -20.46, '2025Q4': 23.39, '2026Q1': 3.15, '2026Q2': -9.77, '2026Q3': 8.32, '2026Q4': -5.32}

**总结论：未通过**
