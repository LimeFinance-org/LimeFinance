# 封存期一次性测试报告

## 结论：未通过

| 方案 | 收益 | 最大回撤 | 强平 | 门槛 |
|---|---|---|---|---|
| C1 主方案（1.5x，全复利） | **−2.86%**（1,000 → 971.39） | 11.47% | 0 | 净收益 > 0 **未通过**；回撤、强平、单月门槛通过 |
| C1 滑点 × 2 | −3.79% | 11.54% | 0 | 未通过 |
| C3（半复利） | −2.77%（含划出 9.2） | 11.29% | 0 | 未通过 |

- 月末权益（C1）：8 月 973、9 月 924、10 月 961、11-05 971。亏损主要发生在 8–9 月；资金费净收入 +70.1，手续费 8.8，价格腿约 −90。
- **数据缺陷披露**：Binance Vision 缺少 2026-10-28 全部合约的日线，按时点币池在 10-29 ~ 10-31 变为空，策略在这三天被迫清仓、11-01 重新建仓。该缺陷只出现在封存期（已扫描 2022 年以来所有日期）。
  补齐日线（官方接口）后做了一次**事后诊断**（不作为封存期证据、未据此调参）：C1 −1.72%（1,000 → 982.76），最大回撤 11.47%，0 强平。结论不变。
- 另：11 月的资金费月度文件尚未发布，11-01 ~ 11-05 缺资金费数据（对套利策略偏保守）。
- 统计含义：该策略开发期年化约 19%、夏普约 1.2，对应 3 个月收益的标准差约 8%；−3% 大约落在期望值下方 1 个标准差，**3 个月的样本既不能证明策略有效，也不足以证伪**。按协议，封存期已用掉，不能再在它上面调参。

---

- 运行时间（UTC）：2026-11-06T19:15:35+00:00
- 代码提交：`2817299e20262de420c697f197b9642cb2368185`
- 区间：2026-08-15 → 2026-11-05，初始 1,000 USDT
- 数据摘要（SHA-256）：
  - `universe.parquet`: `40f6f26571a938cd52a5e1adfa36ae05c431eb6765a014f948df28fdfcb2f0ca`
  - `listing_dates.parquet`: `fdeab2d20a044185b00fba89e5460320d5025b88c7daba8eb1236067e17ed221`
  - `minute_plan.parquet`: `9a36533251ae726a2dca709ecf00a32b0a0db5c6d5b2b2da49dde9d38a6896fa`
  - `manifests/klines_1m.json`: `b783bc07c0f993e9323c93eb0bb1abfe16cb1375f9b1e401d676814d98ffcb15`
  - `manifests/markPriceKlines_1m.json`: `7f7b25dce18c4736e5ea246e110e942857b01684a9c3a989dcc2f56578899303`
  - `manifests/klines_1d.json`: `557587ed085d3fbf29244296eecbc21cc1830bff37e52a7c4dddfded2a8468e9`
  - `manifests/fundingRate.json`: `0537783e1667cc447509fbe267b29797271c398ee6bc8f99ac5c1cb5df95df77`
  - `manifests/gapfill.json`: `86aad94c6eb741d3488bbd07166c4781a6ac93f7d31837d720f7621909787e44`

## C1 (primary): 1.5x, full compounding

```json
{
 "params": {
  "lookback": 14,
  "frac": 0.3,
  "every": 7,
  "inv_vol": true,
  "gross": 1.5,
  "rebalance_band": 0.2,
  "compounding": "full",
  "end_day": "2026-11-04",
  "slip_mult": 1.0,
  "record_every": 1
 },
 "final_equity": 971.39,
 "return_%": -2.86,
 "max_drawdown_%": 11.47,
 "trades": 256,
 "liquidated": false,
 "fees": 8.84,
 "funding": -70.11,
 "withdrawn": 0.0,
 "rejections": {
  "below_min_notional": 928,
  "no_bar": 2
 },
 "win_%": 48.0,
 "profit_factor": 0.789,
 "worst_trade": -37.4,
 "best_trade": 54.82,
 "median_hold_min": 10080.0,
 "exit_reasons": {
  "carry_rebalance": 256
 },
 "monthly_equity": [
  [
   "2026-08",
   973.13
  ],
  [
   "2026-09",
   924.14
  ],
  [
   "2026-10",
   961.39
  ],
  [
   "2026-11",
   971.39
  ]
 ]
}
```

## C1 stress: 2x slippage

```json
{
 "params": {
  "lookback": 14,
  "frac": 0.3,
  "every": 7,
  "inv_vol": true,
  "gross": 1.5,
  "rebalance_band": 0.2,
  "compounding": "full",
  "end_day": "2026-11-04",
  "slip_mult": 2.0,
  "record_every": 1
 },
 "final_equity": 962.14,
 "return_%": -3.79,
 "max_drawdown_%": 11.54,
 "trades": 259,
 "liquidated": false,
 "fees": 8.84,
 "funding": -70.0,
 "withdrawn": 0.0,
 "rejections": {
  "below_min_notional": 926,
  "no_bar": 2
 },
 "win_%": 48.3,
 "profit_factor": 0.843,
 "worst_trade": -37.43,
 "best_trade": 54.55,
 "median_hold_min": 10080.0,
 "exit_reasons": {
  "carry_rebalance": 259
 },
 "monthly_equity": [
  [
   "2026-08",
   971.79
  ],
  [
   "2026-09",
   920.84
  ],
  [
   "2026-10",
   956.63
  ],
  [
   "2026-11",
   962.14
  ]
 ]
}
```

## C3: 1.5x, half of profit withdrawn

```json
{
 "params": {
  "lookback": 14,
  "frac": 0.3,
  "every": 7,
  "inv_vol": true,
  "gross": 1.5,
  "rebalance_band": 0.2,
  "compounding": "half",
  "end_day": "2026-11-04",
  "slip_mult": 1.0,
  "record_every": 1
 },
 "final_equity": 972.31,
 "return_%": -2.77,
 "max_drawdown_%": 11.29,
 "trades": 259,
 "liquidated": false,
 "fees": 8.76,
 "funding": -69.66,
 "withdrawn": 9.2,
 "rejections": {
  "below_min_notional": 926,
  "no_bar": 2
 },
 "win_%": 48.3,
 "profit_factor": 0.779,
 "worst_trade": -37.38,
 "best_trade": 54.54,
 "median_hold_min": 10080.0,
 "exit_reasons": {
  "carry_rebalance": 259
 },
 "monthly_equity": [
  [
   "2026-08",
   973.12
  ],
  [
   "2026-09",
   925.21
  ],
  [
   "2026-10",
   963.16
  ],
  [
   "2026-11",
   972.31
  ]
 ]
}
```
