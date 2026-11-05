"""V2 frozen holdout evaluation (2021-01-02 .. 2022-12-31; never used before). Run ONCE after frozen_config_v2.json is committed.

Models are trained on all dev data (2023-01-02 .. 2026-11-04) and predict the earlier holdout years (backward in time;
no label overlap). Signals use the causal trailing-7-day quantile threshold (rolling_threshold.py) at fixed target
volumes. The V1 feature set is run through the identical pipeline as a same-window baseline.
"""
import gc, json, os
import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from metrics import summarize, BREAKEVEN
from rolling_threshold import rolling_select

CFG = json.load(open(DATA.parent / "frozen_config_v2.json"))
RES = DATA.parent / "results_v2"; os.makedirs(RES, exist_ok=True)


def load(kind):
    df = pd.read_parquet(DATA / f"features_v2_{kind}.parquet")
    if CFG.get("use_exch"):
        ex = pd.read_parquet(DATA / f"features_exch_{kind}.parquet")
        df = df.merge(ex, on=["ts", "sym"], how="left")
    return df


dev = load("dev"); dev = dev[dev.ts >= "2023-01-02"].reset_index(drop=True)
y = (dev._ret_fwd > 0).astype(int).values
hold = load("holdout"); hold = hold[(hold.ts >= "2021-01-02") & (hold.ts < "2022-12-31")].reset_index(drop=True)
out = hold[["ts", "sym", "_ret_fwd", "_ret_fwd_delay"]].copy()

for name, spec in CFG["models"].items():
    F = spec["features"]
    ps = [lgb.LGBMClassifier(**prm).fit(dev[F], y).predict_proba(hold[F])[:, 1] for prm in spec["params"]]
    out[f"p_{name}"] = np.mean(ps, axis=0)
    print("trained", name, flush=True); gc.collect()
out.to_parquet(DATA / "holdout_v2_predictions.parquet")

rows = []
for name in CFG["models"]:
    p = out[f"p_{name}"].values; conf = np.abs(p - 0.5); up = p > 0.5
    win = np.where(up, out._ret_fwd > 0, out._ret_fwd < 0); wd = np.where(up, out._ret_fwd_delay > 0, out._ret_fwd_delay < 0)
    for tgt in CFG["targets_per_day"]:
        m = rolling_select(out.ts.values, conf, tgt, CFG["window_days"])
        b = out.loc[m, ["ts", "sym"]].assign(win=win[m], win_delay=wd[m]).sort_values("ts")
        days = (out.ts.max() - out.ts.min()).total_seconds() / 86400 - CFG["window_days"]
        daily = b.groupby(b.ts.dt.floor("D")).size()
        r = {"model": name, "target_per_day": tgt, **summarize(b, days), "acc_delay_1m": b.win_delay.mean(),
             "zero_signal_days": int(days - len(daily))}
        rows.append(r)
        b.assign(month=b.ts.dt.to_period("M").astype(str)).groupby("month").win.agg(["mean", "size"]) \
            .to_csv(RES / f"holdout_monthly_{name}_{tgt}.csv")
res = pd.DataFrame(rows); res.to_csv(RES / "holdout_summary.csv", index=False)
pd.set_option("display.width", 250)
print(res.round(4).to_string(index=False)); print("breakeven", round(BREAKEVEN, 4))
