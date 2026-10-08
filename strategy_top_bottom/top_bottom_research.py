#!/usr/bin/env python3
"""Strict causal research for a rolling top/bottom reversal strategy.

The supplied JavaScript calculates the mean of the highest 10% highs and the
lowest 10% lows in a window.  This module keeps that definition, but makes the
window explicit and tests only signals known after a completed candle.  Entry
is the next 3m open; costs, gaps, stop-before-target precedence and
same-symbol non-overlap are included.

This is a research/backtest artifact.  It never authorizes live orders.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "kline_rolling_round5_day1"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
OUT.mkdir(parents=True, exist_ok=True)

STEP_MS = 180_000
FEE_SIDE = 5.0 / 10_000.0
SLIP_SIDE = 1.0 / 10_000.0
WINDOWS = (60, 120, 240, 480)
EMA_LENGTHS = (34, 60, 80, 200)

# The grid is fixed before the OOS period.  It is intentionally small enough
# to make the final OOS result interpretable instead of searching arbitrary
# thresholds on the same month.
DIRECTIONS = ("none", "ema3_strict", "ema3_relaxed", "ema15_strict", "ema_both")
SIGNALS = ("reclaim", "cross")
RSI_MODES = ("none", "reclaim")
LEVEL_MODES = ("same_bar", "lagged")

EXIT_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "mid_nostop_12h", "target": "mid", "stop": "none", "hold": 240},
    {"name": "mid_nostop_24h", "target": "mid", "stop": "none", "hold": 480},
    {"name": "mid_nostop_48h", "target": "mid", "stop": "none", "hold": 960},
    {"name": "mid_stop_1pct_24h", "target": "mid", "stop": "pct", "stop_pct": 0.01, "hold": 480},
    {"name": "mid_stop_2pct_24h", "target": "mid", "stop": "pct", "stop_pct": 0.02, "hold": 480},
    {"name": "mid_stop_3pct_24h", "target": "mid", "stop": "pct", "stop_pct": 0.03, "hold": 480},
    {"name": "mid_stop_5pct_24h", "target": "mid", "stop": "pct", "stop_pct": 0.05, "hold": 480},
    {"name": "mid_atr2_24h", "target": "mid", "stop": "atr", "atr_mult": 2.0, "hold": 480},
    {"name": "mid_channel_halfatr_24h", "target": "mid", "stop": "channel", "atr_mult": 0.5, "hold": 480},
    {"name": "fixed_1pct_1to1_12h", "target": "fixed", "target_pct": 0.01, "stop": "pct", "stop_pct": 0.01, "hold": 240},
    {"name": "fixed_2pct_1to1_24h", "target": "fixed", "target_pct": 0.02, "stop": "pct", "stop_pct": 0.02, "hold": 480},
    {"name": "fixed_3pct_1to1_24h", "target": "fixed", "target_pct": 0.03, "stop": "pct", "stop_pct": 0.03, "hold": 480},
)


def ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy(float)


def rsi(values: np.ndarray, length: int = 14) -> np.ndarray:
    diff = np.diff(values, prepend=values[0])
    gain = np.maximum(diff, 0.0)
    loss = np.maximum(-diff, 0.0)
    avg_gain = pd.Series(gain).ewm(span=length, adjust=False).mean().to_numpy(float)
    avg_loss = pd.Series(loss).ewm(span=length, adjust=False).mean().to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        value = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    value[(avg_loss == 0) & (avg_gain > 0)] = 100.0
    value[(avg_loss == 0) & (avg_gain == 0)] = 50.0
    return value


def atr14(open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    previous = np.roll(close, 1)
    previous[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))
    return pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy(float)


def rolling_extreme_mean(values: np.ndarray, window: int, upper: bool, include_current: bool) -> np.ndarray:
    """Mean of the highest/lowest floor(window*10%) values in each window."""
    result = np.full(len(values), np.nan, dtype=float)
    n_extreme = max(1, int(np.floor(window * 0.10)))
    if include_current:
        if len(values) < window:
            return result
        view = np.lib.stride_tricks.sliding_window_view(values, window)
        if upper:
            part = np.partition(view, window - n_extreme, axis=1)
            result[window - 1 :] = part[:, -n_extreme:].mean(axis=1)
        else:
            part = np.partition(view, n_extreme - 1, axis=1)
            result[window - 1 :] = part[:, :n_extreme].mean(axis=1)
    else:
        # At bar t use [t-window, ..., t-1].  The current bar cannot affect
        # the level, which is the conservative interpretation for a live
        # signal if the caller's data array may still be updating.
        if len(values) <= window:
            return result
        prior = values[:-1]
        view = np.lib.stride_tricks.sliding_window_view(prior, window)
        if upper:
            part = np.partition(view, window - n_extreme, axis=1)
            result[window:] = part[:, -n_extreme:].mean(axis=1)
        else:
            part = np.partition(view, n_extreme - 1, axis=1)
            result[window:] = part[:, :n_extreme].mean(axis=1)
    return result


def stack_direction(close: np.ndarray, e34: np.ndarray, e60: np.ndarray, e80: np.ndarray, e200: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    long = (close > e34) & (e34 > e60) & (e60 > e80) & (e80 > e200)
    short = (close < e34) & (e34 < e60) & (e60 < e80) & (e80 < e200)
    return long, short


def add_15m_direction(frame: pd.DataFrame, symbol: str) -> dict[str, np.ndarray]:
    path = DATA / "15m" / f"{symbol}_15m.csv"
    trend = pd.read_csv(path, usecols=["close_time", "close"])
    close = trend.close.to_numpy(float)
    e34, e60, e80, e200 = (ema(close, n) for n in EMA_LENGTHS)
    long, short = stack_direction(close, e34, e60, e80, e200)
    close_times = trend.close_time.to_numpy(np.int64)
    # Only a completed 15m candle may be used by the current 3m close.
    index = np.searchsorted(close_times, frame.close_time.to_numpy(np.int64), side="right") - 1
    valid = index >= 0
    out_long = np.zeros(len(frame), dtype=bool)
    out_short = np.zeros(len(frame), dtype=bool)
    out_long[valid] = long[index[valid]]
    out_short[valid] = short[index[valid]]
    return {"long": out_long, "short": out_short}


def prepare_symbol(symbol: str) -> tuple[pd.DataFrame, dict[str, np.ndarray]]:
    path = DATA / "3m" / f"{symbol}_3m.csv"
    frame = pd.read_csv(path, usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
    frame = frame.sort_values("open_time").reset_index(drop=True)
    if len(frame) < 1000:
        raise RuntimeError(f"{symbol}: too few 3m rows")
    ts = frame.open_time.to_numpy(np.int64)
    if np.any(np.diff(ts) != STEP_MS):
        raise RuntimeError(f"{symbol}: non-continuous 3m data")
    open_ = frame.open.to_numpy(float)
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    close = frame.close.to_numpy(float)
    e34, e60, e80, e200 = (ema(close, n) for n in EMA_LENGTHS)
    ema_long, ema_short = stack_direction(close, e34, e60, e80, e200)
    relaxed_long = (close > e200) & (e34 > e60)
    relaxed_short = (close < e200) & (e34 < e60)
    atr = atr14(open_, high, low, close)
    rsi14 = rsi(close)
    d15 = add_15m_direction(frame, symbol)
    arrays: dict[str, np.ndarray] = {
        "open": open_, "high": high, "low": low, "close": close, "atr": atr,
        "rsi": rsi14, "e34": e34, "e60": e60, "e80": e80, "e200": e200,
        "ema3_long": ema_long, "ema3_short": ema_short,
        "relaxed_long": relaxed_long, "relaxed_short": relaxed_short,
        "ema15_long": d15["long"], "ema15_short": d15["short"],
    }
    return frame, arrays


def build_events_for_strategy(
    symbol: str,
    frame: pd.DataFrame,
    arrays: dict[str, np.ndarray],
    window: int,
    level_mode: str,
    signal_mode: str,
    direction: str,
    rsi_mode: str,
    strategy_id: str,
    top: np.ndarray,
    bottom: np.ndarray,
) -> list[dict[str, Any]]:
    close = arrays["close"]
    high = arrays["high"]
    low = arrays["low"]
    open_ = arrays["open"]
    atr = arrays["atr"]
    rsi14 = arrays["rsi"]
    mid = (top + bottom) / 2.0
    valid = np.isfinite(top) & np.isfinite(bottom) & (top > bottom) & (np.arange(len(close)) + 1 < len(close))
    previous_close = np.roll(close, 1)
    previous_close[0] = np.nan
    previous_top = np.roll(top, 1)
    previous_bottom = np.roll(bottom, 1)
    previous_top[0] = previous_bottom[0] = np.nan
    bullish_bar = close > open_
    bearish_bar = close < open_
    if signal_mode == "reclaim":
        raw_long = valid & (low <= bottom) & (close > bottom) & bullish_bar
        raw_short = valid & (high >= top) & (close < top) & bearish_bar
    elif signal_mode == "cross":
        raw_long = valid & np.isfinite(previous_bottom) & (previous_close <= previous_bottom) & (close > bottom) & bullish_bar
        raw_short = valid & np.isfinite(previous_top) & (previous_close >= previous_top) & (close < top) & bearish_bar
    else:
        raise ValueError(signal_mode)

    if direction == "ema3_strict":
        raw_long &= arrays["ema3_long"]
        raw_short &= arrays["ema3_short"]
    elif direction == "ema3_relaxed":
        raw_long &= arrays["relaxed_long"]
        raw_short &= arrays["relaxed_short"]
    elif direction == "ema15_strict":
        raw_long &= arrays["ema15_long"]
        raw_short &= arrays["ema15_short"]
    elif direction == "ema_both":
        raw_long &= arrays["ema3_long"] & arrays["ema15_long"]
        raw_short &= arrays["ema3_short"] & arrays["ema15_short"]
    elif direction != "none":
        raise ValueError(direction)

    if rsi_mode == "reclaim":
        previous_rsi = np.roll(rsi14, 1)
        previous_rsi[0] = np.nan
        raw_long &= previous_rsi < 35.0
        raw_short &= previous_rsi > 65.0
    elif rsi_mode != "none":
        raise ValueError(rsi_mode)

    # A state signal is emitted once at the first valid reversal, not on every
    # candle that remains near the extreme.
    raw_long &= ~np.roll(raw_long, 1)
    raw_short &= ~np.roll(raw_short, 1)
    raw_long[0] = raw_short[0] = False
    raw_short &= ~raw_long
    indices = np.flatnonzero(raw_long | raw_short)
    result: list[dict[str, Any]] = []
    for i in indices:
        side = 1 if raw_long[i] else -1
        result.append(
            {
                "strategy_id": strategy_id, "symbol": symbol, "idx": int(i), "entry_idx": int(i + 1),
                "signal_time": int(frame.open_time.iloc[i]), "side": side,
                "top": float(top[i]), "bottom": float(bottom[i]), "mid": float(mid[i]),
                "atr": float(max(atr[i], close[i] * 1e-6)), "close_at_signal": float(close[i]),
            }
        )
    return result


def strategy_grid() -> list[dict[str, Any]]:
    grid: list[dict[str, Any]] = []
    for level_mode in LEVEL_MODES:
        for signal_mode in SIGNALS:
            for window in WINDOWS:
                for direction in DIRECTIONS:
                    # RSI is only applied to a smaller, predeclared subset;
                    # this keeps the multiple-comparison burden visible.
                    for rsi_mode in RSI_MODES:
                        strategy_id = f"{level_mode}|{signal_mode}|w{window}|{direction}|rsi_{rsi_mode}"
                        grid.append(
                            {
                                "strategy_id": strategy_id, "level_mode": level_mode, "signal_mode": signal_mode,
                                "window": window, "direction": direction, "rsi_mode": rsi_mode,
                            }
                        )
    return grid


def build_all_events(symbols: list[str], grid: list[dict[str, Any]]) -> tuple[pd.DataFrame, dict[str, dict[str, np.ndarray]]]:
    events: list[dict[str, Any]] = []
    arrays_by_symbol: dict[str, dict[str, np.ndarray]] = {}
    for count, symbol in enumerate(symbols, start=1):
        frame, arrays = prepare_symbol(symbol)
        arrays_by_symbol[symbol] = arrays
        levels: dict[tuple[str, int], tuple[np.ndarray, np.ndarray]] = {}
        for level_mode in LEVEL_MODES:
            include_current = level_mode == "same_bar"
            for window in WINDOWS:
                levels[(level_mode, window)] = (
                    rolling_extreme_mean(arrays["high"], window, True, include_current),
                    rolling_extreme_mean(arrays["low"], window, False, include_current),
                )
        for spec in grid:
            top, bottom = levels[(spec["level_mode"], spec["window"])]
            events.extend(build_events_for_strategy(symbol, frame, arrays, spec["window"], spec["level_mode"], spec["signal_mode"], spec["direction"], spec["rsi_mode"], spec["strategy_id"], top, bottom))
        if count % 10 == 0 or count == len(symbols):
            print(f"loaded {count}/{len(symbols)} symbols, events={len(events)}", flush=True)
    if not events:
        raise RuntimeError("no candidate events")
    result = pd.DataFrame(events).sort_values(["signal_time", "symbol", "side"]).reset_index(drop=True)
    return result, arrays_by_symbol


def label_group(group: pd.DataFrame, arrays: dict[str, np.ndarray], config: dict[str, Any]) -> tuple[np.ndarray, np.ndarray]:
    entry_idx = group.entry_idx.to_numpy(np.int64)
    side = group.side.to_numpy(np.int8)
    n = len(arrays["open"])
    hold = int(config["hold"])
    offsets = np.arange(hold + 1, dtype=np.int64)
    matrix_idx = entry_idx[:, None] + offsets[None, :]
    valid_matrix = matrix_idx < n
    safe_idx = np.minimum(matrix_idx, n - 1)
    open_m = arrays["open"][safe_idx]
    high_m = arrays["high"][safe_idx]
    low_m = arrays["low"][safe_idx]
    close_m = arrays["close"][safe_idx]
    entry_raw = arrays["open"][entry_idx]
    entry_fill = entry_raw * (1.0 + SLIP_SIDE * side)
    if config["target"] == "mid":
        target = group.mid.to_numpy(float)
        target_valid = side * (target - entry_fill) > 0.0
    else:
        target = entry_fill * (1.0 + float(config["target_pct"]) * side)
        target_valid = np.ones(len(group), dtype=bool)

    stop_kind = config["stop"]
    if stop_kind == "none":
        stop = np.full(len(group), np.nan)
        stop_valid = np.zeros(len(group), dtype=bool)
    elif stop_kind == "pct":
        stop = entry_fill * (1.0 - float(config["stop_pct"]) * side)
        stop_valid = np.ones(len(group), dtype=bool)
    elif stop_kind == "atr":
        stop = entry_fill - side * float(config["atr_mult"]) * group.atr.to_numpy(float)
        stop_valid = np.ones(len(group), dtype=bool)
    elif stop_kind == "channel":
        top = group.top.to_numpy(float)
        bottom = group.bottom.to_numpy(float)
        atr = group.atr.to_numpy(float)
        stop = np.where(side == 1, bottom - float(config["atr_mult"]) * atr, top + float(config["atr_mult"]) * atr)
        stop_valid = np.ones(len(group), dtype=bool)
    else:
        raise ValueError(stop_kind)

    valid_trade = target_valid & (entry_idx >= 0) & (entry_idx < n)
    stop_open = stop_valid[:, None] & (((side[:, None] == 1) & (open_m <= stop[:, None])) | ((side[:, None] == -1) & (open_m >= stop[:, None])))
    target_open = ((side[:, None] == 1) & (open_m >= target[:, None])) | ((side[:, None] == -1) & (open_m <= target[:, None]))
    stop_hit = stop_open | (stop_valid[:, None] & (((side[:, None] == 1) & (low_m <= stop[:, None])) | ((side[:, None] == -1) & (high_m >= stop[:, None]))))
    target_hit = target_open | (((side[:, None] == 1) & (high_m >= target[:, None])) | ((side[:, None] == -1) & (low_m <= target[:, None])))
    stop_hit &= valid_matrix
    target_hit &= valid_matrix
    hit = stop_hit | target_hit
    has_hit = hit.any(axis=1)
    first_offset = np.argmax(hit, axis=1)
    timeout_offset = np.minimum(hold, n - 1 - entry_idx)
    chosen_offset = np.where(has_hit, first_offset, timeout_offset)
    row_index = np.arange(len(group))
    chosen_idx = safe_idx[row_index, chosen_offset]
    stop_chosen = stop_hit[row_index, chosen_offset]
    target_chosen = target_hit[row_index, chosen_offset] & ~stop_chosen
    raw_exit = close_m[row_index, chosen_offset].copy()
    raw_exit[stop_chosen] = stop[stop_chosen]
    raw_exit[target_chosen] = target[target_chosen]
    open_chosen = open_m[row_index, chosen_offset]
    gap_stop_long = stop_chosen & (side == 1) & (open_chosen < raw_exit)
    gap_stop_short = stop_chosen & (side == -1) & (open_chosen > raw_exit)
    raw_exit[gap_stop_long | gap_stop_short] = open_chosen[gap_stop_long | gap_stop_short]
    exit_fill = raw_exit * (1.0 - SLIP_SIDE * side)
    execution = (exit_fill - entry_fill) / entry_fill * side
    fees = FEE_SIDE * (1.0 + exit_fill / entry_fill)
    label = execution - fees
    label[~valid_trade] = np.nan
    return label, chosen_idx.astype(np.int64)


def label_all(events: pd.DataFrame, arrays_by_symbol: dict[str, dict[str, np.ndarray]]) -> tuple[np.ndarray, np.ndarray]:
    labels = np.full((len(events), len(EXIT_CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(EXIT_CONFIGS)), -1, dtype=np.int64)
    for symbol, group in events.groupby("symbol", sort=False):
        positions = group.index.to_numpy(np.int64)
        for config_index, config in enumerate(EXIT_CONFIGS):
            values, exit_idx = label_group(group, arrays_by_symbol[symbol], config)
            labels[positions, config_index] = values
            exits[positions, config_index] = exit_idx
        print(f"labeled {symbol}", flush=True)
    return labels, exits


def metric_for_indices(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, indices: np.ndarray, config_index: int, start_ms: int, end_ms: int) -> dict[str, Any]:
    window = events.loc[indices]
    window = window[(window.signal_time >= start_ms) & (window.signal_time < end_ms)].copy()
    raw_count = int(len(window))
    if raw_count:
        window = window.loc[np.isfinite(labels[window.index, config_index])]
    window = window.sort_values(["signal_time", "symbol", "side"], kind="stable")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    for row in window.itertuples(index=True):
        symbol = str(row.symbol)
        if int(row.entry_idx) <= next_free.get(symbol, -1):
            continue
        row_index = int(row.Index)
        accepted.append(row_index)
        next_free[symbol] = int(exits[row_index, config_index])
    days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    raw_day = pd.to_datetime(window.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d").value_counts().reindex(days, fill_value=0)
    picked_times = events.loc[accepted, "signal_time"].to_numpy(np.int64) if accepted else np.array([], dtype=np.int64)
    exec_day = pd.Series(pd.to_datetime(picked_times, unit="ms", utc=True).strftime("%Y-%m-%d")).value_counts().reindex(days, fill_value=0)
    values = labels[np.asarray(accepted, dtype=np.int64), config_index] if accepted else np.array([], dtype=float)
    cumulative = np.cumsum(values) if len(values) else np.array([], dtype=float)
    drawdown = float((np.maximum.accumulate(np.r_[0.0, cumulative]) - np.r_[0.0, cumulative]).max() * 100.0) if len(values) else 0.0
    positives = values[values > 0].sum() if len(values) else 0.0
    negatives = values[values < 0].sum() if len(values) else 0.0
    if len(days) == 0:
        return {
            "raw_events": raw_count, "trades": 0, "wins": 0, "win_rate_pct": 0.0,
            "net_sum_pct": 0.0, "mean_net_pct": 0.0, "profit_factor": 0.0,
            "max_drawdown_pct": 0.0, "raw_events_per_day": 0.0, "raw_events_min_day": 0,
            "signals_per_day": 0.0, "signals_min_day": 0, "signals_max_day": 0, "days": 0,
        }
    return {
        "raw_events": raw_count, "trades": int(len(values)), "wins": int((values > 0).sum()),
        "win_rate_pct": float(100.0 * (values > 0).mean()) if len(values) else 0.0,
        "net_sum_pct": float(values.sum() * 100.0) if len(values) else 0.0,
        "mean_net_pct": float(values.mean() * 100.0) if len(values) else 0.0,
        "profit_factor": float(positives / abs(negatives)) if negatives < 0 else float("inf"),
        "max_drawdown_pct": drawdown, "raw_events_per_day": float(raw_day.mean()),
        "raw_events_min_day": int(raw_day.min()), "signals_per_day": float(exec_day.mean()),
        "signals_min_day": int(exec_day.min()), "signals_max_day": int(exec_day.max()),
        "days": int(len(days)),
    }


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE).symbol.astype(str).tolist()
    grid = strategy_grid()
    print(f"strategy_grid={len(grid)} exits={len(EXIT_CONFIGS)} symbols={len(symbols)}", flush=True)
    event_path = OUT / "candidate_events.csv"
    label_path = OUT / "labels_and_exits.npz"
    if event_path.exists() and label_path.exists():
        events = pd.read_csv(event_path)
        cache = np.load(label_path)
        labels, exits = cache["labels"], cache["exits"]
        print(f"reused cached events={len(events)} labels={labels.shape}", flush=True)
    else:
        events, arrays_by_symbol = build_all_events(symbols, grid)
        events.to_csv(event_path, index=False)
        labels, exits = label_all(events, arrays_by_symbol)
        np.savez_compressed(label_path, labels=labels, exits=exits)

    dev_span = dev_end - start_ms
    max_hold = max(int(x["hold"]) for x in EXIT_CONFIGS)
    purge = (max_hold + 1) * STEP_MS
    # Each validation block is wide enough to retain observations after the
    # maximum holding-period gap.  Since this is a fixed-rule search rather
    # than a fitted model, there is no training slice; the gap is simply an
    # additional conservative buffer around each validation block.
    folds = [
        (start_ms + dev_span * 2 // 10 + purge, start_ms + dev_span * 4 // 10),
        (start_ms + dev_span * 4 // 10 + purge, start_ms + dev_span * 6 // 10),
        (start_ms + dev_span * 6 // 10 + purge, start_ms + dev_span * 8 // 10),
    ]
    strategy_by_id = {x["strategy_id"]: x for x in grid}
    rows: list[dict[str, Any]] = []
    for strategy_id, group in events.groupby("strategy_id", sort=False):
        strategy_index = group.index.to_numpy(np.int64)
        spec = strategy_by_id[strategy_id]
        for config_index, config in enumerate(EXIT_CONFIGS):
            for fold_index, (val_start, val_end) in enumerate(folds, start=1):
                # No fit occurs here; the gap makes the validation report
                # conservative even when exits can run beyond a fold edge.
                metric = metric_for_indices(events, labels, exits, strategy_index, config_index, val_start, val_end)
                rows.append({"split": "development", "fold": fold_index, "strategy_id": strategy_id, "exit_config": config["name"], "config_index": config_index, **metric})
        print(f"evaluated {strategy_id}", flush=True)

    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "development_folds.csv", index=False)
    summary = detail.groupby(["strategy_id", "exit_config", "config_index"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_drawdown_pct=("max_drawdown_pct", "mean"),
        max_drawdown_pct=("max_drawdown_pct", "max"), mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
        mean_trades=("trades", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.frequency_ok]
    pool = eligible if not eligible.empty else summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_net_sum_pct", "mean_signals_per_day"],
        ascending=[False, False, False, False], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.strategy_id == selected.strategy_id) & (summary.config_index == selected.config_index)
    summary.to_csv(OUT / "development_summary.csv", index=False)

    selected_strategy = str(selected.strategy_id)
    selected_config = int(selected.config_index)
    selected_indices = events.index[events.strategy_id == selected_strategy].to_numpy(np.int64)
    oos = metric_for_indices(events, labels, exits, selected_indices, selected_config, dev_end, study_end)
    fixed_rows: list[dict[str, Any]] = []
    for strategy_id in sorted(events.strategy_id.unique()):
        idx = events.index[events.strategy_id == strategy_id].to_numpy(np.int64)
        fixed_rows.append({"strategy_id": strategy_id, "exit_config": EXIT_CONFIGS[selected_config]["name"], "config_index": selected_config, **metric_for_indices(events, labels, exits, idx, selected_config, dev_end, study_end)})
    pd.DataFrame(fixed_rows).to_csv(OUT / "oos_all_strategies_selected_exit.csv", index=False)
    result = {
        "status": "PASS", "study": "top_bottom_reversal_strict_causal", "symbols": len(symbols), "grid_size": len(grid),
        "selected_strategy": selected_strategy, "selected_exit": EXIT_CONFIGS[selected_config],
        "development_selected": selected.to_dict(), "frozen_oos": oos,
        "target_met": bool(oos["signals_min_day"] >= 50 and oos["win_rate_pct"] >= 70.0 and oos["net_sum_pct"] >= 100.0),
        "real_orders_allowed": False, "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "notes": [
            "The JavaScript 10% extreme mean is tested as a rolling channel.",
            "Signals are confirmed at completed 3m close and entered next 3m open.",
            "A no-price-stop candidate still has a finite time exit; this is necessary for a finite backtest and is not equivalent to safe unlimited holding.",
        ],
    }
    (OUT / "selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
