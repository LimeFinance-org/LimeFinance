"""检验之后的事后分析（不是检验，不能据此宣称有效）：
1. 单边规则（只去掉大盘暴跌 mkt_z15 ≤ −6 的单）在各数据集上与原方案对比；
2. 全部 146 个币 2025–2026 合并（一起执行熔断）的组合表现；
3. 按币数递增的收益。
输出 mk/posthoc.json
"""
import json

import numpy as np
import pandas as pd

import mk_data as M
import mk_holdout as H
from pf_sim import breaker, simulate

S, E = "2025-01-01", "2026-10-31 23:59"
dev = pd.read_parquet(M.CACHE / "dev_fills.parquet"); dev["strategy"] = "WICK"
fr = json.loads((M.P.ROOT / "mk" / "frozen.json").read_text())
h3 = H.fills("holdout3", fr["holdout3_symbols"], S, E, M.market_panel()[["open_time", "mkt_z15"]]); h3["strategy"] = "WICK"
t21 = H.fills("time2021", M.P.ORIG, "2020-01-01", "2021-12-31 23:59", M.market_panel_2021()); t21["strategy"] = "WICK"
st = lambda x: {"n": int(len(x)), "avg_R": round(float(x.R.mean()), 3), "sum_R": round(float(x.R.sum()), 1),  # noqa: E731
                "dd_R": round(float(np.max(np.maximum.accumulate(np.concatenate([[0], np.cumsum(x.sort_values("exit_time").R.to_numpy())]))
                                           - np.concatenate([[0], np.cumsum(x.sort_values("exit_time").R.to_numpy())]))), 1),
                "worst_pct": round(float(x.net.min() * 100), 1)}
out = {"one_sided": {}}
sets = {"dev_86coins_2022_2026": dev, "holdout_time_2020_2021": t21, "holdout_60coins_2025_2026": h3}
for name, t in sets.items():
    b = breaker(t, 3, 240)
    out["one_sided"][name] = {"baseline_breaker": st(b), "breaker_and_skip_crash": st(b[b.mkt_z15 > -6]),
                              "skip_crash_then_breaker": st(breaker(t[t.mkt_z15 > -6], 3, 240)), "frozen_band_rule": st(M.apply_rule(t))}
    print(name, json.dumps(out["one_sided"][name]))
allc = pd.concat([dev[dev.entry_time >= S], h3], ignore_index=True)
jb = breaker(allc, 3, 240)
out["pooled_146_coins_2025_2026"] = {"trades": int(len(jb)), "avg_R": round(float(jb.R.mean()), 4),
                                     "coins_positive": f"{int((jb.groupby('symbol').R.sum() > 0).sum())}/{jb.symbol.nunique()}"}
for r in (0.0025, 0.005, 0.01):
    out["pooled_146_coins_2025_2026"][f"risk_{r:.2%}"] = {k: v for k, v in simulate(jb, {"WICK": r}, S, E).items()
                                                         if k in ("cagr_pct", "max_dd_pct", "worst_month_pct", "sharpe_monthly", "positive_months")}
print("pooled 146:", json.dumps(out["pooled_146_coins_2025_2026"]))
rng = np.random.default_rng(20261111); syms = np.array(sorted(allc.symbol.unique())); out["by_universe_size_risk_0.5pct"] = {}
for n in (12, 25, 50, 100, 146):
    res = []
    for _ in range(20 if n < 146 else 1):
        pick = set(rng.choice(syms, n, replace=False))
        r = simulate(breaker(allc[allc.symbol.isin(pick)], 3, 240), {"WICK": 0.005}, S, E)
        res.append((r["cagr_pct"], r["max_dd_pct"], r["trades"]))
    a = np.array(res)
    out["by_universe_size_risk_0.5pct"][n] = {"median_cagr_pct": round(float(np.median(a[:, 0])), 1), "cagr_p10_p90": [round(float(x), 1) for x in np.percentile(a[:, 0], [10, 90])],
                                              "median_dd_pct": round(float(np.median(a[:, 1])), 1), "median_trades": int(np.median(a[:, 2]))}
    print(n, out["by_universe_size_risk_0.5pct"][n])
json.dump(out, open(M.P.ROOT / "mk" / "posthoc.json", "w"), indent=1, ensure_ascii=False)
