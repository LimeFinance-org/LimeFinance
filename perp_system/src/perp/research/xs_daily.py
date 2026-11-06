"""Walk-forward cross-sectional daily model (development years only).

Features at close of day d use data <= d. Target = next-day return minus the
funding a long pays during d+1, demeaned across that day's universe. The model
for month M is trained on all days before M (minus a 2-day purge) and predicts
the days of M. Portfolio: long top / short bottom fraction, equal weight,
gross 1x, COST per unit turnover.

    python -m perp.research.xs_daily
"""
from __future__ import annotations

import lightgbm as lgb
import numpy as np
import polars as pl

from perp.research.daily_study import COST, funding_panel, panel, run, stats

FIRST_TEST_YEAR = 2023


def lagdiff(X, L):
    out = np.full_like(X, np.nan)
    out[L:] = X[L:] - X[:-L]
    return out


def roll_mean(X, L):
    cs = np.nancumsum(np.nan_to_num(X), axis=0)
    out = np.full_like(X, np.nan)
    out[L - 1:] = cs[L - 1:]
    out[L:] -= cs[:-L]
    return out / L


def build():
    days, syms, C, mem = panel()
    import polars as _pl
    from perp.universe import load_daily
    d = load_daily().with_columns(day=_pl.from_epoch("day_ms", "ms").dt.date())
    qv = (_pl.DataFrame({"day": days}).join(d.pivot(on="symbol", index="day", values="quote_volume"), on="day", how="left"))
    V = np.column_stack([qv[s].to_numpy().astype(float) if s in qv.columns else np.full(len(days), np.nan) for s in syms])
    F = funding_panel(days, syms)
    logC = np.log(C)
    lr = lagdiff(logC, 1)
    feats = {}
    for L in (1, 3, 7, 14, 28):
        feats[f"ret_{L}"] = lagdiff(logC, L)
    for L in (7, 20):
        feats[f"vol_{L}"] = np.sqrt(roll_mean(lr ** 2, L))
    for L in (1, 3, 7):
        feats[f"fund_{L}"] = roll_mean(F, L)
    lv = np.log(V + 1)
    feats["vlm_1_28"] = lv - roll_mean(lv, 28)
    feats["vlm_7_28"] = roll_mean(lv, 7) - roll_mean(lv, 28)
    btc = syms.index("BTCUSDT")
    for k in ("ret_1", "ret_7"):
        feats["btc_" + k] = np.repeat(feats[k][:, btc:btc + 1], len(syms), axis=1)
    # cross-sectional ranks of the main features (same-day information only)
    for k in ("ret_1", "ret_7", "ret_28", "fund_3", "vol_20", "vlm_7_28"):
        x = np.where(mem, feats[k], np.nan)
        feats["xr_" + k] = (np.argsort(np.argsort(np.nan_to_num(x, nan=-1e9), axis=1), axis=1)
                            / np.maximum(np.isfinite(x).sum(1, keepdims=True), 1))
        feats["xr_" + k][~np.isfinite(x)] = np.nan
    R = np.vstack([C[1:] / C[:-1] - 1, np.full((1, C.shape[1]), np.nan)])
    Fn = np.vstack([F[1:], np.full((1, C.shape[1]), np.nan)])
    Y = R - np.nan_to_num(Fn)
    Ym = np.where(mem & np.isfinite(Y), Y, np.nan)
    Yd = Y - np.nanmean(Ym, axis=1, keepdims=True)
    return days, syms, mem, feats, R, Fn, Yd


def main(frac=0.1):
    days, syms, mem, feats, R, Fn, Yd = build()
    names = list(feats)
    D, S = mem.shape
    X = np.stack([feats[k] for k in names], axis=-1)          # [D, S, F]
    months = np.array([d.year * 12 + d.month - 1 for d in days])
    years = np.array([d.year for d in days])
    pred = np.full((D, S), np.nan)
    params = dict(objective="huber", alpha=0.05, learning_rate=0.03, num_leaves=15, min_data_in_leaf=500,
                  feature_fraction=0.7, bagging_fraction=0.7, bagging_freq=1, lambda_l2=5.0, verbose=-1,
                  num_threads=4, seed=3)
    for mth in np.unique(months[years >= FIRST_TEST_YEAR]):
        tr_days = np.flatnonzero(months < mth)[:-2]                # 2-day purge (target spans d+1)
        te_days = np.flatnonzero(months == mth)
        m_tr = mem[tr_days] & np.isfinite(Yd[tr_days])
        Xtr = X[tr_days][m_tr]
        ytr = np.clip(Yd[tr_days][m_tr], -0.3, 0.3)
        b = lgb.train(params, lgb.Dataset(Xtr, ytr), num_boost_round=200)
        Xte = X[te_days].reshape(-1, len(names))
        pred[te_days] = b.predict(Xte).reshape(len(te_days), S)
    W = np.zeros((D, S))
    for d in range(D):
        ok = mem[d] & np.isfinite(pred[d]) & np.isfinite(R[d])
        n = ok.sum()
        if n < 20:
            continue
        k = max(1, int(n * frac))
        idx = np.flatnonzero(ok)
        order = idx[np.argsort(pred[d, idx])]
        W[d, order[-k:]] = 0.5 / k
        W[d, order[:k]] = -0.5 / k
    test = years >= FIRST_TEST_YEAR
    price = run(W, R)
    fund = -np.nansum(W * np.nan_to_num(Fn), axis=1)
    pnl = (price + fund)[test]
    tdays = [d for d, t in zip(days, test) if t]
    s = stats(pnl, tdays)
    s.pop(2022, None)
    turn = np.abs(np.diff(W, axis=0)).sum(1)[test[1:]].mean()
    print(f"XS model frac={frac} cost={COST} daily turnover={turn:.2f}  {s}")
    return pred, W


if __name__ == "__main__":
    for f in (0.1, 0.2):
        main(f)
