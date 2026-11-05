"""Train the holdout-validated live recipe on ALL data (2021-01-02 .. 2026-11-04): V1 features, BASE LightGBM params.
This is the 'v1_baseline' spec from frozen_config_v2.json, which beat V2 on the 2021-2022 holdout. Output: models_live/."""
import gc, json
import pandas as pd, lightgbm as lgb
from features import DATA

spec = json.load(open(DATA.parent / "frozen_config_v2.json"))["models"]["v1_baseline"]
F = spec["features"]
df = pd.concat([pd.read_parquet(DATA / f"features_v2_{k}.parquet", columns=F + ["ts", "_ret_fwd"]) for k in ["holdout", "dev"]],
               ignore_index=True)
df = df[df.ts >= "2021-01-02"]
y = (df._ret_fwd > 0).astype(int).values; X = df[F]; end = str(df.ts.max()); del df; gc.collect()
out = DATA.parent / "models_live"; out.mkdir(exist_ok=True)
for i, prm in enumerate(spec["params"]):
    lgb.LGBMClassifier(**prm).fit(X, y).booster_.save_model(str(out / f"lgbm_{i}.txt")); print("saved", i, flush=True)
json.dump({"trained_through": end, "features": F}, open(out / "meta.json", "w"), indent=1)
