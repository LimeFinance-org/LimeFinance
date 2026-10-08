#!/usr/bin/env python3
"""Real-time-safe score thresholding and chronological portfolio selection."""

from __future__ import annotations

import numpy as np
import pandas as pd


def threshold_from_history(frame: pd.DataFrame, scores: np.ndarray, start_ms: int, end_ms: int, raw_signals_per_day: int = 200) -> float:
    """Use only historical model scores to set a fixed live threshold."""
    history = frame[(frame.signal_time >= start_ms) & (frame.signal_time < end_ms)]
    if history.empty:
        return float("inf")
    values = np.asarray(scores[history.index], dtype=float)
    days = pd.to_datetime(history.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d").nunique()
    desired = max(1, min(len(values), int(raw_signals_per_day * max(days, 1))))
    return float(np.partition(values, len(values) - desired)[len(values) - desired])


def select_and_measure_causal(
    frame: pd.DataFrame,
    scores: np.ndarray,
    labels: np.ndarray,
    exits: np.ndarray,
    start_ms: int,
    end_ms: int,
    threshold: float,
    max_per_day: int = 50,
) -> dict[str, object]:
    """Process events in signal-time order; no future same-day ranking is used."""
    current = frame[(frame.signal_time >= start_ms) & (frame.signal_time < end_ms)].copy()
    if current.empty:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    current["score"] = scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    current = current.sort_values(["signal_time", "symbol", "side"], kind="stable")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    daily_count: dict[str, int] = {}
    for idx, row in current.iterrows():
        day = str(row.day)
        if daily_count.get(day, 0) >= max_per_day:
            continue
        if float(row.score) < threshold:
            continue
        entry_idx = int(row.entry_idx)
        if entry_idx <= next_free.get(str(row.symbol), -1):
            continue
        accepted.append(idx)
        next_free[str(row.symbol)] = int(row.exit_idx)
        daily_count[day] = daily_count.get(day, 0) + 1
    picked = current.loc[accepted]
    daily = picked.groupby("day").size()
    all_days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    daily = pd.Series(daily, dtype=float).reindex(all_days, fill_value=0.0)
    wins = int((picked.label > 0).sum())
    return {
        "trades": int(len(picked)), "wins": wins,
        "win_rate_pct": float(100.0 * wins / len(picked)) if len(picked) else 0.0,
        "net_sum_pct": float(picked.label.sum() * 100.0),
        "signals_per_day": float(daily.mean()), "signals_min_day": int(daily.min()),
        "signals_max_day": int(daily.max()), "daily_ge_50": int((daily >= max_per_day).sum()),
    }
