"""V4 second check (run ONCE): models trained on all BTC/ETH (2020-01-02..2026-11-04, even minutes, V1 features) predict the
never-used alt-coin index 10m direction (SOL/BNB/XRP/DOGE, 2023-01-02..2026-11-04). Compared: LightGBM baseline vs the
tree ensemble lgbm+xgb+cat (chosen before this run; no candidate passed block CV, so this only re-checks that verdict)."""
import gc, json, os
import numpy as np, pandas as pd, lightgbm as lgb, xgboost as xgb
from catboost import CatBoostClassifier
from cv_common import load, V1, CACHE
from dev_models import BASE
from features import DATA
from metrics import summarize, BREAKEVEN
from rolling_threshold import rolling_select

X, meta = load()
tr = np.where((meta.ts.dt.minute.values % 2) == 0)[0]
Xtr = np.asarray(X[tr], np.float32); ytr = (meta._ret_fwd.values[tr] > 0).astype(np.float32)
del X; gc.collect()
p = dict(BASE); n = p.pop("n_estimators"); p.pop("verbose")
lp = {"objective": "binary", "verbosity": -1, "seed": p.pop("random_state"), "bagging_fraction": p.pop("subsample"),
      "bagging_freq": p.pop("subsample_freq"), "feature_fraction": p.pop("colsample_bytree"), "lambda_l2": p.pop("reg_lambda"),
      "min_data_in_leaf": p.pop("min_child_samples"), **p}
m_l = lgb.train(lp, lgb.Dataset(Xtr, ytr), n); print("lgbm", flush=True)
m_x = xgb.train({"objective": "binary:logistic", "tree_method": "hist", "eta": 0.03, "max_leaves": 63, "grow_policy": "lossguide",
                 "max_depth": 0, "min_child_weight": 500, "subsample": 0.5, "colsample_bytree": 0.7, "lambda": 5, "nthread": 4, "seed": 0},
                xgb.DMatrix(Xtr, ytr, nthread=4), 600); print("xgb", flush=True)
m_c = CatBoostClassifier(iterations=800, learning_rate=0.06, depth=8, l2_leaf_reg=10, rsm=0.7, subsample=0.5, bootstrap_type="Bernoulli",
                         min_data_in_leaf=2000, thread_count=4, verbose=0, random_seed=0, border_count=128).fit(Xtr, ytr); print("cat", flush=True)
del Xtr, ytr; gc.collect()

parts = []
for a in ["SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT"]:
    d = pd.read_parquet(DATA / f"features_alts_{a}.parquet", columns=V1 + ["ts", "_ret_fwd", "_ret_fwd_delay"])
    Z = d[V1].to_numpy(np.float32)
    pl = m_l.predict(Z); px = m_x.predict(xgb.DMatrix(Z, nthread=4)); pc = m_c.predict_proba(Z)[:, 1]
    parts.append(d[["ts", "_ret_fwd", "_ret_fwd_delay"]].assign(asset=a, p_lgbm=pl, p_ens=(pl + px + pc) / 3))
    del d, Z; gc.collect(); print("predicted", a, flush=True)
out = pd.concat(parts, ignore_index=True)
out.to_parquet(CACHE / "alts_v4_predictions.parquet")

days = (out.ts.max() - out.ts.min()).total_seconds() / 86400 - 7
rows = []
for model in ["p_lgbm", "p_ens"]:
    pr = out[model].values; conf = np.abs(pr - 0.5); up = pr > 0.5
    win = np.where(up, out._ret_fwd > 0, out._ret_fwd < 0); wd = np.where(up, out._ret_fwd_delay > 0, out._ret_fwd_delay < 0)
    rows.append({"model": model, "target": "all", "n": len(out), "acc": win.mean()})
    for t in [10, 20, 40, 80]:
        s = rolling_select(out.ts.values, conf, t, rows_per_day=4 * 1440)
        b = out.loc[s, ["ts", "asset"]].assign(win=win[s]).sort_values("ts")
        r = summarize(b, days)
        per_asset = b.groupby("asset").win.mean().round(4).to_dict()
        yearly = b.groupby(b.ts.dt.year).win.mean().round(4).to_dict()
        rows.append({"model": model, "target": t, "n": r["n"], "per_day": r["per_day"], "acc": r["acc"], "ci_lo": r["ci_lo"],
                     "ci_hi": r["ci_hi"], "acc_delay_1m": wd[s].mean(), "per_asset": per_asset, "by_year": yearly})
res = pd.DataFrame(rows); res.to_csv(CACHE / "alts_v4_summary.csv", index=False)
pd.set_option("display.width", 300); pd.set_option("display.max_colwidth", 120)
print(res.round(4).to_string(index=False)); print("breakeven", round(BREAKEVEN, 4))
