"""Frozen final evaluation on the held-out test window (2026-03-01 .. 2026-11-04). Run ONCE.

The model recipe and the confidence thresholds are fixed in FROZEN below, selected only from the
validation window (see PROTOCOL.md / README.md). Walk-forward: at each date in retrain_months the
model is retrained on all data up to one day before that month.
"""
import gc, json, sys
import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA, FEATURES_EXCLUDE
from metrics import summarize, BREAKEVEN

FROZEN = json.load(open(DATA.parent / "frozen_config.json"))
RETRAIN = [pd.Timestamp(x) for x in FROZEN["retrain_months"]] + [pd.Timestamp("2026-12-01")]
PARAMS = FROZEN["lgbm_params"]
SEEDS = FROZEN["seeds"]
THRESHOLDS = FROZEN["conf_thresholds"]  # name -> absolute |p-0.5| cutoff, chosen on validation

df = pd.read_parquet(DATA / "features.parquet")
import os; os.makedirs(DATA.parent / "results", exist_ok=True)
FEATS = [c for c in df.columns if c not in FEATURES_EXCLUDE]
assert FEATS == FROZEN["features"], "feature list changed since freezing"
y = (df._ret_fwd > 0).astype("int8").values
ts = df.ts.values
te = (df.ts >= "2026-03-01").values
out = df.loc[te, ["ts", "sym", "_ret_fwd", "_ret_fwd_delay"]].copy()
X = df[FEATS]
del df; gc.collect()

p = np.full(len(out), np.nan)
for a, b in zip(RETRAIN[:-1], RETRAIN[1:]):
    sel = (out.ts >= a).values & (out.ts < b).values
    if not sel.any():
        continue
    tr = ts < np.datetime64(a - pd.Timedelta(days=1))
    pr = te & (ts >= np.datetime64(a)) & (ts < np.datetime64(b))
    acc = 0
    for s in SEEDS:
        m = lgb.LGBMClassifier(**PARAMS, random_state=s).fit(X[tr], y[tr])
        acc = acc + m.predict_proba(X[pr])[:, 1]
    p[sel] = acc / len(SEEDS)
    print("trained/predicted", a.date(), flush=True)
out["p"] = p
out["conf"] = (out.p - 0.5).abs()
up = out.p > 0.5
out["side"] = np.where(up, "UP", "DOWN")
out["win"] = np.where(up, out._ret_fwd > 0, out._ret_fwd < 0)
out["win_delay"] = np.where(up, out._ret_fwd_delay > 0, out._ret_fwd_delay < 0)
out.to_parquet(DATA / "test_predictions.parquet")

days = (out.ts.max() - out.ts.min()).total_seconds() / 86400
rows = []
for name, th in THRESHOLDS.items():
    b = out[out.conf >= th].sort_values("ts")
    r = {"rule": name, "threshold": th, **summarize(b, days)}
    r["acc_delay_1m"] = b.win_delay.mean() if len(b) else np.nan
    rows.append(r)
    b.assign(month=b.ts.dt.to_period("M").astype(str)).groupby(["month"]).win.agg(["mean", "size"]) \
        .to_csv(DATA.parent / "results" / f"test_monthly_{name}.csv")
    b.to_csv(DATA.parent / "results" / f"test_bets_{name}.csv", index=False)
res = pd.DataFrame(rows)
res.to_csv(DATA.parent / "results" / "test_summary.csv", index=False)
pd.set_option("display.width", 200)
print(res.round(4).to_string(index=False))
print("breakeven", round(BREAKEVEN, 4))
