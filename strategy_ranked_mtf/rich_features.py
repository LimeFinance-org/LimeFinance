#!/usr/bin/env python3
"""Causal richer 3m/15m feature augmentation for the ranking experiment."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd


RICH_FEATURES = [
    *(f"ret{n}_side" for n in (1, 3, 6, 12, 20, 40, 80)),
    "ema9_side", "ema21_side", "slope9_side", "slope21_side",
    "rsi7_side", "rsi28_side", "atr7_ratio", "atr28_ratio",
    "range12_side", "range48_side", "volume5_ratio", "volume60_ratio",
    "body_abs", "wick_imbalance", "high_break12_side", "low_break12_side",
    "trend15_return4_side", "trend15_rsi14_side", "trend15_atr_pct",
    "trend15_price_ema34_side", "trend15_slope34_side", "trend15_slope80_side",
]


def _ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy()


def _rsi(values: np.ndarray, length: int) -> np.ndarray:
    diff = np.diff(values, prepend=values[0])
    gain = pd.Series(np.maximum(diff, 0.0)).ewm(span=length, adjust=False).mean().to_numpy()
    loss = pd.Series(np.maximum(-diff, 0.0)).ewm(span=length, adjust=False).mean().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        value = 100.0 - 100.0 / (1.0 + gain / loss)
    value[(loss == 0) & (gain > 0)] = 100.0
    value[(loss == 0) & (gain == 0)] = 50.0
    return value


def _atr(frame: pd.DataFrame, length: int) -> np.ndarray:
    close = frame.close.to_numpy(float)
    prev = np.roll(close, 1)
    prev[0] = close[0]
    tr = np.maximum(frame.high.to_numpy(float) - frame.low.to_numpy(float), np.maximum(np.abs(frame.high.to_numpy(float) - prev), np.abs(frame.low.to_numpy(float) - prev)))
    return pd.Series(tr).ewm(span=length, adjust=False).mean().to_numpy()


def _lower_features(frame: pd.DataFrame) -> dict[str, np.ndarray]:
    f = frame.sort_values("open_time").reset_index(drop=True)
    close = f.close.to_numpy(float)
    high = f.high.to_numpy(float)
    low = f.low.to_numpy(float)
    open_ = f.open.to_numpy(float)
    atr14 = _atr(f, 14)
    safe = np.where(atr14 > 0, atr14, np.maximum(close * 1e-5, 1e-12))
    out: dict[str, np.ndarray] = {}
    for n in (1, 3, 6, 12, 20, 40, 80):
        prev = np.roll(close, n)
        prev[:n] = close[:n]
        out[f"ret{n}_raw"] = np.divide(close, prev, out=np.ones(len(close)), where=prev != 0) - 1.0
    e9, e21 = _ema(close, 9), _ema(close, 21)
    out["ema9_raw"] = (close - e9) / safe
    out["ema21_raw"] = (close - e21) / safe
    out["slope9_raw"] = (e9 - np.roll(e9, 5)) / safe
    out["slope21_raw"] = (e21 - np.roll(e21, 5)) / safe
    out["slope9_raw"][:5] = 0.0
    out["slope21_raw"][:5] = 0.0
    out["rsi7_raw"] = (_rsi(close, 7) - 50.0) / 50.0
    out["rsi28_raw"] = (_rsi(close, 28) - 50.0) / 50.0
    out["atr7_ratio"] = np.divide(_atr(f, 7), safe, out=np.ones(len(close)), where=safe != 0)
    out["atr28_ratio"] = np.divide(_atr(f, 28), safe, out=np.ones(len(close)), where=safe != 0)
    for n, name in ((12, "range12_raw"), (48, "range48_raw")):
        rh = pd.Series(high).shift(1).rolling(n).max().to_numpy()
        rl = pd.Series(low).shift(1).rolling(n).min().to_numpy()
        width = np.maximum(rh - rl, 1e-12)
        out[name] = (close - (rh + rl) / 2.0) / width
    volume = f.quote_vol.to_numpy(float)
    for n, name in ((5, "volume5_ratio"), (60, "volume60_ratio")):
        avg = pd.Series(volume).ewm(span=n, adjust=False).mean().to_numpy()
        out[name] = np.divide(volume, avg, out=np.ones(len(volume)), where=avg > 0)
    bar_range = np.maximum(high - low, 1e-12)
    out["body_abs"] = np.abs(close - open_) / bar_range
    out["wick_imbalance"] = ((close - low) - (high - close)) / bar_range
    prior_high = pd.Series(high).shift(1).rolling(12).max().to_numpy()
    prior_low = pd.Series(low).shift(1).rolling(12).min().to_numpy()
    out["high_break12_raw"] = np.divide(close - prior_high, safe, out=np.zeros(len(close)), where=np.isfinite(prior_high))
    out["low_break12_raw"] = np.divide(prior_low - close, safe, out=np.zeros(len(close)), where=np.isfinite(prior_low))
    return out


def _higher_features(frame: pd.DataFrame) -> pd.DataFrame:
    f = frame.sort_values("close_time").reset_index(drop=True)
    close = f.close.to_numpy(float)
    atr = _atr(f, 14)
    safe = np.where(atr > 0, atr, np.maximum(close * 1e-5, 1e-12))
    e34, e80 = _ema(close, 34), _ema(close, 80)
    prev4 = np.roll(close, 4)
    prev4[:4] = close[:4]
    slope34 = (e34 - np.roll(e34, 5)) / safe
    slope80 = (e80 - np.roll(e80, 5)) / safe
    slope34[:5] = slope80[:5] = 0.0
    return pd.DataFrame({
        "close_time": f.close_time.to_numpy("int64"),
        "trend15_return4_raw": np.divide(close, prev4, out=np.ones(len(close)), where=prev4 != 0) - 1.0,
        "trend15_rsi14_raw": (_rsi(close, 14) - 50.0) / 50.0,
        "trend15_atr_pct": np.divide(atr, close, out=np.zeros(len(close)), where=close != 0),
        "trend15_price_ema34_raw": (close - e34) / safe,
        "trend15_slope34_raw": slope34,
        "trend15_slope80_raw": slope80,
    })


def augment(events: pd.DataFrame, data_root: Path) -> pd.DataFrame:
    source = events.copy().reset_index(drop=True)
    source["_row_id"] = np.arange(len(source), dtype=np.int64)
    parts: list[pd.DataFrame] = []
    for symbol, group in source.groupby("symbol", sort=False):
        entry = pd.read_csv(data_root / "3m" / f"{symbol}_3m.csv", usecols=["open_time", "open", "high", "low", "close", "quote_vol"])
        entry = entry.sort_values("open_time").reset_index(drop=True)
        arrays = _lower_features(entry)
        part = group.copy()
        idx = part.idx.to_numpy("int64")
        side = part.side.to_numpy(float)
        for n in (1, 3, 6, 12, 20, 40, 80):
            part[f"ret{n}_side"] = side * arrays[f"ret{n}_raw"][idx]
        for name in ("ema9_raw", "ema21_raw", "slope9_raw", "slope21_raw", "rsi7_raw", "rsi28_raw", "range12_raw", "range48_raw", "high_break12_raw", "low_break12_raw"):
            part[name.replace("_raw", "_side")] = side * arrays[name][idx]
        for name in ("atr7_ratio", "atr28_ratio", "volume5_ratio", "volume60_ratio", "body_abs", "wick_imbalance"):
            part[name] = arrays[name][idx]
        part["signal_close_time"] = part.signal_time.map(dict(zip(entry.open_time.astype("int64"), (entry.open_time + 180_000 - 1).astype("int64"))))
        higher = pd.read_csv(data_root / "15m" / f"{symbol}_15m.csv", usecols=["close_time", "open", "high", "low", "close"])
        higher_features = _higher_features(higher)
        joined = pd.merge_asof(part.sort_values("signal_close_time"), higher_features, left_on="signal_close_time", right_on="close_time", direction="backward")
        if joined.trend15_atr_pct.isna().any():
            raise RuntimeError(f"{symbol}: missing 15m feature")
        joined["trend15_return4_side"] = joined.side.to_numpy(float) * joined.trend15_return4_raw.to_numpy(float)
        joined["trend15_rsi14_side"] = joined.side.to_numpy(float) * joined.trend15_rsi14_raw.to_numpy(float)
        joined["trend15_price_ema34_side"] = joined.side.to_numpy(float) * joined.trend15_price_ema34_raw.to_numpy(float)
        joined["trend15_slope34_side"] = joined.side.to_numpy(float) * joined.trend15_slope34_raw.to_numpy(float)
        joined["trend15_slope80_side"] = joined.side.to_numpy(float) * joined.trend15_slope80_raw.to_numpy(float)
        parts.append(joined)
    result = pd.concat(parts, ignore_index=True).sort_values("_row_id", kind="stable").reset_index(drop=True)
    drop = ["_row_id", "signal_close_time", "close_time", "trend15_return4_raw", "trend15_rsi14_raw", "trend15_price_ema34_raw", "trend15_slope34_raw", "trend15_slope80_raw"]
    result.drop(columns=[c for c in drop if c in result.columns], inplace=True)
    return result
