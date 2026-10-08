#!/usr/bin/env python3
"""Causal, ranked top/bottom reversal research.

This is a second-stage experiment built on the supplied extreme-mean channel.
The channel creates a candidate event; a fixed causal feature model decides
whether the event is worth taking.  The model is fit only on observations
before each validation block and is frozen before the final test interval.

The script deliberately uses a continuation dataset (round6) for the final
check.  The development boundary is the existing audit boundary, while the
final test is allowed to continue beyond the old round5 endpoint.  This makes
the result more useful than selecting on the same short OOS window.

It is research code only.  It never places live orders.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "kline_rolling_round6_day1"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
HERE = Path(__file__).resolve().parent
OUT = HERE / "results_ranked"
OUT.mkdir(parents=True, exist_ok=True)

STEP_MS = 180_000
FEE_SIDE = 5.0 / 10_000.0
SLIP_SIDE = 1.0 / 10_000.0
EMA_LENGTHS = (34, 60, 80, 200)
PURGE_BARS = 480

# This grid is frozen before the model is fit.  It is intentionally compact:
# the purpose is to test an architecture, not to search thousands of knobs.
STRUCTURES: tuple[dict[str, Any], ...] = (
    {"id": "same_cross_w60", "level": "same", "signal": "cross", "window": 60},
    {"id": "same_reclaim_w60", "level": "same", "signal": "reclaim", "window": 60},
    {"id": "same_cross_w120", "level": "same", "signal": "cross", "window": 120},
    {"id": "same_reclaim_w120", "level": "same", "signal": "reclaim", "window": 120},
    {"id": "lagged_cross_w120", "level": "lagged", "signal": "cross", "window": 120},
    {"id": "lagged_reclaim_w120", "level": "lagged", "signal": "reclaim", "window": 120},
    {"id": "lagged_cross_w240", "level": "lagged", "signal": "cross", "window": 240},
    {"id": "lagged_reclaim_w240", "level": "lagged", "signal": "reclaim", "window": 240},
)

STATE_MODES = (
    "all",
    "avoid_strong_countertrend",
    "trend_aligned",
    "range_or_aligned",
    "range_only",
)
SCORE_QUANTILES = (0.50, 0.60, 0.70, 0.80, 0.90)

EXIT_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "mid_cat10_24h", "stop_pct": 0.10, "hold": 480},
    {"name": "mid_cat12_24h", "stop_pct": 0.12, "hold": 480},
    {"name": "mid_cat15_48h", "stop_pct": 0.15, "hold": 960},
)

FEATURES = (
    "channel_width_pct",
    "channel_width_atr",
    "overshoot_atr",
    "reclaim_atr",
    "body_atr",
    "rejection_wick_atr",
    "rsi_extreme",
    "ema15_align",
    "ema15_slope",
    "ema3_align",
    "adx15",
    "volume_log_ratio",
    "btc_align",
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


def atr14(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    previous = np.roll(close, 1)
    previous[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))
    return pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy(float)


def adx14(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev_high = np.roll(high, 1)
    prev_low = np.roll(low, 1)
    prev_close = np.roll(close, 1)
    prev_high[0] = high[0]
    prev_low[0] = low[0]
    prev_close[0] = close[0]
    up = high - prev_high
    down = prev_low - low
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    smooth_tr = pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy(float)
    smooth_plus = pd.Series(plus_dm).ewm(span=14, adjust=False).mean().to_numpy(float)
    smooth_minus = pd.Series(minus_dm).ewm(span=14, adjust=False).mean().to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = 100.0 * smooth_plus / smooth_tr
        minus_di = 100.0 * smooth_minus / smooth_tr
        dx = 100.0 * np.abs(plus_di - minus_di) / (plus_di + minus_di)
    dx[~np.isfinite(dx)] = 0.0
    return pd.Series(dx).ewm(span=14, adjust=False).mean().to_numpy(float)


def rolling_extreme_mean(values: np.ndarray, window: int, upper: bool, include_current: bool) -> np.ndarray:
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


def map_completed(source_times: np.ndarray, source_values: np.ndarray, target_times: np.ndarray) -> np.ndarray:
    index = np.searchsorted(source_times, target_times, side="right") - 1
    out = np.full(len(target_times), np.nan, dtype=float)
    valid = index >= 0
    out[valid] = source_values[index[valid]]
    return out


def make_tf_features(path: Path) -> dict[str, np.ndarray]:
    frame = pd.read_csv(path, usecols=["close_time", "high", "low", "close"])
    close = frame.close.to_numpy(float)
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    e34, e60, e80, e200 = (ema(close, n) for n in EMA_LENGTHS)
    close_safe = np.maximum(np.abs(close), 1e-12)
    return {
        "times": frame.close_time.to_numpy(np.int64),
        "close": close,
        "e34": e34,
        "e60": e60,
        "e80": e80,
        "e200": e200,
        "spread": (e34 - e200) / close_safe,
        "adx": adx14(high, low, close),
        "strict_long": (close > e34) & (e34 > e60) & (e60 > e80) & (e80 > e200),
        "strict_short": (close < e34) & (e34 < e60) & (e60 < e80) & (e80 < e200),
        "relaxed_long": (close > e200) & (e34 > e60),
        "relaxed_short": (close < e200) & (e34 < e60),
    }


def prepare_symbol(symbol: str, btc_tf: dict[str, np.ndarray]) -> tuple[pd.DataFrame, dict[str, np.ndarray]]:
    path = DATA / "3m" / f"{symbol}_3m.csv"
    frame = pd.read_csv(path, usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
    frame = frame.sort_values("open_time").reset_index(drop=True)
    ts = frame.open_time.to_numpy(np.int64)
    if len(frame) < 1000 or np.any(np.diff(ts) != STEP_MS):
        raise RuntimeError(f"{symbol}: invalid 3m continuity or insufficient rows")
    open_ = frame.open.to_numpy(float)
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    close = frame.close.to_numpy(float)
    quote_vol = frame.quote_vol.to_numpy(float)
    e34, e60, e80, e200 = (ema(close, n) for n in EMA_LENGTHS)
    atr = atr14(high, low, close)
    rsi14 = rsi(close)
    price_safe = np.maximum(np.abs(close), 1e-12)
    vol_series = pd.Series(np.maximum(quote_vol, 1e-12))
    volume_median = vol_series.rolling(96, min_periods=20).median().to_numpy(float)
    volume_ratio = quote_vol / np.maximum(volume_median, 1e-12)

    tf15 = make_tf_features(DATA / "15m" / f"{symbol}_15m.csv")
    close_times = frame.close_time.to_numpy(np.int64)
    mapped: dict[str, np.ndarray] = {}
    for name in ("close", "e34", "e60", "e80", "e200", "spread", "adx"):
        mapped[f"15_{name}"] = map_completed(tf15["times"], tf15[name], close_times)
    mapped["15_strict_long"] = map_completed(tf15["times"], tf15["strict_long"].astype(float), close_times) > 0.5
    mapped["15_strict_short"] = map_completed(tf15["times"], tf15["strict_short"].astype(float), close_times) > 0.5
    mapped["15_relaxed_long"] = map_completed(tf15["times"], tf15["relaxed_long"].astype(float), close_times) > 0.5
    mapped["15_relaxed_short"] = map_completed(tf15["times"], tf15["relaxed_short"].astype(float), close_times) > 0.5
    mapped["15_e34_slope"] = map_completed(tf15["times"], np.r_[0.0, np.diff(tf15["e34"], prepend=tf15["e34"][0]) * 0.0], close_times)
    # A four-bar 15m slope is causal and less noisy than a one-bar slope.
    e34_slope = np.full(len(tf15["e34"]), np.nan)
    e34_slope[4:] = (tf15["e34"][4:] - tf15["e34"][:-4]) / np.maximum(np.abs(tf15["close"][4:]), 1e-12)
    mapped["15_e34_slope"] = map_completed(tf15["times"], e34_slope, close_times)

    mapped["btc_spread"] = map_completed(btc_tf["times"], btc_tf["spread"], close_times)
    mapped["btc_strict_long"] = map_completed(btc_tf["times"], btc_tf["strict_long"].astype(float), close_times) > 0.5
    mapped["btc_strict_short"] = map_completed(btc_tf["times"], btc_tf["strict_short"].astype(float), close_times) > 0.5

    arrays: dict[str, np.ndarray] = {
        "open": open_, "high": high, "low": low, "close": close, "atr": atr,
        "rsi": rsi14, "e34": e34, "e60": e60, "e80": e80, "e200": e200,
        "quote_vol": quote_vol, "volume_log_ratio": np.log(np.maximum(volume_ratio, 1e-12)),
        **mapped,
    }
    return frame, arrays


def build_events_for_structure(symbol: str, frame: pd.DataFrame, arrays: dict[str, np.ndarray], spec: dict[str, Any]) -> list[dict[str, Any]]:
    high = arrays["high"]
    low = arrays["low"]
    close = arrays["close"]
    open_ = arrays["open"]
    atr = np.maximum(arrays["atr"], close * 1e-6)
    window = int(spec["window"])
    include_current = spec["level"] == "same"
    top = rolling_extreme_mean(high, window, True, include_current)
    bottom = rolling_extreme_mean(low, window, False, include_current)
    mid = (top + bottom) / 2.0
    valid = np.isfinite(top) & np.isfinite(bottom) & (top > bottom) & (np.arange(len(close)) + 1 < len(close))
    previous_close = np.roll(close, 1)
    previous_close[0] = np.nan
    previous_top = np.roll(top, 1)
    previous_bottom = np.roll(bottom, 1)
    previous_top[0] = previous_bottom[0] = np.nan
    bullish = close > open_
    bearish = close < open_
    if spec["signal"] == "reclaim":
        raw_long = valid & (low <= bottom) & (close > bottom) & bullish
        raw_short = valid & (high >= top) & (close < top) & bearish
    else:
        raw_long = valid & np.isfinite(previous_bottom) & (previous_close <= previous_bottom) & (close > bottom) & bullish
        raw_short = valid & np.isfinite(previous_top) & (previous_close >= previous_top) & (close < top) & bearish
    raw_long &= ~np.roll(raw_long, 1)
    raw_short &= ~np.roll(raw_short, 1)
    raw_long[0] = raw_short[0] = False
    raw_short &= ~raw_long
    indices = np.flatnonzero(raw_long | raw_short)
    result: list[dict[str, Any]] = []
    for i in indices:
        side = 1 if raw_long[i] else -1
        channel_width = float(top[i] - bottom[i])
        side_overshoot = float((bottom[i] - low[i]) if side == 1 else (high[i] - top[i]))
        side_reclaim = float((close[i] - bottom[i]) if side == 1 else (top[i] - close[i]))
        wick = (min(open_[i], close[i]) - low[i]) if side == 1 else (high[i] - max(open_[i], close[i]))
        ema15_align = side * float(arrays["15_spread"][i])
        ema3_align = side * float((arrays["e34"][i] - arrays["e200"][i]) / max(abs(close[i]), 1e-12))
        abs_spread = abs(float(arrays["15_spread"][i]))
        range_flag = bool((abs_spread <= 0.010) and (float(arrays["15_adx"][i]) <= 25.0))
        strict_aligned = bool((side == 1 and arrays["15_strict_long"][i]) or (side == -1 and arrays["15_strict_short"][i]))
        relaxed_aligned = bool((side == 1 and arrays["15_relaxed_long"][i]) or (side == -1 and arrays["15_relaxed_short"][i]))
        result.append(
            {
                "structure_id": spec["id"], "symbol": symbol, "idx": int(i), "entry_idx": int(i + 1),
                "signal_time": int(frame.open_time.iloc[i]), "side": side,
                "top": float(top[i]), "bottom": float(bottom[i]), "mid": float(mid[i]), "atr": float(atr[i]),
                "channel_width_pct": channel_width / max(abs(close[i]), 1e-12),
                "channel_width_atr": channel_width / atr[i], "overshoot_atr": side_overshoot / atr[i],
                "reclaim_atr": side_reclaim / atr[i], "body_atr": side * (close[i] - open_[i]) / atr[i],
                "rejection_wick_atr": max(0.0, wick) / atr[i],
                "rsi_extreme": side * (50.0 - float(arrays["rsi"][i])) / 50.0,
                "ema15_align": ema15_align,
                "ema15_slope": side * float(arrays["15_e34_slope"][i]), "ema3_align": ema3_align,
                "adx15": float(arrays["15_adx"][i]), "volume_log_ratio": float(arrays["volume_log_ratio"][i]),
                "btc_align": side * float(arrays["btc_spread"][i]),
                "range_flag": int(range_flag), "strict_aligned": int(strict_aligned),
                "relaxed_aligned": int(relaxed_aligned), "close_at_signal": float(close[i]),
            }
        )
    return result


def build_events(symbols: list[str]) -> tuple[pd.DataFrame, dict[str, dict[str, np.ndarray]]]:
    btc_tf = make_tf_features(DATA / "15m" / "BTCUSDT_15m.csv")
    all_events: list[dict[str, Any]] = []
    arrays_by_symbol: dict[str, dict[str, np.ndarray]] = {}
    for count, symbol in enumerate(symbols, start=1):
        frame, arrays = prepare_symbol(symbol, btc_tf)
        arrays_by_symbol[symbol] = arrays
        for spec in STRUCTURES:
            all_events.extend(build_events_for_structure(symbol, frame, arrays, spec))
        if count % 10 == 0 or count == len(symbols):
            print(f"loaded {count}/{len(symbols)} symbols, events={len(all_events)}", flush=True)
    if not all_events:
        raise RuntimeError("no candidate events")
    events = pd.DataFrame(all_events).sort_values(["signal_time", "symbol", "side", "structure_id"]).reset_index(drop=True)
    return events, arrays_by_symbol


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
    target = group.mid.to_numpy(float)
    target_valid = side * (target - entry_fill) > 0.0
    stop = entry_fill * (1.0 - float(config["stop_pct"]) * side)
    valid_trade = target_valid & (entry_idx >= 0) & (entry_idx < n) & ((entry_idx + hold) < n)
    stop_open = ((side[:, None] == 1) & (open_m <= stop[:, None])) | ((side[:, None] == -1) & (open_m >= stop[:, None]))
    target_open = ((side[:, None] == 1) & (open_m >= target[:, None])) | ((side[:, None] == -1) & (open_m <= target[:, None]))
    stop_hit = stop_open | (((side[:, None] == 1) & (low_m <= stop[:, None])) | ((side[:, None] == -1) & (high_m >= stop[:, None])))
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
    gap_stop = (stop_chosen & (side == 1) & (open_chosen < raw_exit)) | (stop_chosen & (side == -1) & (open_chosen > raw_exit))
    raw_exit[gap_stop] = open_chosen[gap_stop]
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
            labels[positions, config_index], exits[positions, config_index] = label_group(group, arrays_by_symbol[symbol], config)
        print(f"labeled {symbol}", flush=True)
    return labels, exits


def state_mask(events: pd.DataFrame, mode: str) -> np.ndarray:
    if mode == "all":
        return np.ones(len(events), dtype=bool)
    aligned = events.relaxed_aligned.to_numpy(bool)
    strict = events.strict_aligned.to_numpy(bool)
    range_flag = events.range_flag.to_numpy(bool)
    align_score = events.ema15_align.to_numpy(float)
    if mode == "trend_aligned":
        return aligned & (strict | (align_score > 0.001))
    if mode == "range_only":
        return range_flag
    if mode == "range_or_aligned":
        return range_flag | aligned
    if mode == "avoid_strong_countertrend":
        # A 0.5% 15m EMA34-vs-EMA200 conflict is treated as strong enough to
        # reject a mean-reversion trade in the opposite direction.
        return align_score > -0.005
    raise ValueError(mode)


def fit_ranker(train: pd.DataFrame, labels: np.ndarray, event_indices: np.ndarray, config_index: int) -> tuple[Any, np.ndarray, np.ndarray]:
    valid = np.isfinite(labels[event_indices, config_index])
    idx = event_indices[valid]
    if len(idx) < 100:
        raise RuntimeError(f"too few training labels: {len(idx)}")
    x = train.loc[idx, list(FEATURES)].to_numpy(float)
    y = labels[idx, config_index].astype(float)
    finite = np.isfinite(x).all(axis=1) & np.isfinite(y)
    x = x[finite]
    y = np.clip(y[finite], -0.12, 0.08)
    idx = idx[finite]
    model = make_pipeline(StandardScaler(), Ridge(alpha=10.0))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(x, y)
    train_score = np.full(len(train), np.nan, dtype=float)
    train_score[idx] = model.predict(x)
    return model, train_score, idx


def predict(model: Any, events: pd.DataFrame, indices: np.ndarray) -> np.ndarray:
    out = np.full(len(events), np.nan, dtype=float)
    if len(indices):
        x = events.loc[indices, list(FEATURES)].to_numpy(float)
        finite = np.isfinite(x).all(axis=1)
        values = np.full(len(indices), np.nan, dtype=float)
        if finite.any():
            values[finite] = model.predict(x[finite])
        out[indices] = values
    return out


def metric_for_mask(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, mask: np.ndarray, config_index: int, start_ms: int, end_ms: int) -> dict[str, Any]:
    idx = np.flatnonzero(mask & (events.signal_time.to_numpy(np.int64) >= start_ms) & (events.signal_time.to_numpy(np.int64) < end_ms))
    raw_count = int(len(idx))
    idx = idx[np.isfinite(labels[idx, config_index])]
    order = np.lexsort((events.structure_id.to_numpy()[idx], events.side.to_numpy()[idx], events.symbol.to_numpy()[idx], events.signal_time.to_numpy()[idx]))
    idx = idx[order]
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    for row_index in idx:
        symbol = str(events.symbol.iloc[row_index])
        if int(events.entry_idx.iloc[row_index]) <= next_free.get(symbol, -1):
            continue
        accepted.append(int(row_index))
        next_free[symbol] = int(exits[row_index, config_index])
    accepted_idx = np.asarray(accepted, dtype=np.int64)
    values = labels[accepted_idx, config_index] if len(accepted_idx) else np.array([], dtype=float)
    days = pd.date_range(pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"), pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D").strftime("%Y-%m-%d")
    picked_times = events.signal_time.iloc[accepted_idx].to_numpy(np.int64) if len(accepted_idx) else np.array([], dtype=np.int64)
    day_counts = pd.Series(pd.to_datetime(picked_times, unit="ms", utc=True).strftime("%Y-%m-%d")).value_counts().reindex(days, fill_value=0) if len(picked_times) else pd.Series(0, index=days)
    cumulative = np.cumsum(values) if len(values) else np.array([], dtype=float)
    equity = np.r_[0.0, cumulative]
    drawdown = float((np.maximum.accumulate(equity) - equity).max() * 100.0) if len(equity) else 0.0
    wins = int((values > 0).sum()) if len(values) else 0
    gains = float(values[values > 0].sum()) if len(values) else 0.0
    losses = float(values[values < 0].sum()) if len(values) else 0.0
    return {
        "raw_events": raw_count, "trades": int(len(values)), "wins": wins,
        "win_rate_pct": float(100.0 * wins / len(values)) if len(values) else 0.0,
        "net_sum_pct": float(values.sum() * 100.0) if len(values) else 0.0,
        "mean_net_pct": float(values.mean() * 100.0) if len(values) else 0.0,
        "profit_factor": float(gains / abs(losses)) if losses < 0 else float("inf"),
        "max_drawdown_pct": drawdown,
        "signals_per_day": float(day_counts.mean()) if len(days) else 0.0,
        "signals_min_day": int(day_counts.min()) if len(days) else 0,
        "signals_max_day": int(day_counts.max()) if len(days) else 0,
        "worst_trade_pct": float(values.min() * 100.0) if len(values) else 0.0,
        "p05_trade_pct": float(np.quantile(values, 0.05) * 100.0) if len(values) else 0.0,
        "days": int(len(days)),
    }


def metric_for_full_days(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, mask: np.ndarray, config_index: int, start_ms: int, end_ms: int) -> dict[str, Any]:
    """Evaluate only complete UTC calendar days inside a time interval.

    Walk-forward folds usually begin/end inside a day.  Counting those partial
    boundary days as full days can falsely fail a daily-frequency constraint.
    The trades themselves remain strictly filtered to the complete-day range.
    """
    start_ts = pd.to_datetime(start_ms, unit="ms", utc=True)
    end_ts = pd.to_datetime(end_ms, unit="ms", utc=True)
    first_day = start_ts.floor("D")
    if start_ts != first_day:
        first_day += pd.Timedelta(days=1)
    last_day = (end_ts - pd.Timedelta(milliseconds=1)).floor("D")
    if first_day > last_day:
        return metric_for_mask(events, labels, exits, mask, config_index, start_ms, end_ms)
    effective_start = int(first_day.timestamp() * 1000)
    effective_end = int((last_day + pd.Timedelta(days=1)).timestamp() * 1000)
    return metric_for_mask(events, labels, exits, mask, config_index, effective_start, effective_end)


def make_candidate_mask(events: pd.DataFrame, structure_id: str, state: str, scores: np.ndarray, threshold: float) -> np.ndarray:
    return (
        (events.structure_id.to_numpy() == structure_id)
        & state_mask(events, state)
        & np.isfinite(scores)
        & (scores >= threshold)
    )


def fit_and_score_fold(events: pd.DataFrame, labels: np.ndarray, fold: dict[str, int], config_index: int, full_days: bool = False) -> tuple[dict[str, Any], dict[tuple[str, str, float], np.ndarray]]:
    train_mask = (events.signal_time.to_numpy(np.int64) >= fold["train_start"]) & (events.signal_time.to_numpy(np.int64) < fold["val_start"] - PURGE_BARS * STEP_MS)
    val_mask = (events.signal_time.to_numpy(np.int64) >= fold["val_start"]) & (events.signal_time.to_numpy(np.int64) < fold["val_end"])
    rows: list[dict[str, Any]] = []
    metric_fn = metric_for_full_days if full_days else metric_for_mask
    masks: dict[tuple[str, str, float], np.ndarray] = {}
    for spec in STRUCTURES:
        structure = spec["id"]
        train_indices = np.flatnonzero(train_mask & (events.structure_id.to_numpy() == structure))
        model, train_scores, _ = fit_ranker(events, labels, train_indices, config_index)
        val_indices = np.flatnonzero(val_mask & (events.structure_id.to_numpy() == structure))
        val_scores = predict(model, events, val_indices)
        for state in STATE_MODES:
            train_state = train_mask & (events.structure_id.to_numpy() == structure) & state_mask(events, state) & np.isfinite(train_scores)
            if train_state.sum() < 100:
                continue
            for quantile in SCORE_QUANTILES:
                threshold = float(np.quantile(train_scores[train_state], quantile))
                mask = make_candidate_mask(events, structure, state, val_scores, threshold)
                masks[(structure, state, quantile)] = mask
                rows.append({"structure_id": structure, "state_mode": state, "score_quantile": quantile, "score_threshold": threshold, "config_index": config_index, "fold": fold["fold"], **metric_fn(events, labels, exits_global, mask, config_index, fold["val_start"], fold["val_end"])})
    return pd.DataFrame(rows), masks


def evaluate_candidate_mask(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, structure: str, state: str, quantile: float, config_index: int, model: Any, train_mask: np.ndarray, eval_start: int, eval_end: int) -> tuple[dict[str, Any], float]:
    train_indices = np.flatnonzero(train_mask & (events.structure_id.to_numpy() == structure))
    train_scores = predict(model, events, train_indices)
    train_state = train_mask & (events.structure_id.to_numpy() == structure) & state_mask(events, state) & np.isfinite(train_scores)
    threshold = float(np.quantile(train_scores[train_state], quantile))
    eval_mask = (events.signal_time.to_numpy(np.int64) >= eval_start) & (events.signal_time.to_numpy(np.int64) < eval_end) & (events.structure_id.to_numpy() == structure)
    eval_indices = np.flatnonzero(eval_mask)
    eval_scores = predict(model, events, eval_indices)
    candidate = make_candidate_mask(events, structure, state, eval_scores, threshold)
    return metric_for_mask(events, labels, exits, candidate, config_index, eval_start, eval_end), threshold


def choose_summary(detail: pd.DataFrame) -> pd.DataFrame:
    summary = detail.groupby(["structure_id", "state_mode", "score_quantile", "config_index"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_drawdown_pct=("max_drawdown_pct", "mean"),
        max_drawdown_pct=("max_drawdown_pct", "max"), mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
        mean_trades=("trades", "mean"), worst_trade_pct=("worst_trade_pct", "min"), p05_trade_pct=("p05_trade_pct", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    summary["win_rate_ok"] = summary.min_win_rate_pct >= 70.0
    summary["positive_ok"] = summary.min_net_sum_pct > 0.0
    summary["risk_score"] = summary.min_net_sum_pct - 0.20 * summary.max_drawdown_pct
    feasible = summary[summary.frequency_ok & summary.win_rate_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.win_rate_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    return summary, pool.sort_values(["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"], ascending=[False, False, False, False], kind="stable").iloc[0]


def final_model(events: pd.DataFrame, labels: np.ndarray, selected: pd.Series, dev_end: int) -> tuple[Any, float]:
    structure = str(selected.structure_id)
    state = str(selected.state_mode)
    config_index = int(selected.config_index)
    train_mask = (events.signal_time.to_numpy(np.int64) >= int(events.signal_time.min())) & (events.signal_time.to_numpy(np.int64) < dev_end - PURGE_BARS * STEP_MS)
    train_indices = np.flatnonzero(train_mask & (events.structure_id.to_numpy() == structure))
    model, train_scores, _ = fit_ranker(events, labels, train_indices, config_index)
    train_state = train_mask & (events.structure_id.to_numpy() == structure) & state_mask(events, state) & np.isfinite(train_scores)
    threshold = float(np.quantile(train_scores[train_state], float(selected.score_quantile)))
    return model, threshold


def run_metric_with_model(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, selected: pd.Series, model: Any, threshold: float, start_ms: int, end_ms: int, full_days: bool = False) -> dict[str, Any]:
    structure = str(selected.structure_id)
    state = str(selected.state_mode)
    config_index = int(selected.config_index)
    idx = np.flatnonzero((events.signal_time.to_numpy(np.int64) >= start_ms) & (events.signal_time.to_numpy(np.int64) < end_ms) & (events.structure_id.to_numpy() == structure))
    scores = predict(model, events, idx)
    mask = make_candidate_mask(events, structure, state, scores, threshold)
    metric_fn = metric_for_full_days if full_days else metric_for_mask
    return metric_fn(events, labels, exits, mask, config_index, start_ms, end_ms)


# This global is only used by the compact fold helper to avoid copying a large
# exits matrix through every call.  It is set in main before any fold runs.
exits_global: np.ndarray


def main() -> None:
    global exits_global
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    study_start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    old_oos_end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE).symbol.astype(str).tolist()
    missing = [s for s in symbols if not (DATA / "3m" / f"{s}_3m.csv").exists() or not (DATA / "15m" / f"{s}_15m.csv").exists()]
    if missing:
        raise RuntimeError(f"round6 missing required symbols/timeframes: {missing[:5]}")
    extension_end = int(pd.read_csv(DATA / "3m" / f"{symbols[0]}_3m.csv", usecols=["close_time"]).close_time.max()) + 1
    print(f"structures={len(STRUCTURES)} states={len(STATE_MODES)} exits={len(EXIT_CONFIGS)} data_end={extension_end}", flush=True)

    event_path = OUT / "ranked_candidate_events.csv"
    label_path = OUT / "ranked_labels_and_exits.npz"
    if event_path.exists() and label_path.exists():
        events = pd.read_csv(event_path)
        cache = np.load(label_path)
        labels, exits = cache["labels"], cache["exits"]
        print(f"reused cached events={len(events)} labels={labels.shape}", flush=True)
        # Reuse requires the same continuation data and frozen structure list.
        if len(labels) != len(events):
            raise RuntimeError("ranked cache length mismatch")
    else:
        events, arrays_by_symbol = build_events(symbols)
        events.to_csv(event_path, index=False)
        labels, exits = label_all(events, arrays_by_symbol)
        np.savez_compressed(label_path, labels=labels, exits=exits)
    exits_global = exits

    dev_span = dev_end - study_start
    folds = [
        {"fold": 1, "train_start": study_start, "val_start": study_start + dev_span * 2 // 10 + PURGE_BARS * STEP_MS, "val_end": study_start + dev_span * 4 // 10},
        {"fold": 2, "train_start": study_start, "val_start": study_start + dev_span * 4 // 10 + PURGE_BARS * STEP_MS, "val_end": study_start + dev_span * 6 // 10},
        {"fold": 3, "train_start": study_start, "val_start": study_start + dev_span * 6 // 10 + PURGE_BARS * STEP_MS, "val_end": study_start + dev_span * 8 // 10},
    ]
    fold_tables: list[pd.DataFrame] = []
    for config_index, config in enumerate(EXIT_CONFIGS):
        for fold in folds:
            table, _ = fit_and_score_fold(events, labels, fold, config_index)
            fold_tables.append(table)
            print(f"evaluated exit={config['name']} fold={fold['fold']} rows={len(table)}", flush=True)
    detail = pd.concat(fold_tables, ignore_index=True)
    detail.to_csv(OUT / "ranked_development_folds.csv", index=False)
    summary, selected = choose_summary(detail)
    summary["selected_for_oos"] = (
        (summary.structure_id == selected.structure_id) & (summary.state_mode == selected.state_mode)
        & (summary.score_quantile == selected.score_quantile) & (summary.config_index == selected.config_index)
    )
    summary.to_csv(OUT / "ranked_development_summary.csv", index=False)
    print("selected", selected.to_dict(), flush=True)

    model, threshold = final_model(events, labels, selected, dev_end)
    final_oos = run_metric_with_model(events, labels, exits, selected, model, threshold, dev_end, extension_end)
    old_oos = run_metric_with_model(events, labels, exits, selected, model, threshold, dev_end, old_oos_end)
    continuation = run_metric_with_model(events, labels, exits, selected, model, threshold, old_oos_end, extension_end)
    target_met = bool(final_oos["signals_min_day"] >= 50 and final_oos["win_rate_pct"] >= 70.0 and final_oos["net_sum_pct"] > 0.0)
    result = {
        "status": "PASS", "study": "top_bottom_causal_ranked_filter", "data_root": str(DATA),
        "symbols": len(symbols), "structure_count": len(STRUCTURES), "state_count": len(STATE_MODES),
        "development_boundary": pd.to_datetime(dev_end, unit="ms", utc=True).isoformat(),
        "old_round5_oos_boundary": pd.to_datetime(old_oos_end, unit="ms", utc=True).isoformat(),
        "extension_end": pd.to_datetime(extension_end, unit="ms", utc=True).isoformat(),
        "selected": {**selected.to_dict(), "exit_name": EXIT_CONFIGS[int(selected.config_index)]["name"], "score_threshold": threshold},
        "development_selected": selected.to_dict(), "round5_comparable_oos": old_oos,
        "continuation_after_round5": continuation, "frozen_oos_round6": final_oos,
        "target_met": target_met, "real_orders_allowed": False,
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "notes": [
            "The top/bottom channel is causal; entries use the next 3m open.",
            "The ridge score is fit only on pre-validation data and the final score threshold is fit before dev_end.",
            "All labels require a complete holding window; same-symbol positions are non-overlapping.",
            "A catastrophe stop is a risk backstop, not evidence that unlimited holding is safe.",
        ],
    }
    (OUT / "ranked_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
