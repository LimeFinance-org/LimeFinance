import numpy as np, pandas as pd, lightgbm as lgb, gc, sys
from features import DATA, FEATURES_EXCLUDE
df = pd.read_parquet(DATA / "features.parquet")
FEATS = [c for c in df.columns if c not in FEATURES_EXCLUDE]
y_all = (df._ret_fwd > 0).astype("int8").values
ts = df.ts.values
va_m = (df.ts >= "2025-07-01") & (df.ts < "2026-02-28")
out = df.loc[va_m, ["ts", "sym", "_ret_fwd", "_ret_fwd_delay"]].copy()
X = df[FEATS]; del df; gc.collect()
BASE = dict(n_estimators=600, learning_rate=0.03, num_leaves=63, min_child_samples=2000, subsample=0.5,
            subsample_freq=1, colsample_bytree=0.7, reg_lambda=5, verbose=-1)
BIG = dict(n_estimators=1500, learning_rate=0.02, num_leaves=127, min_child_samples=1000, subsample=0.5,
           subsample_freq=1, colsample_bytree=0.5, reg_lambda=10, verbose=-1)
def fit_pred(params, tr_mask, pr_mask, seeds=(0,)):
    p = 0
    for s in seeds:
        m = lgb.LGBMClassifier(**params, random_state=s).fit(X[tr_mask], y_all[tr_mask])
        p = p + m.predict_proba(X[pr_mask])[:, 1]
    return p / len(seeds)
tr_static = (ts < np.datetime64("2025-06-30")) & (ts >= np.datetime64("2023-01-02"))
# 1) big static, 3 seeds
out["big3"] = fit_pred(BIG, tr_static, va_m.values, seeds=(0, 1, 2)); print("big done", flush=True)
# 2) base walk-forward: retrain at the start of each month on everything up to 1 day before
wf = np.full(len(out), np.nan)
months = pd.date_range("2025-07-01", "2026-03-01", freq="MS")
for a, b in zip(months[:-1], months[1:]):
    tr = ts < np.datetime64(a - pd.Timedelta(days=1))
    pr = va_m.values & (ts >= np.datetime64(a)) & (ts < np.datetime64(b))
    wf[(out.ts >= a).values & (out.ts < b).values] = fit_pred(BASE, tr, pr)
    print("wf", a.date(), flush=True)
out["wf"] = wf
out.to_parquet(DATA / "valid_pred_explore3.parquet")
days = out.ts.dt.floor("D").nunique()
for col in ["big3", "wf"]:
    p = out[col].values; conf = np.abs(p - .5); up = p > .5
    win = np.where(up, out._ret_fwd > 0, out._ret_fwd < 0); wd = np.where(up, out._ret_fwd_delay > 0, out._ret_fwd_delay < 0)
    print("\n==", col, "overall", win.mean().round(4))
    for q in [0.95, 0.98, 0.99, 0.995, 0.998, 0.999]:
        s = conf >= np.quantile(conf, q)
        print(f"top {1-q:.2%} n={s.sum():6d} /day={s.sum()/days:6.1f} acc={win[s].mean():.4f} delay={wd[s].mean():.4f}")
