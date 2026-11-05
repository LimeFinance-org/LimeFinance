"""Train the frozen recipe on ALL available data and save boosters for live use (models/ is not committed)."""
import json, gc
import pandas as pd, lightgbm as lgb
from features import DATA, FEATURES_EXCLUDE

cfg = json.load(open(DATA.parent / "frozen_config.json"))
df = pd.read_parquet(DATA / "features.parquet")
FEATS = cfg["features"]
y = (df._ret_fwd > 0).astype("int8").values
X = df[FEATS]; end = str(df.ts.max()); del df; gc.collect()
out = DATA.parent / "models"; out.mkdir(exist_ok=True)
for s in cfg["seeds"]:
    m = lgb.LGBMClassifier(**cfg["lgbm_params"], random_state=s).fit(X, y)
    m.booster_.save_model(str(out / f"lgbm_seed{s}.txt"))
    print("saved seed", s, flush=True)
json.dump({"trained_through": end, "features": FEATS}, open(out / "meta.json", "w"), indent=1)
