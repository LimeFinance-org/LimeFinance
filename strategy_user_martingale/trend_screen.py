"""初筛（已用过的数据）：用户程序的 15m 趋势作插针过滤 + 组合层面单日亏损上限。需先运行 trend_tag.py。输出 artifacts/trend_screen.json"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_portfolio"))
import ls_core as L  # noqa: E402
from pf_sim import simulate  # noqa: E402

S, E = "2025-01-01", "2026-10-31 23:59"


def daily_stop(t, lim_r):
    """当日已平仓（平仓时间 ≤ 本笔开仓时间）的 R 合计 ≤ −lim_r 时，当天不再开新单。"""
    t = t.sort_values("entry_time"); keep = []
    for _, g in t.groupby(t.entry_time.dt.date):
        taken = []
        for r in g.itertuples():
            if sum(c.R for c in taken if c.exit_time <= r.entry_time) <= -lim_r:
                continue
            keep.append(r.Index); taken.append(r)
    return t.loc[keep]


def main():
    x = pd.read_parquet(ROOT / "artifacts" / "wick_fills_trend.parquet"); x["strategy"] = "WICK"
    grp = np.where(x.universe == "time2021", "2020-21 原12币", np.where(x.entry_time < "2025-01-01", "2022-24 原12币",
                   np.where(x.universe == "holdout5", "2025-26 83新币", "2025-26 206币")))
    b_all = pd.concat([L.apply_breaker(g) for _, g in x.assign(grp=grp).groupby("grp")])
    by_trend = {("多" if sd == 1 else "空"): b_all[b_all.side == sd].pivot_table(index="grp", columns="trend", values="R", aggfunc="mean").round(3).to_dict("index")
                for sd in (1, -1)}
    b = L.apply_breaker(x[(x.entry_time >= S) & (x.universe != "time2021")])
    c = {"多单": b[b.side == 1], "多单 + 15m 空头趋势": b[(b.side == 1) & (b.trend == -1)], "多空": b,
         "多单（空头趋势）+ 空单": b[((b.side == 1) & (b.trend == -1)) | (b.side == -1)]}
    c.update({k + " + 单日亏 ≥3R 停": daily_stop(v, 3.0) for k, v in list(c.items())})
    res = {}
    for k, t in c.items():
        res[k] = {"trades": int(len(t)), "per_day": round(len(t) / 669, 2), "avg_R": round(float(t.R.mean()), 3), "sum_R": round(float(t.R.sum()), 1),
                  **{f"risk_{r:.1%}": {q: v for q, v in simulate(t, {"WICK": r}, S, E).items() if q in ("cagr_pct", "max_dd_pct", "worst_month_pct")}
                     for r in (0.005, 0.01)}}
        print(k, res[k])
    (ROOT / "artifacts" / "trend_screen.json").write_text(json.dumps({"avg_R_by_side_period_trend": by_trend, "portfolio_2025_2026": res},
                                                                     indent=1, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
