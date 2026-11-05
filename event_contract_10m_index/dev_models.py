"""V2 development: compare modelling variants at FIXED daily signal volumes.
Train 2023-01-02..2025-06-29, evaluate 2025-07-01..2026-11-04 (V1 valid+test, both already seen; dev only).
The 2021-2022 holdout is never loaded here."""
import gc, sys, json
import numpy as np, pandas as pd, lightgbm as lgb
from features import DATA, FEATURES_EXCLUDE

VOLS = [5, 10, 20, 40, 80, 160]  # signals per day (both symbols together)

def load(path=DATA / "features.parquet"):
    df = pd.read_parquet(path)
    df = df[df.ts >= "2023-01-02"].reset_index(drop=True)
    feats = [c for c in df.columns if c not in FEATURES_EXCLUDE and not c.startswith("_")]
    return df, feats

def at_volumes(ts, score, ret, side_up=None):
    """score: higher = more confident; side_up: bool array of predicted direction."""
    days = (ts.max() - ts.min()) / np.timedelta64(1, "D")
    order = np.argsort(-score)
    win = np.where(side_up, ret > 0, ret < 0)
    out = {}
    for v in VOLS:
        k = int(v * days)
        out[f"acc@{v}"] = round(float(win[order[:k]].mean()), 4)
    out["acc_all"] = round(float(win.mean()), 4)
    return out

BASE = dict(n_estimators=600, learning_rate=0.03, num_leaves=63, min_child_samples=2000, subsample=0.5,
            subsample_freq=1, colsample_bytree=0.7, reg_lambda=5, verbose=-1, random_state=0)

if __name__ == "__main__":
    df, F = load()
    tr = (df.ts < "2025-06-30").values; ev = (df.ts >= "2025-07-01").values
    Xtr, Xev = df.loc[tr, F], df.loc[ev, F]
    r_tr, r_ev = df.loc[tr, "_ret_fwd"].values, df.loc[ev, "_ret_fwd"].values
    vol_tr = (df.loc[tr, "vol_240"].values * np.sqrt(10)).clip(1e-5)
    ts_ev = df.loc[ev, "ts"].values; sym_ev = df.loc[ev, "sym"].values; sym_tr = df.loc[tr, "sym"].values
    del df; gc.collect()
    y = (r_tr > 0).astype(int); z = np.clip(r_tr / vol_tr, -5, 5)
    res = {}
    def report(name, p_up, score=None):
        score = np.abs(p_up - 0.5) if score is None else score
        res[name] = at_volumes(ts_ev, score, r_ev, p_up > 0.5); print(name, res[name], flush=True)
        np.save(DATA / f"dev_pred_{name}.npy", p_up.astype("float32"))
    variants = sys.argv[1:] or ["base", "wabs", "denoise", "reg", "persym"]
    for v in variants:
        if v == "base":
            p = lgb.LGBMClassifier(**BASE).fit(Xtr, y).predict_proba(Xev)[:, 1]; report(v, p)
        elif v == "wabs":
            p = lgb.LGBMClassifier(**BASE).fit(Xtr, y, sample_weight=np.abs(z)).predict_proba(Xev)[:, 1]; report(v, p)
        elif v == "denoise":
            keep = np.abs(z) > 0.3
            p = lgb.LGBMClassifier(**BASE).fit(Xtr[keep], y[keep]).predict_proba(Xev)[:, 1]; report(v, p)
        elif v == "reg":
            m = lgb.LGBMRegressor(**{**BASE, "objective": "huber", "alpha": 1.0}).fit(Xtr, z)
            pz = m.predict(Xev); report(v, 0.5 + np.tanh(pz) / 2, np.abs(pz))
        elif v == "persym":
            p = np.zeros(len(Xev))
            for s in [0, 1]:
                m = lgb.LGBMClassifier(**BASE).fit(Xtr[sym_tr == s], y[sym_tr == s])
                p[sym_ev == s] = m.predict_proba(Xev[sym_ev == s])[:, 1]
            report(v, p)
    pd.DataFrame(res).T.to_csv(DATA.parent / f"dev_models_{'_'.join(variants)}.csv")
