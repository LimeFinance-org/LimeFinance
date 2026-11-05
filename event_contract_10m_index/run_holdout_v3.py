"""V3 frozen holdout (2020-01-02 .. 2020-12-30; never used before). Run ONCE after frozen_config_v3.json is committed."""
import gc, json, os
import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from metrics import summarize, BREAKEVEN, PAYOUT
from rolling_threshold import rolling_select

CFG = json.load(open(DATA.parent / "frozen_config_v3.json"))
RES = DATA.parent / "results_v3"; os.makedirs(RES, exist_ok=True)
dev = pd.read_parquet(DATA / "features_v3_dev.parquet"); dev = dev[dev.ts >= "2021-01-02"].reset_index(drop=True)
y = (dev._ret_fwd > 0).astype(int).values
hold = pd.read_parquet(DATA / "features_v3_holdout.parquet")
hold = hold[(hold.ts >= "2020-01-02") & (hold.ts < "2020-12-30")].reset_index(drop=True)
out = hold[["ts", "sym", "_ret_fwd", "_ret_fwd_delay"]].copy()
for name, spec in CFG["models"].items():
    F = spec["features"]
    out[f"p_{name}"] = np.mean([lgb.LGBMClassifier(**prm).fit(dev[F], y).predict_proba(hold[F])[:, 1] for prm in spec["params"]], axis=0)
    print("trained", name, flush=True); gc.collect()
del dev, hold; gc.collect()
out.to_parquet(DATA / "holdout_v3_predictions.parquet")


def dd(pnl):
    eq = np.r_[0, np.cumsum(pnl)]; return float((np.maximum.accumulate(eq) - eq).max())


days = (out.ts.max() - out.ts.min()).total_seconds() / 86400 - CFG["window_days"]
rows = []
for name in CFG["models"]:
    p = out[f"p_{name}"].values; conf = np.abs(p - 0.5); up = p > 0.5
    win = np.where(up, out._ret_fwd > 0, out._ret_fwd < 0); wd = np.where(up, out._ret_fwd_delay > 0, out._ret_fwd_delay < 0)
    for tgt in CFG["targets_per_day"]:
        m = rolling_select(out.ts.values, conf, tgt, CFG["window_days"])
        hi = rolling_select(out.ts.values, conf, tgt / 2, CFG["window_days"])
        b = out.loc[m, ["ts", "sym"]].assign(win=win[m], win_delay=wd[m], hi=hi[m]).sort_values("ts")
        base = summarize(b, days)
        pnl1 = np.where(b.win, PAYOUT, -1.0)
        stake = np.where(b.hi, 2.0, 1.0); pnl2 = stake * pnl1
        # anti-cluster: one bet per symbol per 10 minutes
        keep, last = [], {}
        for r in b.itertuples():
            if r.sym not in last or (r.ts - last[r.sym]) >= pd.Timedelta(minutes=10):
                keep.append(True); last[r.sym] = r.ts
            else:
                keep.append(False)
        keep = np.array(keep, bool); bc = b[keep]
        daily = b.groupby(b.ts.dt.floor("D")).size()
        mon = b.assign(month=b.ts.dt.to_period("M").astype(str)).groupby("month").win.mean()
        mon.to_csv(RES / f"holdout_monthly_{name}_{tgt}.csv")
        rows.append({"model": name, "target": tgt, "n": base["n"], "per_day": base["per_day"], "acc": base["acc"],
                     "ci_lo": base["ci_lo"], "ci_hi": base["ci_hi"], "acc_delay_1m": b.win_delay.mean(),
                     "months_below_be": int((mon < BREAKEVEN).sum()), "months": len(mon), "zero_days": int(days - len(daily)),
                     "pnl_flat": pnl1.sum(), "dd_flat": dd(pnl1), "max_lose_streak": base["max_lose_streak"],
                     "pnl_tiered": pnl2.sum(), "dd_tiered": dd(pnl2), "ret_per_unit_tiered": pnl2.sum() / stake.sum(),
                     "acc_hi_tier": b.win[b.hi].mean(), "acc_lo_tier": b.win[~b.hi].mean(),
                     "n_anticluster": int(keep.sum()), "acc_anticluster": bc.win.mean(),
                     "pnl_anticluster": pnl1[keep].sum(), "dd_anticluster": dd(pnl1[keep])})
res = pd.DataFrame(rows); res.to_csv(RES / "holdout_summary.csv", index=False)
pd.set_option("display.width", 300); pd.set_option("display.max_columns", 40)
print(res.round(4).to_string(index=False)); print("breakeven", round(BREAKEVEN, 4))
