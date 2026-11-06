"""Train the holdout-validated live recipe on ALL data (2020-01-02 .. 2026-11-04 or whatever is present):
V1 features (92), BASE LightGBM params (the 'v1_baseline' spec in frozen_config_v2.json), validated on the 2021-2022 (V2)
and 2020 (V3) holdouts and on unseen alt-coin indices (V4). Output: models_live/ (not committed).

Feature source: features_v3_{holdout,dev}.parquet if present (built by features_v3.py); otherwise V1 features are computed
directly from data/{BTCUSDT,ETHUSDT}_1m.parquet with features.build() -- identical values, no 1s data needed.
Memory-lean: float32 numpy + native lgb.Dataset (the sklearn wrapper would copy to float64 and OOM on 16 GB)."""
import gc, json
import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA, build

spec = json.load(open(DATA.parent / "frozen_config_v2.json"))["models"]["v1_baseline"]
F = spec["features"]
START = "2020-01-02"
Xs, ys, ends = [], [], []
v3 = [DATA / f"features_v3_{k}.parquet" for k in ["holdout", "dev"]]
import os
if all(p.exists() for p in v3) and not os.environ.get("FORCE_RAW"):
    sources = (pd.read_parquet(p, columns=F + ["ts", "_ret_fwd"]) for p in v3)
else:
    print("features_v3 not found -> computing V1 features from data/*_1m.parquet", flush=True)
    sources = [build()]
for d in sources:
    d = d[d.ts >= START]
    Xs.append(d[F].to_numpy(np.float32)); ys.append((d._ret_fwd > 0).to_numpy(np.int8)); ends.append(d.ts.max())
    print("rows", len(d), d.ts.min(), "->", d.ts.max(), flush=True)
    del d; gc.collect()
X = np.concatenate(Xs); y = np.concatenate(ys); end = str(max(ends)); del Xs, ys; gc.collect()
out = DATA.parent / "models_live"; out.mkdir(exist_ok=True)
for i, prm in enumerate(spec["params"]):
    p = dict(prm); n = p.pop("n_estimators"); p.pop("verbose", None)
    p = {"objective": "binary", "verbosity": -1, "seed": p.pop("random_state", 0),
         "bagging_fraction": p.pop("subsample"), "bagging_freq": p.pop("subsample_freq"),
         "feature_fraction": p.pop("colsample_bytree"), "lambda_l2": p.pop("reg_lambda"),
         "min_data_in_leaf": p.pop("min_child_samples"), **p}
    lgb.train(p, lgb.Dataset(X, label=y, feature_name=F, free_raw_data=True), num_boost_round=n) \
        .save_model(str(out / f"lgbm_{i}.txt")); print("saved", i, flush=True)
json.dump({"trained_through": end, "features": F, "rows": int(len(y))}, open(out / "meta.json", "w"), indent=1)
