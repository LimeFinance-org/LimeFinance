"""dev 诊断：各指标按五分位的每笔 R（两段时期分开），以及成交分钟指标对“补仓 / 减仓”的影响。输出 data/diag.json"""
import json

import numpy as np
import pandas as pd

t = pd.read_parquet("data/dev_fills.parquet")
PRE = ["ret60", "ret1440", "dd1440", "qv_rel", "sigma_pct", "funding", "mkt_z15", "btc_z60", "breadth5",
       "oi_chg_1h", "oi_chg_24h", "top_ls", "glob_ls", "taker_ratio"]
POST = ["close_loc", "bounce", "vol_fill"]
out = {"pre": {}, "post": {}}
print("挂单时已知的指标：每笔 R 按五分位（低→高），两段时期；consistent = 两段时期 最高档−最低档 同号且都 ≥0.1")
for f in PRE:
    x = t.dropna(subset=[f])
    edges = x[f].quantile([0, .2, .4, .6, .8, 1]).to_numpy().copy(); edges[0] -= 1e-12; edges[-1] += 1e-12
    q = pd.cut(x[f], np.unique(edges), labels=False)
    tab = x.groupby([x.period, q]).R.mean().unstack().round(3)
    spread = (tab.iloc[:, -1] - tab.iloc[:, 0])
    cons = bool((np.sign(spread).nunique() == 1) and (spread.abs() >= 0.1).all())
    out["pre"][f] = {"edges": [round(float(e), 5) for e in edges], "by_period": tab.to_dict("index"), "consistent": cons}
    print(f"{f:12s} {'★' if cons else ' '} " + " | ".join(f"{p}: {list(r)}" for p, r in tab.iterrows()))
print("\n成交分钟收盘后的指标：各五分位里 原单 R / 下一分钟全平 R_exit_next / 加 1 份 R_add（只含活到下一分钟的单）")
a = t.dropna(subset=["R_exit_next"])
for f in POST:
    x = a.dropna(subset=[f]); q = pd.qcut(x[f], 5, labels=False, duplicates="drop")
    g = x.groupby([x.period, q])[["R", "R_exit_next", "R_add"]].mean().round(3)
    out["post"][f] = {"edges": [round(float(e), 4) for e in x[f].quantile([.2, .4, .6, .8])], "table": {f"{k[0]}|q{k[1]}": v for k, v in g.to_dict("index").items()}}
    print(f"\n{f} 分位点 {out['post'][f]['edges']}"); print(g.unstack(0).to_string())
print("\n活到下一分钟的单：", len(a), "原单 R", round(a.R.mean(), 3), "全平 R", round(a.R_exit_next.mean(), 3), "加仓 R", round(a.R_add.mean(), 3))
json.dump(out, open("data/diag.json", "w"), indent=1, ensure_ascii=False, default=str)
