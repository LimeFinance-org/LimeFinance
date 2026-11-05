import numpy as np, pandas as pd, lightgbm as lgb, gc
from features import DATA, FEATURES_EXCLUDE
df = pd.read_parquet(DATA / "features.parquet")
FEATS = [c for c in df.columns if c not in FEATURES_EXCLUDE]
trm = (df.ts < "2025-06-30").values; vam = ((df.ts >= "2025-07-01") & (df.ts < "2026-02-28")).values
Xtr = df.loc[trm, FEATS]; Xva = df.loc[vam, FEATS]
va = df.loc[vam, ["ts", "sym", "_ret_fwd", "_ret_fwd_delay", "_ret_fwd_5", "_ret_fwd_15"]].copy()
LAB = {"p10": "_ret_fwd", "pdl": "_ret_fwd_delay", "p5": "_ret_fwd_5", "p15": "_ret_fwd_15"}
ytr = {k: (df.loc[trm, v] > 0).astype(int).values for k, v in LAB.items()}
del df; gc.collect()
imp = None
for k in LAB:
    m = lgb.LGBMClassifier(n_estimators=600, learning_rate=0.03, num_leaves=63, min_child_samples=2000,
                           subsample=0.5, subsample_freq=1, colsample_bytree=0.7, reg_lambda=5, verbose=-1, random_state=0)
    m.fit(Xtr, ytr[k]); va[k] = m.predict_proba(Xva)[:, 1].astype("float32")
    if k == "p10": imp = pd.Series(m.booster_.feature_importance("gain"), FEATS).sort_values(ascending=False)
    print("done", k, flush=True)
va.to_parquet(DATA / "valid_pred_explore2.parquet")
print(imp.head(25).round(0).to_string())
days = va.ts.dt.floor("D").nunique()
y = va._ret_fwd.values; yd = va._ret_fwd_delay.values
up = va.p10.values > 0.5; conf = np.abs(va.p10.values - 0.5)
win = np.where(up, y > 0, y < 0); wind = np.where(up, yd > 0, yd < 0)
same = lambda c: (va[c].values > 0.5) == up
filters = {"A only": np.ones(len(va), bool), "A&delay": same("pdl"), "A&5&15": same("p5") & same("p15"),
           "all4": same("pdl") & same("p5") & same("p15")}
for name, f in filters.items():
    print(f"\n-- {name}  (filter keeps {f.mean():.1%})")
    for q in [0.9, 0.95, 0.98, 0.99, 0.995, 0.998, 0.999]:
        th = np.quantile(conf, q); s = (conf >= th) & f
        print(f"conf top {1-q:.2%}: n={s.sum():6d} /day={s.sum()/days:6.1f} acc={win[s].mean():.4f} acc_delay={wind[s].mean():.4f}")
