import gc, numpy as np, lightgbm as lgb
from dev_models import load, at_volumes, BASE
df, F = load()
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
Xtr, Xev = df.loc[tr, F], df.loc[ev, F]; y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values
ts, r = df.loc[ev, "ts"].values, df.loc[ev, "_ret_fwd"].values; del df; gc.collect()
ps = []
for s in [1, 2, 3]:
    p = lgb.LGBMClassifier(**{**BASE, "random_state": s}).fit(Xtr, y).predict_proba(Xev)[:, 1]; ps.append(p)
    print("seed", s, at_volumes(ts, np.abs(p - .5), r, p > .5), flush=True)
p = np.mean(ps + [np.load("data/dev_pred_base.npy")], axis=0)
print("avg4", at_volumes(ts, np.abs(p - .5), r, p > .5), flush=True)
