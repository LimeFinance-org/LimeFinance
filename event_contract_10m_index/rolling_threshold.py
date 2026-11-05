"""Causal adaptive threshold: at each minute, fire if conf >= quantile of conf over the trailing window (pooled symbols),
with the quantile set so the expected rate equals TARGET signals/day. Only past predictions are used."""
import numpy as np, pandas as pd

def rolling_select(ts, conf, target_per_day, window_days=7, refresh_min=60, rows_per_day=2 * 1440):
    """Return boolean mask of fired signals. Threshold recomputed every `refresh_min` minutes from the trailing window."""
    df = pd.DataFrame({"ts": pd.to_datetime(ts), "c": conf}).sort_values("ts")
    order = df.index.values
    per_day_rows = rows_per_day  # default: both symbols
    q = 1 - target_per_day / per_day_rows
    t = df.ts.values; c = df.c.values
    th = np.full(len(df), np.nan)
    start = t[0] + np.timedelta64(window_days, "D")
    grid = pd.date_range(pd.Timestamp(start).ceil("h"), pd.Timestamp(t[-1]), freq=f"{refresh_min}min")
    lo = np.searchsorted(t, (grid - pd.Timedelta(days=window_days)).values)
    hi = np.searchsorted(t, grid.values)
    vals = np.array([np.quantile(c[a:b], q) if b - a > 1000 else np.nan for a, b in zip(lo, hi)])
    idx = np.searchsorted(grid.values, t, side="right") - 1
    ok = idx >= 0
    th[ok] = vals[idx[ok]]
    fire = np.zeros(len(df), bool); fire[ok] = c[ok] >= th[ok]
    out = np.zeros(len(df), bool); out[order] = fire
    return out
