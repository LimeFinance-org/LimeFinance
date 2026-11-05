"""Dev: feature-group additions / ablations on V2 features. Same split as dev_models (holdout file never read)."""
import gc, sys, json, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from dev_models import at_volumes, BASE

df = pd.read_parquet(DATA / "features_v2_dev.parquet")
df = df[df.ts >= "2023-01-02"].reset_index(drop=True)
V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
ALL = [c for c in df.columns if not c.startswith("_") and c != "ts"]
NEW = [c for c in ALL if c not in V1]
G = {
 "cb": [c for c in NEW if c.startswith(("cb_", "x_cb_"))],
 "brd": [c for c in NEW if c.startswith("brd_")],
 "oi": [c for c in NEW if c.startswith(("oi_", "x_oi_", "mt_", "count_", "sum_"))],
 "cal": ["tod_sin", "tod_cos", "dow", "min_in_hour"],
 "spotprem": [c for c in V1 if c.startswith(("prem", "spot_", "s_", "x_prem", "x_spot"))],
}
assert set(NEW) == set(G["cb"] + G["brd"] + G["oi"]), set(NEW) - set(G["cb"] + G["brd"] + G["oi"])
SETS = {"v1": V1, "v1+cb": V1 + G["cb"], "v1+brd": V1 + G["brd"], "v1+oi": V1 + G["oi"], "all": ALL,
        "v1-cal": [c for c in V1 if c not in G["cal"]], "v1-spotprem": [c for c in V1 if c not in G["spotprem"]],
        "all-cal": [c for c in ALL if c not in G["cal"]],
        "v1+cb-cal": [c for c in V1 + G["cb"] if c not in G["cal"]],
        "v1+cb+brd": V1 + G["cb"] + G["brd"],
        "v1+cb+brd-cal": [c for c in V1 + G["cb"] + G["brd"] if c not in G["cal"]]}
which = sys.argv[1:] or list(SETS)
tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values
ts, r = df.loc[ev, "ts"].values, df.loc[ev, "_ret_fwd"].values
for name in which:
    F = SETS[name]
    p = lgb.LGBMClassifier(**BASE).fit(df.loc[tr, F], y).predict_proba(df.loc[ev, F])[:, 1]
    np.save(DATA / f"devg_{name}.npy", p.astype("float32"))
    print(name, len(F), at_volumes(ts, np.abs(p - .5), r, p > .5), flush=True)
