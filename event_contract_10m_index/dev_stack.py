"""Dev: two-stage stacking. Stage 1 = LGBM on features (OOF over 5 time folds of train). Stage 2 = small LGBM on the
temporal pattern of stage-1 probabilities (lags/rolling stats, other symbol's p) + a few regime features."""
import gc, sys, json, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from dev_models import at_volumes, BASE

FSET = sys.argv[1] if len(sys.argv) > 1 else "v1+cb"
df = pd.read_parquet(DATA / "features_v2_dev.parquet")
df = df[df.ts >= "2023-01-02"].sort_values(["sym", "ts"]).reset_index(drop=True)
V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
ALL = [c for c in df.columns if not c.startswith("_") and c != "ts"]
CAL = ["tod_sin", "tod_cos", "dow", "min_in_hour"]
CB = [c for c in ALL if c.startswith(("cb_", "x_cb_"))]
SETS = {"v1+cb": V1 + CB, "all-cal": [c for c in ALL if c not in CAL]}
F = SETS[FSET]
y = (df._ret_fwd > 0).astype(int).values
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
p1 = np.full(len(df), np.nan)
tr_ts = df.ts[tr]
edges = [pd.Timestamp(x) for x in tr_ts.quantile(np.linspace(0, 1, 6))]
for k in range(5):
    a, b = edges[k], edges[k + 1]
    fold = tr & (df.ts >= a).values & (df.ts <= b).values
    fit = tr & ((df.ts < a - pd.Timedelta(days=1)).values | (df.ts > b + pd.Timedelta(days=1)).values)
    p1[fold] = lgb.LGBMClassifier(**BASE).fit(df.loc[fit, F], y[fit]).predict_proba(df.loc[fold, F])[:, 1]
    print("fold", k, flush=True)
p1[ev] = lgb.LGBMClassifier(**BASE).fit(df.loc[tr, F], y[tr]).predict_proba(df.loc[ev, F])[:, 1]
print("stage1", at_volumes(df.ts[ev].values, np.abs(p1[ev] - .5), df._ret_fwd[ev].values, p1[ev] > .5), flush=True)
s = pd.DataFrame({"ts": df.ts, "sym": df.sym, "p": p1 - 0.5})
g = s.groupby("sym").p
X2 = pd.DataFrame({"p": s.p})
# rows are contiguous per symbol; gaps in ts make lags slightly stale, guard with ts diff
gap = s.groupby("sym").ts.diff().dt.total_seconds().fillna(1e9).values
for L in [1, 2, 3, 5, 10]:
    X2[f"p_lag{L}"] = g.shift(L)
for w in [3, 5, 10, 30]:
    X2[f"p_mean{w}"] = g.transform(lambda x: x.rolling(w).mean())
    X2[f"p_std{w}"] = g.transform(lambda x: x.rolling(w).std())
X2["p_max10"] = g.transform(lambda x: x.rolling(10).max()); X2["p_min10"] = g.transform(lambda x: x.rolling(10).min())
X2["p_same_sign_run"] = s.assign(sg=np.sign(s.p)).groupby("sym").sg.transform(lambda x: x.groupby((x != x.shift()).cumsum()).cumcount() + 1)
X2.loc[gap > 60, [c for c in X2.columns if c != "p"]] = np.nan
other = s.pivot_table(index="ts", columns="sym", values="p")
X2["p_other"] = np.where(s.sym == 0, other[1].reindex(s.ts).values, other[0].reindex(s.ts).values)
for c in ["vol_240", "vol_1440", "zret_10", "ret_10", "sym"]:
    X2[c] = df[c].values
P2 = dict(n_estimators=400, learning_rate=0.03, num_leaves=31, min_child_samples=5000, subsample=0.5, subsample_freq=1,
          colsample_bytree=0.8, reg_lambda=10, verbose=-1, random_state=0)
m2 = lgb.LGBMClassifier(**P2).fit(X2[tr], y[tr])
p2 = m2.predict_proba(X2[ev])[:, 1]
print("stage2", at_volumes(df.ts[ev].values, np.abs(p2 - .5), df._ret_fwd[ev].values, p2 > .5), flush=True)
np.save(DATA / f"dev_stack_{FSET}.npy", np.c_[p1[ev], p2].astype("float32"))
print(pd.Series(m2.booster_.feature_importance("gain"), X2.columns).sort_values(ascending=False).head(10).round(0).to_string())
