"""dev（2022-02 → 2024-12）网格：周期 × 入场规则 × 止损方式，6 个半年折；同时量化滞后、做反方向对照。
选择规则见 ema_config.py（预先登记）。输出 artifacts/dev_grid.json、artifacts/dev_lag.json
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

import ema_config as E
import ema_data as D
from ema_backtest import lag, run, summarize


def main():
    E.ARTIFACT_DIR.mkdir(exist_ok=True)
    trades = {}; lagstat = {}
    for sym in E.SYMBOLS:
        m1 = D.load_1m(sym); fund = D.funding(sym)
        for tf, mins in E.TIMEFRAMES.items():
            b = D.indicators(D.resample(m1, mins)); sig = D.signals(b)
            for rule in E.RULES:
                for st in E.STOPS:
                    tr = run(sym, m1, b, sig[rule], st, E.DEV_START, E.DEV_END, mins, fund)
                    if len(tr) == 0:
                        continue
                    tr["tf"] = tf; tr["rule"] = rule; tr["stop"] = st
                    if st == "atr1.5":
                        tr["lag"] = lag(b, tr)
                        mir = run(sym, m1, b, sig[rule], st, E.DEV_START, E.DEV_END, mins, fund, side_override=-sig[rule])
                        trades.setdefault((tf, rule, "mirror"), []).append(mir)
                    trades.setdefault((tf, rule, st), []).append(tr)
        print(sym, "done", flush=True)
    rows = {}
    for (tf, rule, st), parts in trades.items():
        tr = pd.concat(parts, ignore_index=True)
        if st == "mirror":
            s = summarize(tr, E.DEV_START, E.DEV_END)
            lagstat.setdefault(f"{tf}|{rule}", {})["mirror_avg_R"] = s["avg_R"]
            continue
        fs = [summarize(tr[(tr.entry_time >= a) & (tr.entry_time <= b)], a, b) for a, b in E.DEV_FOLDS]
        allf = summarize(tr, E.DEV_START, E.DEV_END, full=True)
        nets = [f.get("portfolio_net_return_pct", 0) or 0 for f in fs]; nt = [f.get("trades", 0) for f in fs]
        sc = [f["portfolio_net_return_pct"] / max(f["portfolio_max_drawdown_pct"], 2.0) if f.get("trades") else -10.0 for f in fs]
        rows[(tf, rule, st)] = {
            "tf": tf, "rule": rule, "stop": st, "fold_trades": nt, "fold_net_pct": nets,
            "fold_maxdd_pct": [f.get("portfolio_max_drawdown_pct") for f in fs], "fold_avg_R": [f.get("avg_R") for f in fs],
            "median_score": round(float(np.median(sc)), 3), "sum_net_pct": round(sum(nets), 2),
            **{k: allf[k] for k in ("trades", "win_rate", "avg_R", "avg_R_gross", "avg_cost_R", "median_stop_pct",
                                    "median_hold_hours", "portfolio_max_drawdown_pct", "max_consecutive_losses")},
            "long_avg_R": allf["long"].get("avg_R"), "short_avg_R": allf["short"].get("avg_R"),
            "coins_positive": int(sum(v["pnl_pct"] > 0 for v in allf["by_symbol"].values())),
            "eligible": bool(min(nt) >= E.MIN_FOLD_TRADES and sum(n > 0 for n in nets) >= E.MIN_POSITIVE_FOLDS
                             and sum(nets) > 0 and allf["avg_R"] > 0)}
        if st == "atr1.5":
            lg = tr["lag"].dropna()
            win = tr[tr.reason == "tp"]["lag"].dropna()
            lagstat.setdefault(f"{tf}|{rule}", {}).update({
                "median_missed_all": round(float(lg.median()), 3), "median_missed_winners": round(float(win.median()), 3)})
    tfs = list(E.TIMEFRAMES)
    for (tf, rule, st), r in rows.items():
        i = tfs.index(tf)
        nb = [rows[(tfs[j], rule, st)]["median_score"] for j in (i - 1, i, i + 1) if 0 <= j < len(tfs) and (tfs[j], rule, st) in rows]
        r["smoothed_score"] = round(float(np.mean(nb)), 3)
    out = sorted(rows.values(), key=lambda r: -r["smoothed_score"])
    (E.ARTIFACT_DIR / "dev_grid.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))
    (E.ARTIFACT_DIR / "dev_lag.json").write_text(json.dumps(lagstat, indent=1, ensure_ascii=False))
    print("eligible", sum(r["eligible"] for r in out), "/", len(out))
    print("tf rule stop | trades win avgR (gross, cost) | fold_net | long/short R | coins+ | smoothed elig")
    for r in out:
        print(r["tf"], r["rule"], r["stop"], "|", r["trades"], r["win_rate"], r["avg_R"], (r["avg_R_gross"], r["avg_cost_R"]), "|",
              r["fold_net_pct"], "|", r["long_avg_R"], r["short_avg_R"], "|", r["coins_positive"], "|", r["smoothed_score"], r["eligible"])
    print("LAG (share of the swing already done at entry; median) and mirror avg R:")
    for k, v in lagstat.items():
        print(k, v)


if __name__ == "__main__":
    main()
