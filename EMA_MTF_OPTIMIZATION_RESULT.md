# EMA/MTF 严格优化结果

本轮实验目录：`strategy_ema_mtf_research`。

## 实验设计

- 数据：`kline_rolling_round5_day1` 的 1m、3m、5m、15m 连续 K 线。
- 币池：开发段信息筛选的 100 个币。
- 时间：2026-07-05 13:15 UTC 至 2026-08-10 00:00 UTC，按时间一分为二；前半段开发，后半段冻结 OOS。
- 配置：15,120 组，覆盖同周期/跨周期 EMA34、60、80、200 排列、交叉、回踩、斜率确认，以及 1%、3%、5%、10%、15% 的 1:1 止盈止损。
- 执行：收盘产生信号，下一根 K 线开盘成交；每边 5bp 手续费、1bp 滑点；止损优先、跳空按更差开盘价成交、同一币种/配置不重叠且不允许同 bar 重入。

## 冻结 OOS 结果

- 候选数：15。
- 净和为正：2/15。
- 最高胜率：53.49%。
- 最高净和：46.01 个百分点。
- 平均每天达到 50 笔：13/15；按每天最低 50 笔：12/15。
- 胜率达到 70%：0/15。
- 净和达到 100 个百分点：0/15。
- 同时满足全部目标：0/15。
- `real_orders_allowed=false`。

详细逐候选表见 [FINAL_REPORT.md](C:\Users\baby\Desktop\LimeFinance\strategy_ema_mtf_research\results\FINAL_REPORT.md)。

## 多信号排序实验

在独立目录 [strategy_ranked_research](C:\Users\baby\Desktop\LimeFinance\strategy_ranked_research) 中，使用 3m 入场、15m EMA 趋势、开发段训练排序模型，并每天严格选取 50 个不重叠信号。冻结 OOS 的选中组合为 5%/5%、持仓上限 1 小时，18 天每天最低 50 个信号，胜率 54.44%，净和 +268.32 个百分点。线性模型优于受限树模型，但仍未达到 70% 胜率；因此仍不能实盘放行。

随后从 Binance Vision 新增并严格审计了 2026-08-10 至 2026-08-11 的独立 OOS 日。原冻结模型胜率 38.00%、净和 -24.87；按规则用此前历史滚动再训练后胜率 42.00%、净和 -15.62。该新窗口进一步证明模型未跨市场状态稳定复现，不能宣称达到目标。

按日分组的 LambdaRank 排序模型是本轮最接近目标的变体：新 OOS 每天 50 个信号，胜率 66.00%，净和 +11.68，但仍未达到 70%/100% 双门槛，继续保持不可实盘放行。

补测 15m 趋势 + 5m 入场的 LambdaRank 版本后，新 OOS 胜率为 50.00%，净和 -7.44；没有优于 3m 入场版本。
## Latest independent optimization and real-time audit (2026-08-11)

The additional MTF, target-hit, recent-window, richer-feature, and chronological-selection experiments did not meet the acceptance target. The strongest fresh-day diagnostic win rate was 70% for the 5%/1-hour and 15%/1-hour predefined grid cells, but net was only +18.27 and +11.55 percentage points. The best fresh-day net was +23.13 points at 56% win rate. The development-selected 5m+15m MTF model fell to 42% win rate and -11.23 points on the fresh day.

An important execution audit found that selecting the highest 50 scores after seeing the full UTC day is not a live scheduling rule. A chronological threshold-only selector using historical scores was added under `strategy_ranked_research/causal_selection.py`; at thresholds that maintained at least 50 signals/day in development validation, the minimum win rate was about 40%–42.67% and minimum net was negative.

Therefore no strategy is approved for live orders. See `strategy_ranked_research/results/FINAL_REPORT.md` and `strategy_ranked_mtf/results/FINAL_REPORT.md` for the complete evidence.

## Strict causal follow-up (2026-08-12)

### All-bar cross-sectional continuation (2026-08-12)

An independent scheduler evaluated every completed 15-minute close using only
completed 15m EMA 34/60/80/200 trend data and causal 3m entry features. It
entered at the next 3m open, applied the existing fee/slippage model, and
blocked overlapping positions per symbol. Historical score thresholds were
calibrated only before each validation fold.

The best frequency-qualified development rows reached 50 signals/day, but the
best minimum win rate was 48.00% and every frequency-qualified row had negative
minimum net. The frozen development-selected configuration produced 44.89% win
rate, -75.65 net percentage points, and exactly 50/day on the untouched old OOS
window. Evidence is in
`strategy_aux_ranked/results_allbar/selection.json`; it does not authorize live
orders.

The auxiliary-rich `rank_xendcg` result was re-evaluated with a real-time chronological selector. Its 50-trade/86%/84.05-point `round6` result came from selecting the complete day's top 50 after the fact; it is not a live scheduling rule. On the prior 17.7-day OOS window the chronological selector reached only 55.8% wins at 50/day and remained net negative.

Three purged development-fold searches then tested auxiliary versus 100-symbol-only training, hard 15m/5m/EMA filters, short-only execution, same-timestamp percentile features, and completed-BTC 3m/15m regime features. The best frequency-qualified causal development result was 55.78% mean win rate, 52.67% minimum win rate, +19.05 mean net percentage points, +15.77 minimum net, at 50/day. No tested candidate met 70% win rate and strong net profit. `real_orders_allowed=false` remains in force. Detailed evidence: `strategy_aux_ranked/results/FINAL_REPORT.md`.
