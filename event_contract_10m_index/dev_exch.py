import gc, json, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from dev_models import at_volumes, BASE
df = pd.read_parquet(DATA / "features_v2_dev.parquet"); df = df[df.ts >= "2023-01-02"].reset_index(drop=True)
ex = pd.read_parquet(DATA / "features_exch_dev.parquet")
df = df.merge(ex, on=["ts", "sym"], how="left"); del ex; gc.collect()
V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
CAL = ["tod_sin", "tod_cos", "dow", "min_in_hour"]
BEST = [c for c in V1 + [c for c in df.columns if c.startswith(("cb_", "x_cb_", "brd_"))] if c not in CAL]
EXF = [c for c in df.columns if c.startswith(("bs_", "okx_", "venue_", "usd_minus"))]
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values; ts, r = df.loc[ev, "ts"].values, df.loc[ev, "_ret_fwd"].values
for name, F in [("best+exch", BEST + EXF), ("best+venue_only", BEST + [c for c in EXF if c.startswith(("venue_", "usd_minus"))])]:
    p = lgb.LGBMClassifier(**BASE).fit(df.loc[tr, F], y).predict_proba(df.loc[ev, F])[:, 1]
    np.save(DATA / f"devx_{name}.npy", p.astype("float32"))
    print(name, len(F), at_volumes(ts, np.abs(p - .5), r, p > .5), flush=True)
