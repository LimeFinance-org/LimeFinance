"""dev 诊断（已用过的 86 个币）：挂单时的大盘状态能否区分好单和坏单。"""
import numpy as np
import pandas as pd

import mk_data as M

cache = M.CACHE / "dev_fills.parquet"
if cache.exists():
    t = pd.read_parquet(cache)
    t = M.attach(t.drop(columns=[c for c in t.columns if c.startswith(("btc_", "mkt_", "breadth"))]), M.market_panel())
else:
    t = M.fills(M.universes())
t.to_parquet(cache, index=False)
assert t.btc_z5.notna().mean() > 0.99, "大盘特征缺失"
print("fills", len(t), "avg R", round(t.R.mean(), 4), "sum R", round(t.R.sum(), 1))
same = t.groupby("entry_time").symbol.transform("size")
print("same-minute fills: share of trades in minutes with >=3 fills", round(float((same >= 3).mean()), 3),
      "| their avg R", round(float(t.R[same >= 3].mean()), 3), "| others", round(float(t.R[same < 3].mean()), 3))
for c in ["btc_z1", "btc_z5", "btc_z15", "btc_z60", "mkt_z1", "mkt_z5", "mkt_z15", "mkt_z60", "breadth5", "own_z5", "own_z15"]:
    q = pd.qcut(t[c], 5, duplicates="drop")
    g = t.groupby(q, observed=True).R.agg(["size", "mean", "sum"]).round(3)
    print(f"\n{c}: quintile edges {[round(float(x), 2) for x in t[c].quantile([.2, .4, .6, .8])]}")
    print("  n     ", g["size"].tolist()); print("  avg R ", g["mean"].tolist()); print("  sum R ", g["sum"].tolist())
