"""Trade-level screen of walk-forward predictions (before the portfolio backtest).

For each candidate event keep the side and policy with the highest predicted
return; report realised net returns of events whose prediction clears a threshold.
This ignores capital, overlap and position limits; the engine backtest is the
real test.

    python -m perp.research.evaluate 2025-01 2025-12
"""
from __future__ import annotations

import sys

import numpy as np
import polars as pl

from perp.research.model import POLICIES, PRED_DIR, _shift, _ym, pol_col
from perp.research.labels import HOLD

THRESHOLDS = [0.0, 0.0005, 0.001, 0.002, 0.003, 0.005]


def choose(df: pl.DataFrame) -> pl.DataFrame:
    P = df.select([f"p_{pol_col(p)}" for p in POLICIES]).to_numpy()
    R = df.select([pol_col(p) for p in POLICIES]).to_numpy()
    k = P.argmax(1)
    df = df.with_columns(pred=pl.Series(P[np.arange(len(P)), k]), real=pl.Series(R[np.arange(len(R)), k]),
                         pol=pl.Series(k), hold=pl.Series(HOLD[[POLICIES[i][2] for i in k]]))
    # one side per event: the side with the higher prediction
    return df.sort("pred", descending=True).unique(["time", "symbol"], keep="first").sort("time")


def report(first: str, last: str) -> pl.DataFrame:
    y, m = _ym(first)
    y2, m2 = _ym(last)
    frames = []
    while (y, m) <= (y2, m2):
        f = PRED_DIR / f"{y:04d}-{m:02d}.parquet"
        if f.exists():
            frames.append(choose(pl.read_parquet(f)).with_columns(month=pl.lit(f"{y:04d}-{m:02d}")))
        y, m = _shift(y, m, 1)
    df = pl.concat(frames)
    days = (df["time"].max() - df["time"].min()) / 86_400_000
    rows = []
    for thr in THRESHOLDS:
        s = df.filter(pl.col("pred") > thr)
        if not len(s):
            continue
        by_m = s.group_by("month").agg(pl.col("real").mean().alias("m"))
        rows.append({"thr": thr, "trades": s.height, "per_day": round(s.height / days, 1),
                     "mean_net_%": round(s["real"].mean() * 100, 4), "win_%": round((s["real"] > 0).mean() * 100, 1),
                     "months_pos": f'{int((by_m["m"] > 0).sum())}/{by_m.height}',
                     "median_hold": float(s["hold"].median()),
                     "corr_pred_real": round(float(np.corrcoef(s["pred"], s["real"])[0, 1]), 3) if s.height > 2 else None})
    return pl.DataFrame(rows)


if __name__ == "__main__":
    with pl.Config(tbl_rows=50, tbl_cols=20):
        print(report(*sys.argv[1:3]))
