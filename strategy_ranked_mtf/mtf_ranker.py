#!/usr/bin/env python3
"""Shared helpers for a causal 3m-entry / 5m+15m-trend ranker."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)
MTF_FEATURES = [
    "trend5_alignment", "trend5_stack", "trend5_slope34", "trend5_slope80",
    "trend5_atr_pct", "trend_agreement", "trend_disagreement",
]
FEATURES = base.FEATURES + MTF_FEATURES + ["hour_sin", "hour_cos", "weekday"]


def _ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy()


def _fast_trend(frame: pd.DataFrame) -> pd.DataFrame:
    f = frame.sort_values("close_time").reset_index(drop=True)
    close = f.close.to_numpy(float)
    high = f.high.to_numpy(float)
    low = f.low.to_numpy(float)
    prev = np.roll(close, 1)
    prev[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    atr = pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy()
    safe = np.where(atr > 0, atr, np.maximum(close * 1e-5, 1e-12))
    e34, e60, e80, e200 = (_ema(close, n) for n in (34, 60, 80, 200))
    long_stack = (close > e34) & (e34 > e60) & (e60 > e80) & (e80 > e200)
    short_stack = (close < e34) & (e34 < e60) & (e60 < e80) & (e80 < e200)
    slope34 = np.zeros(len(f))
    slope80 = np.zeros(len(f))
    slope34[5:] = (e34[5:] - e34[:-5]) / safe[5:]
    slope80[5:] = (e80[5:] - e80[:-5]) / safe[5:]
    score = long_stack.astype(float) - short_stack.astype(float)
    score += np.sign(slope34) * 0.5 + np.sign(slope80) * 0.5
    return pd.DataFrame({
        "close_time": f.close_time.to_numpy("int64"),
        "fast_score": score,
        "fast_stack": (np.sign(e34 - e60) + np.sign(e60 - e80) + np.sign(e80 - e200)) / 3.0,
        "fast_slope34": slope34,
        "fast_slope80": slope80,
        "fast_atr_pct": np.divide(atr, close, out=np.zeros(len(close)), where=close != 0),
    })


def augment(events: pd.DataFrame, data_root: Path) -> pd.DataFrame:
    """Attach 5m features using only the last 5m bar closed by each signal."""
    source = events.copy().reset_index(drop=True)
    source["_row_id"] = np.arange(len(source), dtype=np.int64)
    parts: list[pd.DataFrame] = []
    for symbol, group in source.groupby("symbol", sort=False):
        entry_path = data_root / "3m" / f"{symbol}_3m.csv"
        fast_path = data_root / "5m" / f"{symbol}_5m.csv"
        entry = pd.read_csv(entry_path, usecols=["open_time", "close_time"])
        close_map = dict(zip(entry.open_time.astype("int64"), entry.close_time.astype("int64")))
        part = group.copy()
        part["signal_close_time"] = part.signal_time.map(close_map)
        if part.signal_close_time.isna().any():
            raise RuntimeError(f"{symbol}: signal close time could not be mapped")
        fast = _fast_trend(pd.read_csv(fast_path, usecols=["close_time", "high", "low", "close"]))
        joined = pd.merge_asof(
            part.sort_values("signal_close_time"), fast.sort_values("close_time"),
            left_on="signal_close_time", right_on="close_time", direction="backward",
        )
        if joined.fast_score.isna().any():
            raise RuntimeError(f"{symbol}: no completed 5m trend bar for a signal")
        joined["trend5_alignment"] = joined.side.to_numpy(float) * joined.fast_score.to_numpy(float)
        joined["trend5_stack"] = joined.side.to_numpy(float) * joined.fast_stack.to_numpy(float)
        joined["trend5_slope34"] = joined.side.to_numpy(float) * joined.fast_slope34.to_numpy(float)
        joined["trend5_slope80"] = joined.side.to_numpy(float) * joined.fast_slope80.to_numpy(float)
        joined["trend5_atr_pct"] = joined.fast_atr_pct.to_numpy(float)
        joined["trend_agreement"] = joined.trend_alignment * joined.trend5_alignment
        joined["trend_disagreement"] = np.abs(joined.trend_alignment - joined.trend5_alignment)
        parts.append(joined)
    result = pd.concat(parts, ignore_index=True).sort_values("_row_id", kind="stable").reset_index(drop=True)
    result.drop(columns=["_row_id", "signal_close_time", "close_time", "fast_score", "fast_stack", "fast_slope34", "fast_slope80", "fast_atr_pct"], inplace=True)
    return result
