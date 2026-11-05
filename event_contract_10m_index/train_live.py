"""Train the holdout-validated live recipe on ALL data (2020-01-02 .. 2026-11-04): V1 features, BASE LightGBM params.
This is the 'v1_baseline' spec from frozen_config_v2.json; validated on the 2021-2022 (V2) and 2020 (V3) holdouts.
Output: models_live/. Memory-lean: float32 numpy + native lgb.Dataset (sklearn wrapper would copy to float64)."""
import gc, json
import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA

spec = json.load(open(DATA.parent / "frozen_config_v2.json"))["models"]["v1_baseline"]
F = spec["features"]
Xs, ys, end = [], [], None
for k in ["holdout", "dev"]:
    d = pd.read_parquet(DATA / f"features_v3_{k}.parquet", columns=F + ["ts", "_ret_fwd"])
    d = d[d.ts >= "2020-01-02"]
    Xs.append(d[F].to_numpy(np.float32)); ys.append((d._ret_fwd > 0).to_numpy(np.int8)); end = str(d.ts.max())
    del d; gc.collect()
X = np.concatenate(Xs); y = np.concatenate(ys); del Xs, ys; gc.collect()
print("rows", len(y), flush=True)
out = DATA.parent / "models_live"; out.mkdir(exist_ok=True)
for i, prm in enumerate(spec["params"]):
    p = dict(prm); n = p.pop("n_estimators"); p.pop("verbose", None)
    p = {"objective": "binary", "verbosity": -1, "seed": p.pop("random_state", 0),
         "bagging_fraction": p.pop("subsample"), "bagging_freq": p.pop("subsample_freq"),
         "feature_fraction": p.pop("colsample_bytree"), "lambda_l2": p.pop("reg_lambda"),
         "min_data_in_leaf": p.pop("min_child_samples"), **p}
    ds = lgb.Dataset(X, label=y, feature_name=F, free_raw_data=True)
    lgb.train(p, ds, num_boost_round=n).save_model(str(out / f"lgbm_{i}.txt")); print("saved", i, flush=True)
json.dump({"trained_through": end, "features": F}, open(out / "meta.json", "w"), indent=1)
