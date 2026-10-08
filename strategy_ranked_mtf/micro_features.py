#!/usr/bin/env python3
"""Causal 1m microstructure features aligned to completed 3m events."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd


MICRO_FEATURES = [
    "micro_ret1_side", "micro_ret3_side", "micro_ret5_side", "micro_ret15_side",
    "micro_ret30_side", "micro_ret60_side", "micro_consistency_side",
    "micro_last_body_side", "micro_close_location_side", "micro_range_pct",
    "micro_path_efficiency", "micro_vol_last_ratio", "micro_vol_accel",
    "micro_rv5", "micro_rv15", "micro_wick_imbalance_side",
]


def _features(frame: pd.DataFrame) -> dict[str, np.ndarray]:
    f = frame.sort_values("open_time").reset_index(drop=True)
    close = f.close.to_numpy(float)
    open_ = f.open.to_numpy(float)
    high = f.high.to_numpy(float)
    low = f.low.to_numpy(float)
    volume = f.quote_vol.to_numpy(float)
    out: dict[str, np.ndarray] = {}
    for n in (1, 3, 5, 15, 30, 60):
        prev = np.roll(close, n)
        prev[:n] = close[:n]
        out[f"ret{n}"] = np.divide(close, prev, out=np.ones(len(close)), where=prev != 0) - 1.0
    one_ret = out["ret1"]
    signs = np.sign(one_ret)
    out["consistency"] = pd.Series(signs).rolling(3).mean().fillna(0.0).to_numpy()
    bar_range = np.maximum(high - low, 1e-12)
    out["body"] = (close - open_) / bar_range
    out["location"] = 2.0 * np.clip((close - low) / bar_range, 0.0, 1.0) - 1.0
    vol_avg = pd.Series(volume).ewm(span=20, adjust=False).mean().to_numpy()
    out["vol_ratio"] = np.divide(volume, vol_avg, out=np.ones(len(volume)), where=vol_avg > 0)
    vol_short = pd.Series(volume).ewm(span=5, adjust=False).mean().to_numpy()
    out["vol_accel"] = np.divide(vol_short, vol_avg, out=np.ones(len(volume)), where=vol_avg > 0)
    out["rv5"] = pd.Series(one_ret).rolling(5).std().fillna(0.0).to_numpy()
    out["rv15"] = pd.Series(one_ret).rolling(15).std().fillna(0.0).to_numpy()
    out["wick"] = ((close - low) - (high - close)) / bar_range
    return out


def augment(events: pd.DataFrame, data_root: Path) -> pd.DataFrame:
    source = events.copy().reset_index(drop=True)
    source["_row_id"] = np.arange(len(source), dtype=np.int64)
    parts: list[pd.DataFrame] = []
    for symbol, group in source.groupby("symbol", sort=False):
        frame = pd.read_csv(data_root / "1m" / f"{symbol}_1m.csv", usecols=["open_time", "open", "high", "low", "close", "quote_vol"])
        frame = frame.sort_values("open_time").reset_index(drop=True)
        ts = frame.open_time.to_numpy("int64")
        arrays = _features(frame)
        part = group.copy()
        starts = np.searchsorted(ts, part.signal_time.to_numpy("int64"))
        valid = (starts < len(ts)) & (ts[np.minimum(starts, len(ts) - 1)] == part.signal_time.to_numpy("int64")) & (starts + 2 < len(ts))
        if not valid.all():
            raise RuntimeError(f"{symbol}: 3m event cannot be mapped to 3 completed 1m bars")
        end = starts + 2
        side = part.side.to_numpy(float)
        for n in (1, 3, 5, 15, 30, 60):
            part[f"micro_ret{n}_side"] = side * arrays[f"ret{n}"][end]
        part["micro_consistency_side"] = side * arrays["consistency"][end]
        part["micro_last_body_side"] = side * arrays["body"][end]
        part["micro_close_location_side"] = side * arrays["location"][end]
        part["micro_vol_last_ratio"] = arrays["vol_ratio"][end]
        part["micro_vol_accel"] = arrays["vol_accel"][end]
        part["micro_rv5"] = arrays["rv5"][end]
        part["micro_rv15"] = arrays["rv15"][end]
        part["micro_wick_imbalance_side"] = side * arrays["wick"][end]
        current_open = frame.open.to_numpy(float)[starts]
        current_close = frame.close.to_numpy(float)[end]
        current_high = np.maximum.reduce([frame.high.to_numpy(float)[starts], frame.high.to_numpy(float)[starts + 1], frame.high.to_numpy(float)[end]])
        current_low = np.minimum.reduce([frame.low.to_numpy(float)[starts], frame.low.to_numpy(float)[starts + 1], frame.low.to_numpy(float)[end]])
        current_range = np.maximum(current_high - current_low, 1e-12)
        path = np.abs(frame.close.to_numpy(float)[starts + 1] - frame.close.to_numpy(float)[starts]) + np.abs(current_close - frame.close.to_numpy(float)[starts + 1])
        part["micro_range_pct"] = current_range / np.maximum(current_close, 1e-12)
        part["micro_path_efficiency"] = np.abs(current_close - current_open) / np.maximum(path, 1e-12)
        parts.append(part)
    return pd.concat(parts, ignore_index=True).sort_values("_row_id", kind="stable").drop(columns="_row_id").reset_index(drop=True)
