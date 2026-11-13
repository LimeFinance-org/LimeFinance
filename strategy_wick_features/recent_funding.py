"""2026 年 10 月资金费率套利（现货多 + 永续空，或反过来）能收多少：只用 10 月的已结算资金费率，算整月的累计费率。
三种做法：只做 BTC/ETH；每天按“过去 3 天累计费率”选最高的 5 个币（前一天收盘时已知，不用未来数据）；
费率为负时反向（需要借币做空现货，成本另计，这里只给参考）。不计现货是否可做空、借币利息、仓位调换手续费在下面单独扣。"""
import json
from pathlib import Path

import pandas as pd

D = Path(__file__).resolve().parent / "data" / "recent"
rows = []
for p in D.glob("*_funding.csv"):
    f = pd.read_csv(p); f["time"] = pd.to_datetime(f.time.astype("int64"), unit="ms"); f["sym"] = p.name.split("_")[0]
    rows.append(f)
f = pd.concat(rows); f = f[(f.time >= "2026-10-01") & (f.time < "2026-11-01")]
daily = f.groupby(["sym", f.time.dt.date]).rate.sum().unstack(0).fillna(0.0)       # 每天每币累计费率
tot = daily.sum()
out = {"coins": int(len(tot)), "BTC_month_pct": round(tot.get("BTCUSDT", float("nan")) * 100, 3), "ETH_month_pct": round(tot.get("ETHUSDT", float("nan")) * 100, 3),
       "median_coin_month_pct": round(float(tot.median() * 100), 3), "share_positive": round(float((tot > 0).mean()), 2)}
# 每天按过去 3 天累计费率选前 5 个（只做正费率：现货多 + 永续空），持有一天
trail = daily.rolling(3).sum().shift(1)
earn, picks_changed, prev = [], 0, set()
for d in daily.index[3:]:
    top = trail.loc[d].nlargest(5); top = top[top > 0]
    cur = set(top.index); picks_changed += len(cur - prev); prev = cur
    earn.append(daily.loc[d, list(cur)].mean() if cur else 0.0)
gross = float(pd.Series(earn).sum())
cost = picks_changed / 5 * 0.0030          # 每换一个币：现货 + 永续开平各一次，约 0.3% 名义
out.update(top5_days=len(earn), top5_gross_pct=round(gross * 100, 2), top5_switches=picks_changed, top5_cost_pct=round(cost * 100, 2),
           top5_net_pct_of_notional=round((gross - cost) * 100, 2), top5_net_pct_of_capital=round((gross - cost) / 2 * 100, 2))
print(json.dumps(out, ensure_ascii=False, indent=1))
json.dump(out, open(Path(__file__).resolve().parent / "artifacts" / "recent_funding.json", "w"), ensure_ascii=False, indent=1)
