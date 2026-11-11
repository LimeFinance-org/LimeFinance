"""dev 汇总（已用过的 86 个币，2022-03 → 2026-10）：原方案 vs 大盘区间过滤。输出 mk/dev_summary.json"""
import json

import numpy as np
import pandas as pd

import mk_data as M
from pf_sim import breaker, simulate

t = pd.read_parquet(M.CACHE / "dev_fills.parquet"); t["strategy"] = "WICK"


def st(x):
    x = x.sort_values("exit_time"); R = x.R.to_numpy(); eq = np.concatenate([[0], np.cumsum(R)])
    half = x.groupby(x.entry_time.dt.year.astype(str) + np.where(x.entry_time.dt.month <= 6, "H1", "H2")).R.sum()
    return {"trades": int(len(x)), "avg_R": round(float(R.mean()), 4), "sum_R": round(float(R.sum()), 1),
            "maxdd_R": round(float(np.max(np.maximum.accumulate(eq) - eq)), 1), "win_rate": round(float((x.net > 0).mean()), 3),
            "positive_half_years": f"{int((half > 0).sum())}/{len(half)}", "worst_trade_pct": round(float(x.net.min() * 100), 1)}


band = lambda lo, hi: t[(t.mkt_z15 > lo) & (t.mkt_z15 <= hi)]  # noqa: E731
grp = np.where((t.universe == "orig12") & (t.entry_time < "2025-01-01"), "orig12_2022-24", np.where(t.universe == "orig12", "orig12_2025-26", t.universe))
bins = pd.cut(t.mkt_z15, [-np.inf, -6, -3, -0.5, np.inf], labels=["<=-6", "-6~-3", "-3~-0.5", ">-0.5"])
base, rule = breaker(t, 3, 240), M.apply_rule(t)
out = {"all_fills": st(t), "baseline_breaker": st(base), "band_only": st(band(M.BAND_LO, M.BAND_HI)), "breaker_plus_band": st(rule),
       "avg_R_by_group_and_market_state": t.pivot_table(index=grp, columns=bins, values="R", aggfunc="mean", observed=False).round(3).to_dict("index"),
       "band_threshold_neighbourhood_sum_R": {str(lo): {str(hi): round(float(band(lo, hi).R.sum()), 1) for hi in (-1.5, -1, -0.5, 0, 0.5)}
                                              for lo in (-10, -8, -6, -5, -4)},
       "portfolio_risk_0.5pct_2025_2026": {"baseline": simulate(base, {"WICK": 0.005}, "2025-01-01", "2026-10-31 23:59"),
                                           "rule": simulate(rule, {"WICK": 0.005}, "2025-01-01", "2026-10-31 23:59")}}
json.dump(out, open(M.P.ROOT / "mk" / "dev_summary.json", "w"), indent=1, ensure_ascii=False, default=str)
for k in ("baseline_breaker", "breaker_plus_band"):
    print(k, out[k])
print({k: (v["cagr_pct"], v["max_dd_pct"]) for k, v in out["portfolio_risk_0.5pct_2025_2026"].items()})
