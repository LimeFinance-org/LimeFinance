"""Research iteration 7b: hourly cross-sectional composite of positioning signals.

Score at hour t (data <= t): z-scored cross-sectional ranks of
  -ret_24, +top_acct, +glob_acct, -oi_chg_1, (+ optional carry: -funding_14d)
Portfolio: long top `frac`, short bottom `frac`, 0.5 gross per side, inverse-vol
weights; 24 staggered tranches, each held 24h (= average of the last 24 hourly
portfolios), so only 1/24 of the book turns over each hour.
PnL over hour t+1 = W_t . r_{t+1} - funding paid - COST x turnover.

    python -m perp.research.hourly_xs
"""
from __future__ import annotations

import numpy as np
import polars as pl

from perp import config
from perp.research.metrics_study import H_MS, panel

COST = 0.0007


def matrices(df: pl.DataFrame, cols: list[str]):
    hours = np.sort(df["hour"].unique().to_numpy())
    syms = sorted(df["symbol"].unique().to_list())
    hi = {h: i for i, h in enumerate(hours)}
    si = {s: j for j, s in enumerate(syms)}
    ii = np.array([hi[h] for h in df["hour"].to_list()])
    jj = np.array([si[s] for s in df["symbol"].to_list()])
    out = {}
    for c in cols:
        M = np.full((len(hours), len(syms)), np.nan)
        M[ii, jj] = df[c].to_numpy().astype(float)
        out[c] = M
    return hours, syms, out


def xrank(M):
    """cross-sectional rank in [-0.5, 0.5], NaN preserved."""
    ok = np.isfinite(M)
    r = np.argsort(np.argsort(np.where(ok, M, np.inf), axis=1), axis=1).astype(float)
    n = ok.sum(1, keepdims=True)
    out = r / np.maximum(n - 1, 1) - 0.5
    out[~ok] = np.nan
    return out


def funding_hourly(hours, syms):
    base = config.PARQUET_DIR / "monthly" / "fundingRate"
    rows = []
    for s in syms:
        fs = sorted((base / s).glob("*.parquet"))
        if fs:
            f = pl.concat([pl.read_parquet(x) for x in fs]).select("time", "last_funding_rate")
            rows.append(f.with_columns(symbol=pl.lit(s)))
    f = pl.concat(rows).with_columns(hour=(pl.col("time") // H_MS) * H_MS)
    F = np.zeros((len(hours), len(syms)))      # funding settled during hour h (charged to holders at h)
    hi = {h: i for i, h in enumerate(hours)}
    si = {s: j for j, s in enumerate(syms)}
    for h, s, r in f.select("hour", "symbol", "last_funding_rate").iter_rows():
        if h in hi:
            F[hi[h], si[s]] += r
    return F


def run(score, R1, Fnext, vol, frac=0.2, hold=24, cost=COST):
    T, S = score.shape
    inst = np.zeros((T, S))
    for t in range(T):
        ok = np.isfinite(score[t]) & np.isfinite(vol[t]) & (vol[t] > 0)
        n = ok.sum()
        if n < 20:
            continue
        k = max(1, int(n * frac))
        idx = np.flatnonzero(ok)
        o = idx[np.argsort(score[t, idx])]
        lo, hi = o[:k], o[-k:]
        wl, ws = 1 / vol[t, lo], 1 / vol[t, hi]
        inst[t, hi] = 0.5 * ws / ws.sum()          # long the highest score
        inst[t, lo] = -0.5 * wl / wl.sum()
    cs = np.cumsum(inst, axis=0)
    W = cs.copy()
    W[hold:] -= cs[:-hold]
    W /= hold
    turn = np.abs(np.diff(np.vstack([np.zeros(S), W]), axis=0)).sum(1)
    pnl = np.nansum(W * np.nan_to_num(R1), 1) - np.nansum(W * np.nan_to_num(Fnext), 1) - cost * turn
    return pnl, turn


def stats(pnl, hours):
    eq = np.cumprod(1 + pnl)
    dd = 1 - eq / np.maximum.accumulate(eq)
    years = np.array([int(str(np.datetime64(int(h), "ms"))[:4]) for h in hours])
    out = {"ann_%": round(pnl.mean() * 24 * 365 * 100, 1),
           "sharpe": round(pnl.mean() / pnl.std() * np.sqrt(24 * 365), 2), "mdd_%": round(dd.max() * 100, 1)}
    for y in (2024, 2025):
        m = years == y
        out[y] = round((np.prod(1 + pnl[m]) - 1) * 100, 1)
    return out


def main():
    syms = [s.strip() for s in (config.DATA_DIR / "metrics_symbols.txt").read_text().split()]
    df = panel(syms).with_columns(fwd_1=pl.col("close").log().shift(-1).over("symbol") - pl.col("close").log())
    df = df.with_columns(vol_24=pl.col("ret_1").rolling_std(24).over("symbol"))
    hours, syms, M = matrices(df, ["ret_24", "top_acct", "glob_acct", "oi_chg_1", "fwd_1", "vol_24"])
    R1 = np.expm1(M["fwd_1"])
    F = funding_hourly(hours, syms)
    Fnext = np.vstack([F[1:], np.zeros((1, F.shape[1]))])
    fund14 = np.full_like(F, np.nan)
    cs = np.cumsum(F, axis=0)
    w = 24 * 14
    fund14[w:] = (cs[w:] - cs[:-w]) / 14
    parts = {"rev24": -xrank(M["ret_24"]), "top_acct": xrank(M["top_acct"]), "glob_acct": xrank(M["glob_acct"]),
             "oi1": -xrank(M["oi_chg_1"]), "carry": -xrank(np.where(np.isfinite(M["ret_24"]), fund14, np.nan))}
    combos = {
        "rev24": ["rev24"], "top_acct": ["top_acct"], "carry(hourly)": ["carry"],
        "rev24+acct": ["rev24", "top_acct", "glob_acct"],
        "rev24+acct+oi": ["rev24", "top_acct", "glob_acct", "oi1"],
        "all+carry": ["rev24", "top_acct", "glob_acct", "oi1", "carry"],
        "acct+carry": ["top_acct", "glob_acct", "carry"],
    }
    for name, ks in combos.items():
        score = np.nanmean(np.stack([parts[k] for k in ks]), axis=0)
        score[~np.isfinite(M["ret_24"])] = np.nan
        for hold in (24, 72):
            pnl, turn = run(score, R1, Fnext, M["vol_24"], hold=hold)
            print(f"{name:16s} hold={hold:3d}h turnover/h={turn.mean():.3f} {stats(pnl, hours)}  "
                  f"gross(no cost) {stats(run(score, R1, Fnext, M['vol_24'], hold=hold, cost=0)[0], hours)['ann_%']}%")


if __name__ == "__main__":
    main()
