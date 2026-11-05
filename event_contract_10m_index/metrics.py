"""Betting metrics for the 10m event contract: win pays +0.8, loss -1."""
import numpy as np
import pandas as pd

PAYOUT = 0.8
BREAKEVEN = 1 / (1 + PAYOUT)


def wilson(k, n, z=1.96):
    if n == 0:
        return (np.nan, np.nan)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return c - h, c + h


def summarize(bets: pd.DataFrame, n_days: float, win_col="win") -> dict:
    """bets: rows sorted by ts with boolean column `win`."""
    n = len(bets)
    if n == 0:
        return {"n": 0}
    w = bets[win_col].astype(bool).values
    pnl = np.where(w, PAYOUT, -1.0)
    eq = pnl.cumsum()
    dd = (np.maximum.accumulate(np.r_[0, eq]) - np.r_[0, eq]).max()
    # longest losing streak in time order
    streak = best = 0
    for x in w:
        streak = 0 if x else streak + 1
        best = max(best, streak)
    lo, hi = wilson(w.sum(), n)
    return {"n": n, "per_day": n / n_days, "acc": w.mean(), "ci_lo": lo, "ci_hi": hi,
            "ev_per_bet": pnl.mean(), "pnl_units": pnl.sum(), "max_dd_units": dd, "max_lose_streak": best}
