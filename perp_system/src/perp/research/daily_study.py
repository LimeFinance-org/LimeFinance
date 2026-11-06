"""Feasibility study on daily bars, development years only (2022-2025).

Vectorised portfolio returns with a decision at day d's close (data <= d) and
the position held over day d+1. Costs: COST per unit of turnover (taker fee +
slippage). Universe: point-in-time (perp.universe). Funding is ignored here
(the engine handles it later); this only screens which families have an edge.

    python -m perp.research.daily_study
"""
from __future__ import annotations

import numpy as np
import polars as pl

from perp import config
from perp.universe import load_daily

COST = 0.0007          # 0.05% taker + ~2bp slippage per unit traded
DEV_END = "2025-12-31"


def panel():
    d = load_daily().with_columns(day=pl.from_epoch("day_ms", "ms").dt.date())
    d = d.filter(pl.col("day") <= pl.lit(DEV_END).str.to_date())
    u = pl.read_parquet(config.DATA_DIR / "universe.parquet").select("symbol", "day", pl.lit(True).alias("in_u"))
    close = d.pivot(on="symbol", index="day", values="close").sort("day")
    days = close["day"]
    syms = [c for c in close.columns if c != "day"]
    C = close.select(syms).to_numpy().astype(float)
    mem = (pl.DataFrame({"day": days}).join(u.pivot(on="symbol", index="day", values="in_u"), on="day", how="left")
           .select([pl.col(s).fill_null(False) if s in u["symbol"].unique().to_list() else pl.lit(False).alias(s)
                    for s in syms]).to_numpy().astype(bool))
    return days, syms, C, mem


def run(W: np.ndarray, R_next: np.ndarray) -> np.ndarray:
    """W[d] = weights decided at close of d (gross normalised), returns daily net pnl."""
    W = np.nan_to_num(W)
    turn = np.abs(np.diff(np.vstack([np.zeros(W.shape[1]), W]), axis=0)).sum(1)
    gross = np.nansum(W * np.nan_to_num(R_next), axis=1)
    return gross - COST * turn


def stats(pnl: np.ndarray, days) -> dict:
    eq = np.cumprod(1 + pnl)
    dd = 1 - eq / np.maximum.accumulate(eq)
    yrs = {}
    for y in (2022, 2023, 2024, 2025):
        m = np.array([dd_.year == y for dd_ in days])
        yrs[y] = round(float(np.prod(1 + pnl[m]) - 1) * 100, 1)
    ann = pnl.mean() * 365
    vol = pnl.std() * np.sqrt(365)
    return {"ann_%": round(ann * 100, 1), "sharpe": round(ann / vol, 2) if vol else 0, "mdd_%": round(dd.max() * 100, 1), **yrs}


def main():
    days, syms, C, mem = panel()
    R = C[1:] / C[:-1] - 1                                   # return over day d -> d+1
    R = np.vstack([R, np.full((1, C.shape[1]), np.nan)])     # R[d] = return of day d+1 (from close d)
    logC = np.log(C)
    vol20 = np.full_like(C, np.nan)
    lr = np.vstack([np.full((1, C.shape[1]), np.nan), np.diff(logC, axis=0)])
    for d in range(20, len(C)):
        vol20[d] = np.nanstd(lr[d - 19:d + 1], axis=0)
    out = []

    def xs(score, frac=0.2):
        W = np.zeros_like(C)
        for d in range(len(C)):
            ok = mem[d] & np.isfinite(score[d]) & np.isfinite(R[d])
            n = ok.sum()
            if n < 20:
                continue
            k = max(1, int(n * frac))
            idx = np.flatnonzero(ok)
            order = idx[np.argsort(score[d, idx])]
            W[d, order[-k:]] = 0.5 / k
            W[d, order[:k]] = -0.5 / k
        return W

    for L in (3, 7, 14, 28):
        mom = logC - np.vstack([np.full((L, C.shape[1]), np.nan), logC[:-L]])
        out.append((f"XS momentum {L}d", stats(run(xs(mom), R), days)))
        out.append((f"XS reversal {L}d", stats(run(xs(-mom), R), days)))
    for L in (10, 20, 50):
        mom = logC - np.vstack([np.full((L, C.shape[1]), np.nan), logC[:-L]])
        W = np.where(mem & np.isfinite(mom) & np.isfinite(vol20) & (vol20 > 0), np.sign(mom) * 0.02 / vol20, 0.0)
        g = np.abs(W).sum(1, keepdims=True)
        W = np.where(g > 1, W / np.maximum(g, 1e-12), W)        # cap gross at 1x
        out.append((f"TS trend {L}d (vol-scaled)", stats(run(W, R), days)))
        W2 = W - W.sum(1, keepdims=True) / np.maximum((W != 0).sum(1, keepdims=True), 1) * (W != 0)
        out.append((f"TS trend {L}d market-neutral", stats(run(W2, R), days)))
    btc = syms.index("BTCUSDT")
    out.append(("BTC buy&hold", stats(np.nan_to_num(R[:, btc]), days)))
    for name, s in out:
        print(f"{name:32s} {s}")


if __name__ == "__main__" and __import__("sys").argv[-1] != "carry":
    main()


def funding_panel(days, syms):
    """Daily funding sum per symbol (UTC day of settlement), from the official archives."""
    base = config.PARQUET_DIR / "monthly" / "fundingRate"
    lf = pl.scan_parquet(str(base / "*" / "*.parquet"), include_file_paths="path")
    f = (lf.with_columns(pl.col("path").str.extract(r"fundingRate/([^/]+)/").alias("symbol"),
                         pl.from_epoch(pl.col("time"), "ms").dt.date().alias("day"))
           .group_by("symbol", "day").agg(pl.col("last_funding_rate").sum().alias("f")).collect())
    piv = pl.DataFrame({"day": days}).join(f.pivot(on="symbol", index="day", values="f"), on="day", how="left")
    return np.column_stack([piv[s].to_numpy().astype(float) if s in piv.columns else np.full(len(days), np.nan)
                            for s in syms])


def carry_study():
    days, syms, C, mem = panel()
    F = funding_panel(days, syms)                   # F[d] = funding settled during day d
    R = np.vstack([C[1:] / C[:-1] - 1, np.full((1, C.shape[1]), np.nan)])
    Fn = np.vstack([F[1:], np.full((1, C.shape[1]), np.nan)])     # funding during day d+1
    for L in (1, 3, 7):
        sig = np.full_like(F, np.nan)
        cs = np.nancumsum(np.nan_to_num(F), axis=0)
        sig[L:] = (cs[L:] - cs[:-L]) / L
        for frac in (0.1, 0.2):
            W = np.zeros_like(C)
            for d in range(len(C)):
                ok = mem[d] & np.isfinite(sig[d]) & np.isfinite(R[d])
                n = ok.sum()
                if n < 20:
                    continue
                k = max(1, int(n * frac))
                idx = np.flatnonzero(ok)
                order = idx[np.argsort(sig[d, idx])]
                W[d, order[:k]] = 0.5 / k              # long lowest funding
                W[d, order[-k:]] = -0.5 / k            # short highest funding
            price = run(W, R)
            fund = -np.nansum(W * np.nan_to_num(Fn), axis=1)   # longs pay positive funding
            print(f"carry L={L}d top/bottom {int(frac*100)}%  price-only {stats(price, days)}")
            print(f"{'':30s} with funding {stats(price + fund, days)}")


if __name__ == "__main__" and __import__("sys").argv[-1] == "carry":
    carry_study()
