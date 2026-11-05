import gc, sys, json, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from dev_models import at_volumes
FSET = sys.argv[1]; SEEDS = [int(x) for x in sys.argv[2].split(",")] if len(sys.argv) > 2 else [0]
df = pd.read_parquet(DATA / "features_v2_dev.parquet"); df = df[df.ts >= "2023-01-02"].reset_index(drop=True)
V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
ALL = [c for c in df.columns if not c.startswith("_") and c != "ts"]
CAL = ["tod_sin", "tod_cos", "dow", "min_in_hour"]
CB = [c for c in ALL if c.startswith(("cb_", "x_cb_"))]
SETS = {"v1": V1, "v1+cb": V1 + CB, "all-cal": [c for c in ALL if c not in CAL], "v1+cb-cal": [c for c in V1 + CB if c not in CAL]}
F = SETS[FSET]
BIG = json.load(open(DATA.parent / "frozen_config.json"))["lgbm_params"]
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values
Xtr, Xev = df.loc[tr, F], df.loc[ev, F]; ts, r = df.loc[ev, "ts"].values, df.loc[ev, "_ret_fwd"].values
del df; gc.collect()
ps = []
for s in SEEDS:
    ps.append(lgb.LGBMClassifier(**BIG, random_state=s).fit(Xtr, y).predict_proba(Xev)[:, 1])
    p = np.mean(ps, axis=0)
    print(FSET, "BIG seeds", SEEDS[:len(ps)], at_volumes(ts, np.abs(p - .5), r, p > .5), flush=True)
    np.save(DATA / f"devbig_{FSET}.npy", p.astype("float32"))
