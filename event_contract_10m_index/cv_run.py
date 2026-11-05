"""V4 block-CV runner: python cv_run.py <algo>. Saves OOF probabilities to data/cv/oof_<algo>.npy and a summary CSV."""
import sys, time, gc
import numpy as np, pandas as pd
from cv_common import load, folds, evaluate, V1, CACHE

ALGO = sys.argv[1]
X, meta = load()
oof = np.full(len(meta), np.nan, dtype=np.float32)
y_all = (meta._ret_fwd.values > 0).astype(np.float32)


def robust_prep(Xtr):
    med = np.nanmedian(Xtr[::20], axis=0)
    q1, q3 = np.nanpercentile(Xtr[::20], [25, 75], axis=0)
    sc = np.where(q3 - q1 > 0, q3 - q1, 1.0)
    has_nan = np.isnan(Xtr[::20]).any(axis=0)
    def f(Z):
        Z = np.asarray(Z, dtype=np.float32)
        miss = np.isnan(Z[:, has_nan]).astype(np.float32)
        Z = np.clip((Z - med) / sc, -5, 5)
        Z = np.nan_to_num(Z, nan=0.0)
        return np.hstack([Z, miss]).astype(np.float32)
    return f


def fit_predict(Xtr, ytr, Xte, tr_idx=None, te_idx=None):
    if ALGO == "lgbm":
        import lightgbm as lgb
        from dev_models import BASE
        p = dict(BASE); n = p.pop("n_estimators"); p.pop("verbose")
        p = {"objective": "binary", "verbosity": -1, "seed": p.pop("random_state"), "bagging_fraction": p.pop("subsample"),
             "bagging_freq": p.pop("subsample_freq"), "feature_fraction": p.pop("colsample_bytree"),
             "lambda_l2": p.pop("reg_lambda"), "min_data_in_leaf": p.pop("min_child_samples"), **p}
        b = lgb.train(p, lgb.Dataset(Xtr, ytr, free_raw_data=True), n)
        return b.predict(Xte)
    if ALGO == "xgb":
        import xgboost as xgb
        d = xgb.DMatrix(Xtr, ytr, nthread=4)
        prm = {"objective": "binary:logistic", "tree_method": "hist", "eta": 0.03, "max_leaves": 63, "grow_policy": "lossguide",
               "max_depth": 0, "min_child_weight": 500, "subsample": 0.5, "colsample_bytree": 0.7, "lambda": 5, "nthread": 4, "seed": 0}
        b = xgb.train(prm, d, 600); del d
        return b.predict(xgb.DMatrix(Xte, nthread=4))
    if ALGO == "cat":
        from catboost import CatBoostClassifier
        m = CatBoostClassifier(iterations=800, learning_rate=0.06, depth=8, l2_leaf_reg=10, rsm=0.7, subsample=0.5,
                               bootstrap_type="Bernoulli", min_data_in_leaf=2000, thread_count=4, verbose=0, random_seed=0,
                               border_count=128)
        m.fit(Xtr, ytr)
        return m.predict_proba(Xte)[:, 1]
    if ALGO == "logreg":
        from sklearn.linear_model import LogisticRegression
        prep = robust_prep(Xtr)
        m = LogisticRegression(C=0.1, max_iter=300)
        m.fit(prep(Xtr), ytr)
        return m.predict_proba(prep(Xte))[:, 1]
    if ALGO == "mlp":
        from nn_models import train_mlp
        prep = robust_prep(Xtr)
        return train_mlp(prep(Xtr), ytr, prep(Xte))
    if ALGO == "cnn":
        from nn_models import train_cnn
        prep = robust_prep(Xtr)
        return train_cnn(prep(Xtr), ytr, tr_idx, prep(Xte), te_idx, meta)
    raise ValueError(ALGO)


for name, tr, te in folds(meta):
    t0 = time.time()
    tr_idx, te_idx = np.where(tr)[0], np.where(te)[0]
    Xtr = np.asarray(X[tr_idx], dtype=np.float32); Xte = np.asarray(X[te_idx], dtype=np.float32)
    oof[te_idx] = fit_predict(Xtr, y_all[tr_idx], Xte, tr_idx, te_idx)
    del Xtr, Xte; gc.collect()
    print(f"{ALGO} {name} done in {time.time() - t0:.0f}s", flush=True)
np.save(CACHE / f"oof_{ALGO}.npy", oof)
res = evaluate(meta, oof, ALGO)
res.to_csv(CACHE / f"cv_{ALGO}.csv", index=False)
print(res.pivot_table(index="block", columns="target", values="acc").round(4).to_string(), flush=True)
