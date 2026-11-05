import gc, sys, json, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from dev_models import at_volumes, BASE
df = pd.read_parquet(DATA / "features_v2_dev.parquet"); df = df[df.ts >= "2023-01-02"].reset_index(drop=True)
V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
ALL = [c for c in df.columns if not c.startswith("_") and c != "ts"]
CAL = ["tod_sin", "tod_cos", "dow", "min_in_hour"]
F = [c for c in V1 + [c for c in ALL if c.startswith(("cb_", "x_cb_", "brd_"))] if c not in CAL]
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values
Xtr, Xev = df.loc[tr, F], df.loc[ev, F]; ts, r = df.loc[ev, "ts"].values, df.loc[ev, "_ret_fwd"].values
del df; gc.collect()
HP = {"reg_strong": {**BASE, "num_leaves": 31, "min_child_samples": 5000, "colsample_bytree": 0.5, "reg_lambda": 20},
      "slow_long": {**BASE, "n_estimators": 1500, "learning_rate": 0.01, "colsample_bytree": 0.5},
      "extra_trees": {**BASE, "extra_trees": True, "n_estimators": 1000}}
for name in sys.argv[1:] or HP:
    p = lgb.LGBMClassifier(**HP[name]).fit(Xtr, y).predict_proba(Xev)[:, 1]
    np.save(DATA / f"devhp_{name}.npy", p.astype("float32"))
    print(name, at_volumes(ts, np.abs(p - .5), r, p > .5), flush=True)
