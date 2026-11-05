"""V3 dev: V1 features vs V1 + 1s-spot features. Train 2021-01-02..2024-06-29, evaluate 2024-07-01..2026-11-04.
Reads features_v3_dev only (2020 holdout never loaded)."""
import gc, json, sys, numpy as np, pandas as pd, lightgbm as lgb
from features import DATA
from dev_models import at_volumes, BASE
from rolling_threshold import rolling_select

df = pd.read_parquet(DATA / "features_v3_dev.parquet"); df = df[df.ts >= "2021-01-02"].reset_index(drop=True)
V1 = json.load(open(DATA.parent / "frozen_config.json"))["features"]
S1 = [c for c in df.columns if c.startswith(("s1_", "x_s1_"))]
SETS = {"v1": V1, "v1+s1": V1 + S1, "v1+s1_core": V1 + [c for c in S1 if not c.endswith(("_m3", "_m5"))]}
tr = (df.ts < "2024-06-30").values; ev = (df.ts >= "2024-07-01").values
y = (df.loc[tr, "_ret_fwd"] > 0).astype(int).values
E = df.loc[ev, ["ts", "_ret_fwd", "_ret_fwd_delay"]].reset_index(drop=True)
for name in sys.argv[1:] or list(SETS):
    F = SETS[name]
    m = lgb.LGBMClassifier(**BASE).fit(df.loc[tr, F], y)
    p = m.predict_proba(df.loc[ev, F])[:, 1]
    np.save(DATA / f"dev3_{name}.npy", p.astype("float32"))
    conf, up = np.abs(p - .5), p > .5
    win = np.where(up, E._ret_fwd > 0, E._ret_fwd < 0); wd = np.where(up, E._ret_fwd_delay > 0, E._ret_fwd_delay < 0)
    roll = {}
    for t in [5, 10, 20, 40]:
        s = rolling_select(E.ts.values, conf, t)
        roll[t] = (round(float(win[s].mean()), 4), round(float(wd[s].mean()), 4))
    print(name, len(F), "fixed:", at_volumes(E.ts.values, conf, E._ret_fwd.values, up), "| rolling (acc, delay1m):", roll, flush=True)
    if name == "v1+s1":
        imp = pd.Series(m.booster_.feature_importance("gain"), F).sort_values(ascending=False)
        print("top s1 features by gain rank:", [(c, int(np.where(imp.index == c)[0][0])) for c in imp.index if c.startswith(("s1_", "x_s1"))][:8], flush=True)
