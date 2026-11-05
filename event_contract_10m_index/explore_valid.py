import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA, FEATURES_EXCLUDE
df = pd.read_parquet(DATA / "features.parquet")
FEATS = [c for c in df.columns if c not in FEATURES_EXCLUDE]
tr = df[df.ts < "2025-06-30"]; va = df[(df.ts >= "2025-07-01") & (df.ts < "2026-02-28")]
def fit(label, seed=0):
    y = (tr[label] > 0).astype(int)
    m = lgb.LGBMClassifier(n_estimators=600, learning_rate=0.03, num_leaves=63, min_child_samples=2000,
                           subsample=0.5, subsample_freq=1, colsample_bytree=0.7, reg_lambda=5, verbose=-1, random_state=seed)
    m.fit(tr[FEATS], y)
    return m
for label in ["_ret_fwd", "_ret_fwd_delay"]:
    m = fit(label)
    p = m.predict_proba(va[FEATS])[:, 1]
    y = va[label].values
    conf = np.abs(p - 0.5)
    win = np.where(p > 0.5, y > 0, y < 0)
    print("\n==", label, "valid overall acc", win.mean().round(4), "n", len(win))
    days = va.ts.dt.floor("D").nunique()
    for q in [0.0, 0.5, 0.8, 0.9, 0.95, 0.98, 0.99, 0.995, 0.999]:
        th = np.quantile(conf, q); s = conf >= th
        print(f"top {1-q:.3%} conf>={th:.4f} n={s.sum():7d} /day={s.sum()/days:8.1f} acc={win[s].mean():.4f}")
    if label == "_ret_fwd":
        imp = pd.Series(m.booster_.feature_importance("gain"), FEATS).sort_values(ascending=False)
        print(imp.head(20).round(0).to_string())
        va_p = va[["ts", "sym", label, "_ret_fwd_delay"]].assign(p=p)
        va_p.to_parquet(DATA / "valid_pred_explore.parquet")
