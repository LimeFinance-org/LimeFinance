#!/usr/bin/env python3
"""Qlib multi-timeframe state + top/bottom event ranking.

Only 1m, 3m, 5m and 15m are used.  The 3m top/bottom event is fixed before
the forward period is evaluated; Qlib receives completed multi-timeframe
features and ranks the event's post-cost outcome.  This is deliberately
separate from the previous 3m/15m-only experiment.

Protocol
--------
* June data is used for three causal development folds with a 480-bar purge.
* Round6 is a frozen forward period; no forward label chooses a state or
  quantile.
* A feature from a larger timeframe is mapped only after that candle closes.
* The original simulator remains responsible for next-open execution, fees,
  slippage, same-symbol non-overlap, stop precedence and gaps.
* No 1h or 4h data is read by this script.

Research code only.  It never places live orders.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
STRATEGY_DIR = HERE.parent
ROOT = STRATEGY_DIR.parent
sys.path.insert(0, str(HERE))

import qlib_event_ranker as q  # noqa: E402


HIST_DATA = ROOT / "kline_pretest_2026_06"
FORWARD_DATA = ROOT / "kline_rolling_round6_day1"
HIST_EVENTS = STRATEGY_DIR / "results_cross_period" / "history_events.csv"
HIST_CACHE = STRATEGY_DIR / "results_cross_period" / "history_labels_and_exits.npz"
FORWARD_EVENTS = STRATEGY_DIR / "results_ranked" / "ranked_candidate_events.csv"
FORWARD_CACHE = STRATEGY_DIR / "results_ranked" / "ranked_labels_and_exits.npz"
OUT = HERE / "mtf_results"
OUT.mkdir(parents=True, exist_ok=True)

TIMEFRAMES = ("1m", "3m", "5m", "15m")
TF_STEPS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
STRUCTURE_ID = q.STRUCTURE_ID
EXIT_INDEX = q.EXIT_INDEX
EXIT_NAME = q.EXIT_NAME
PURGE_MS = q.PURGE_MS
WARMUP_15M_BARS = 200
STATE_MODES = ("all", "avoid_countertrend", "aligned_2of4", "range_2of4", "range_or_aligned")
SCORE_QUANTILES = (0.40, 0.50, 0.60, 0.70, 0.80)

BASE_FEATURES = tuple(q.r.FEATURES)
TF_FEATURE_SUFFIXES = ("align", "slope", "rsi_extreme", "adx", "atr_pct", "stack", "range")
BTC_FEATURE_SUFFIXES = ("align", "slope", "adx", "stack", "range")
AGG_FEATURES = (
    "mtf_align_mean", "mtf_align_min", "mtf_align_max", "mtf_stack_sum",
    "mtf_agree_count", "mtf_counter_count", "mtf_range_count", "mtf_range_flag",
    "btc_align_mean", "btc_stack_sum", "btc_agree_count", "btc_counter_count",
)


def feature_names() -> tuple[str, ...]:
    names = list(BASE_FEATURES)
    names.extend(f"mtf_{tf}_{suffix}" for tf in TIMEFRAMES for suffix in TF_FEATURE_SUFFIXES)
    names.extend(f"btc_{tf}_{suffix}" for tf in TIMEFRAMES for suffix in BTC_FEATURE_SUFFIXES)
    names.extend(AGG_FEATURES)
    return tuple(names)


FEATURES = feature_names()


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
    true_range = np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))
    return pd.Series(true_range).ewm(span=14, adjust=False).mean().to_numpy(float)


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
    true_range = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    smooth_tr = pd.Series(true_range).ewm(span=14, adjust=False).mean().to_numpy(float)
    smooth_plus = pd.Series(plus_dm).ewm(span=14, adjust=False).mean().to_numpy(float)
    smooth_minus = pd.Series(minus_dm).ewm(span=14, adjust=False).mean().to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = 100.0 * smooth_plus / smooth_tr
        minus_di = 100.0 * smooth_minus / smooth_tr
        dx = 100.0 * np.abs(plus_di - minus_di) / (plus_di + minus_di)
    dx[~np.isfinite(dx)] = 0.0
    return pd.Series(dx).ewm(span=14, adjust=False).mean().to_numpy(float)


def load_tf(path: Path, timeframe: str) -> dict[str, np.ndarray]:
    frame = pd.read_csv(path, usecols=["open_time", "close_time", "high", "low", "close"])
    frame = frame.sort_values("open_time").reset_index(drop=True)
    times = frame.open_time.to_numpy(np.int64)
    step = TF_STEPS[timeframe]
    if len(frame) < 300 or np.any(np.diff(times) != step):
        raise RuntimeError(f"invalid {timeframe} continuity: {path}")
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    close = frame.close.to_numpy(float)
    e34, e60, e80, e200 = (ema(close, length) for length in (34, 60, 80, 200))
    safe_close = np.maximum(np.abs(close), 1e-12)
    spread = (e34 - e200) / safe_close
    slope = np.zeros(len(close), dtype=float)
    slope[4:] = (e34[4:] - e34[:-4]) / np.maximum(np.abs(close[4:]), 1e-12)
    adx = adx14(high, low, close)
    atr = atr14(high, low, close)
    with np.errstate(divide="ignore", invalid="ignore"):
        rsi_extreme = (50.0 - rsi(close)) / 50.0
    return {
        "close_time": frame.close_time.to_numpy(np.int64),
        "spread": spread,
        "slope": slope,
        "rsi_extreme": rsi_extreme,
        "adx": adx / 100.0,
        "atr_pct": atr / safe_close,
        "strict_long": (close > e34) & (e34 > e60) & (e60 > e80) & (e80 > e200),
        "strict_short": (close < e34) & (e34 < e60) & (e60 < e80) & (e80 < e200),
    }


def map_completed(source_times: np.ndarray, source_values: np.ndarray, target_times: np.ndarray) -> np.ndarray:
    index = np.searchsorted(source_times, target_times, side="right") - 1
    output = np.full(len(target_times), np.nan, dtype=float)
    valid = index >= 0
    output[valid] = source_values[index[valid]]
    return output


def fixed_period(event_path: Path, cache_path: Path, data_root: Path, symbols: list[str]) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    events = pd.read_csv(event_path)
    cache = np.load(cache_path)
    labels = cache["labels"]
    exits = cache["exits"]
    if len(events) != len(labels) or labels.shape != exits.shape:
        raise RuntimeError(f"cache mismatch: {event_path}")
    common_mask = events.symbol.isin(symbols).to_numpy()
    structure_mask = events.structure_id.to_numpy() == STRUCTURE_ID
    complete_mask = np.isfinite(labels[:, EXIT_INDEX])
    keep = common_mask & structure_mask & complete_mask
    events = events.loc[keep].reset_index(drop=True)
    labels = labels[keep]
    exits = exits[keep]
    if len(events) < 1000:
        raise RuntimeError(f"too few fixed events in {data_root}: {len(events)}")
    return events, labels, exits


def common_symbols() -> list[str]:
    universe = pd.read_csv(q.r.UNIVERSE).symbol.astype(str).tolist()
    output = []
    for symbol in universe:
        if all((HIST_DATA / tf / f"{symbol}_{tf}.csv").exists() and (FORWARD_DATA / tf / f"{symbol}_{tf}.csv").exists() for tf in TIMEFRAMES):
            output.append(symbol)
    if len(output) < 90:
        raise RuntimeError(f"common four-timeframe universe too small: {len(output)}")
    return output


def add_mtf_features(events: pd.DataFrame, data_root: Path) -> pd.DataFrame:
    """Attach only completed 1m/3m/5m/15m features to fixed events."""

    output = events.copy()
    values = {name: np.full(len(events), np.nan, dtype=float) for name in FEATURES if name not in BASE_FEATURES}
    btc_by_tf = {tf: load_tf(data_root / tf / f"BTCUSDT_{tf}.csv", tf) for tf in TIMEFRAMES}
    for number, (symbol, group) in enumerate(events.groupby("symbol", sort=True), start=1):
        positions = group.index.to_numpy(np.int64)
        side = group.side.to_numpy(float)
        # signal_time is the 3m candle open; its completed close is the last
        # instant at signal_time + 3m.  Higher-TF values are mapped only if
        # their own close_time is no later than that instant.
        target_close = group.signal_time.to_numpy(np.int64) + q.r.STEP_MS - 1
        side_aligns: list[np.ndarray] = []
        side_stacks: list[np.ndarray] = []
        range_flags: list[np.ndarray] = []
        btc_aligns: list[np.ndarray] = []
        btc_stacks: list[np.ndarray] = []
        for tf in TIMEFRAMES:
            data = load_tf(data_root / tf / f"{symbol}_{tf}.csv", tf)
            source_times = data["close_time"]
            spread = map_completed(source_times, data["spread"], target_close)
            slope = map_completed(source_times, data["slope"], target_close)
            rsi_extreme = map_completed(source_times, data["rsi_extreme"], target_close)
            adx = map_completed(source_times, data["adx"], target_close)
            atr_pct = map_completed(source_times, data["atr_pct"], target_close)
            strict_long = map_completed(source_times, data["strict_long"].astype(float), target_close)
            strict_short = map_completed(source_times, data["strict_short"].astype(float), target_close)
            align = side * spread
            stack = np.where(
                ((side > 0) & (strict_long > 0.5)) | ((side < 0) & (strict_short > 0.5)),
                1.0,
                np.where(
                    ((side > 0) & (strict_short > 0.5)) | ((side < 0) & (strict_long > 0.5)),
                    -1.0,
                    0.0,
                ),
            )
            range_flag = ((np.abs(spread) <= 0.010) & (adx <= 0.25)).astype(float)
            for suffix, array in {
                "align": align,
                "slope": side * slope,
                "rsi_extreme": side * rsi_extreme,
                "adx": adx,
                "atr_pct": atr_pct,
                "stack": stack,
                "range": range_flag,
            }.items():
                values[f"mtf_{tf}_{suffix}"][positions] = array
            side_aligns.append(align)
            side_stacks.append(stack)
            range_flags.append(range_flag)

            btc = btc_by_tf[tf]
            btc_spread = map_completed(btc["close_time"], btc["spread"], target_close)
            btc_slope = map_completed(btc["close_time"], btc["slope"], target_close)
            btc_adx = map_completed(btc["close_time"], btc["adx"], target_close)
            btc_long = map_completed(btc["close_time"], btc["strict_long"].astype(float), target_close)
            btc_short = map_completed(btc["close_time"], btc["strict_short"].astype(float), target_close)
            btc_align = side * btc_spread
            btc_stack = np.where(
                ((side > 0) & (btc_long > 0.5)) | ((side < 0) & (btc_short > 0.5)),
                1.0,
                np.where(
                    ((side > 0) & (btc_short > 0.5)) | ((side < 0) & (btc_long > 0.5)),
                    -1.0,
                    0.0,
                ),
            )
            btc_range = ((np.abs(btc_spread) <= 0.010) & (btc_adx <= 0.25)).astype(float)
            for suffix, array in {
                "align": btc_align,
                "slope": side * btc_slope,
                "adx": btc_adx,
                "stack": btc_stack,
                "range": btc_range,
            }.items():
                values[f"btc_{tf}_{suffix}"][positions] = array
            btc_aligns.append(btc_align)
            btc_stacks.append(btc_stack)

        align_matrix = np.column_stack(side_aligns)
        stack_matrix = np.column_stack(side_stacks)
        range_matrix = np.column_stack(range_flags)
        btc_align_matrix = np.column_stack(btc_aligns)
        btc_stack_matrix = np.column_stack(btc_stacks)
        values["mtf_align_mean"][positions] = np.nanmean(align_matrix, axis=1)
        values["mtf_align_min"][positions] = np.nanmin(align_matrix, axis=1)
        values["mtf_align_max"][positions] = np.nanmax(align_matrix, axis=1)
        values["mtf_stack_sum"][positions] = np.nansum(stack_matrix, axis=1)
        values["mtf_agree_count"][positions] = np.sum(stack_matrix > 0, axis=1)
        values["mtf_counter_count"][positions] = np.sum(stack_matrix < 0, axis=1)
        values["mtf_range_count"][positions] = np.sum(range_matrix > 0.5, axis=1)
        values["mtf_range_flag"][positions] = (values["mtf_range_count"][positions] >= 2).astype(float)
        values["btc_align_mean"][positions] = np.nanmean(btc_align_matrix, axis=1)
        values["btc_stack_sum"][positions] = np.nansum(btc_stack_matrix, axis=1)
        values["btc_agree_count"][positions] = np.sum(btc_stack_matrix > 0, axis=1)
        values["btc_counter_count"][positions] = np.sum(btc_stack_matrix < 0, axis=1)
        if number % 10 == 0 or number == events.symbol.nunique():
            print(f"features {number}/{events.symbol.nunique()} symbols", flush=True)
    for name, array in values.items():
        output[name] = array
    return output


def state_mask(events: pd.DataFrame, mode: str) -> np.ndarray:
    if mode == "all":
        return np.ones(len(events), dtype=bool)
    counter = events.mtf_counter_count.to_numpy(float)
    aligned = events.mtf_agree_count.to_numpy(float)
    range_count = events.mtf_range_count.to_numpy(float)
    if mode == "avoid_countertrend":
        return counter <= 1.0
    if mode == "aligned_2of4":
        return aligned >= 2.0
    if mode == "range_2of4":
        return range_count >= 2.0
    if mode == "range_or_aligned":
        return (range_count >= 2.0) | (aligned >= 2.0)
    raise ValueError(mode)


def qlib_frame(events: pd.DataFrame, labels: np.ndarray, indices: np.ndarray) -> tuple[pd.DataFrame, dict[tuple[pd.Timestamp, str], int]]:
    subset = events.iloc[indices]
    x = subset.loc[:, list(FEATURES)].to_numpy(float)
    y = labels[indices, EXIT_INDEX].astype(float)
    finite = np.isfinite(x).all(axis=1) & np.isfinite(y)
    indices = indices[finite]
    subset = events.iloc[indices]
    x = subset.loc[:, list(FEATURES)].to_numpy(float)
    y = labels[indices, EXIT_INDEX].astype(float)
    dt = pd.to_datetime(subset.signal_time.to_numpy(np.int64), unit="ms", utc=True).tz_localize(None)
    instrument = subset.symbol.astype(str).to_numpy()
    index = pd.MultiIndex.from_arrays([dt, instrument], names=["datetime", "instrument"])
    if index.has_duplicates:
        raise RuntimeError("duplicate datetime/instrument in fixed event table")
    columns = pd.MultiIndex.from_tuples(
        [("feature", name) for name in FEATURES] + [("label", "target")]
    )
    frame = pd.DataFrame(np.column_stack([x, y]), index=index, columns=columns).sort_index()
    lookup = {(key[0], str(key[1])): int(row) for key, row in zip(index, indices, strict=True)}
    return frame, lookup


def qlib_dataset(frame: pd.DataFrame, train_start: int, train_end: int, predict_start: int, predict_end: int) -> q.DatasetH:
    to_dt = lambda value: pd.to_datetime(value, unit="ms", utc=True).tz_localize(None)
    train_begin = to_dt(train_start)
    train_finish = to_dt(train_end) - pd.Timedelta(1, unit="ns")
    predict_begin = to_dt(predict_start)
    predict_finish = to_dt(predict_end) - pd.Timedelta(1, unit="ns")
    return q.DatasetH(
        handler=q.DataHandlerLP.from_df(frame),
        segments={"train": (train_begin, train_finish), "predict": (predict_begin, predict_finish)},
    )


def series_to_scores(series: pd.Series, lookup: dict[tuple[pd.Timestamp, str], int], length: int) -> np.ndarray:
    output = np.full(length, np.nan, dtype=float)
    for key, value in series.items():
        row = lookup.get((pd.Timestamp(key[0]), str(key[1])))
        if row is not None:
            output[row] = float(value)
    return output


def fit_qlib(
    events: pd.DataFrame,
    labels: np.ndarray,
    frame: pd.DataFrame,
    lookup: dict[tuple[pd.Timestamp, str], int],
    train_start: int,
    train_end: int,
    predict_start: int,
    predict_end: int,
) -> tuple[np.ndarray, np.ndarray]:
    dataset = qlib_dataset(frame, train_start, train_end, predict_start, predict_end)
    train_df = dataset.prepare("train", col_set=["feature", "label"], data_key=q.DataHandlerLPBase.DK_L)
    if len(train_df) < 1000:
        raise RuntimeError(f"Qlib train segment too small: {len(train_df)}")
    model = q.LGBModel(**q.QLIB_PARAMS)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(dataset, verbose_eval=False)
    train_scores = model.predict(dataset, segment="train")
    predict_scores = model.predict(dataset, segment="predict")
    return series_to_scores(train_scores, lookup, len(events)), series_to_scores(predict_scores, lookup, len(events))


def fit_history_predict_forward(
    history_frame: pd.DataFrame,
    history_lookup: dict[tuple[pd.Timestamp, str], int],
    history_events: pd.DataFrame,
    forward_frame: pd.DataFrame,
    forward_lookup: dict[tuple[pd.Timestamp, str], int],
    forward_events: pd.DataFrame,
    train_start: int,
    train_end: int,
    forward_start: int,
    forward_end: int,
) -> tuple[np.ndarray, np.ndarray]:
    train_dataset = qlib_dataset(history_frame, train_start, train_end, train_start, train_end)
    model = q.LGBModel(**q.QLIB_PARAMS)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(train_dataset, verbose_eval=False)
    train_scores = model.predict(train_dataset, segment="predict")
    forward_dataset = q.DatasetH(
        handler=q.DataHandlerLP.from_df(forward_frame),
        segments={
            "predict": (
                pd.to_datetime(forward_start, unit="ms", utc=True).tz_localize(None),
                pd.to_datetime(forward_end, unit="ms", utc=True).tz_localize(None) - pd.Timedelta(1, unit="ns"),
            )
        },
    )
    forward_scores = model.predict(forward_dataset, segment="predict")
    return (
        series_to_scores(train_scores, history_lookup, len(history_events)),
        series_to_scores(forward_scores, forward_lookup, len(forward_events)),
    )


def metric(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, scores: np.ndarray, mode: str, threshold: float, start: int, end: int) -> dict[str, Any]:
    times = events.signal_time.to_numpy(np.int64)
    mask = (times >= start) & (times < end) & state_mask(events, mode) & np.isfinite(scores) & (scores >= threshold)
    return q.r.metric_for_full_days(events, labels, exits, mask, EXIT_INDEX, start, end)


def threshold_for(scores: np.ndarray, events: pd.DataFrame, mode: str, train_start: int, train_end: int, quantile: float) -> float:
    times = events.signal_time.to_numpy(np.int64)
    mask = (times >= train_start) & (times < train_end) & state_mask(events, mode) & np.isfinite(scores)
    return q.threshold_for(scores, mask, quantile)


def select_summary(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(["state_mode", "score_quantile"], as_index=False).agg(
        fold_count=("fold", "count"),
        mean_win_rate_pct=("win_rate_pct", "mean"),
        min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"),
        min_net_sum_pct=("net_sum_pct", "min"),
        mean_drawdown_pct=("max_drawdown_pct", "mean"),
        max_drawdown_pct=("max_drawdown_pct", "max"),
        mean_signals_per_day=("signals_per_day", "mean"),
        min_signals_per_day=("signals_min_day", "min"),
        mean_trades=("trades", "mean"),
        worst_trade_pct=("worst_trade_pct", "min"),
        p05_trade_pct=("p05_trade_pct", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    summary["win_rate_ok"] = summary.min_win_rate_pct >= 70.0
    summary["positive_ok"] = summary.min_net_sum_pct > 0.0
    summary["folds_complete"] = summary.fold_count == 3
    summary["risk_score"] = summary.min_net_sum_pct - 0.20 * summary.max_drawdown_pct
    stable = summary[summary.folds_complete]
    feasible = stable[stable.frequency_ok & stable.win_rate_ok & stable.positive_ok]
    pool = feasible if not feasible.empty else stable[stable.frequency_ok & stable.win_rate_ok]
    if pool.empty:
        pool = stable[stable.frequency_ok] if not stable[stable.frequency_ok].empty else stable
    if pool.empty:
        pool = summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"],
        ascending=[False, False, False, False],
        kind="stable",
    ).iloc[0]
    return summary, selected


def period_end(events: pd.DataFrame) -> tuple[int, int]:
    times = events.signal_time.to_numpy(np.int64)
    return int(times.min()), int(times.max()) + q.r.STEP_MS


def main() -> None:
    q.qlib_init()
    symbols = common_symbols()
    raw_history_events, raw_history_labels, raw_history_exits = fixed_period(HIST_EVENTS, HIST_CACHE, HIST_DATA, symbols)
    raw_forward_events, raw_forward_labels, raw_forward_exits = fixed_period(FORWARD_EVENTS, FORWARD_CACHE, FORWARD_DATA, symbols)
    history_start_raw, _ = period_end(raw_history_events)
    forward_start_raw, _ = period_end(raw_forward_events)
    # Drop the first 200 completed 15m candles so every timeframe has a stable
    # EMA200 warmup.  The exact same rule is applied to both periods.
    history_start = history_start_raw + WARMUP_15M_BARS * TF_STEPS["15m"]
    forward_start = forward_start_raw + WARMUP_15M_BARS * TF_STEPS["15m"]
    # The source arrays are aligned by the pre-filter event order; retain the
    # masks explicitly so labels/exits cannot be accidentally reindexed.
    hmask = raw_history_events.signal_time.to_numpy(np.int64) >= history_start
    fmask = raw_forward_events.signal_time.to_numpy(np.int64) >= forward_start
    history_events, history_labels, history_exits = raw_history_events.loc[hmask].reset_index(drop=True), raw_history_labels[hmask], raw_history_exits[hmask]
    forward_events, forward_labels, forward_exits = raw_forward_events.loc[fmask].reset_index(drop=True), raw_forward_labels[fmask], raw_forward_exits[fmask]
    history_start, history_end = period_end(history_events)
    forward_start, forward_end = period_end(forward_events)
    print(f"common_symbols={len(symbols)} history_events={len(history_events)} forward_events={len(forward_events)}", flush=True)

    history_events = add_mtf_features(history_events, HIST_DATA)
    forward_events = add_mtf_features(forward_events, FORWARD_DATA)
    history_indices = np.arange(len(history_events), dtype=np.int64)
    forward_indices = np.arange(len(forward_events), dtype=np.int64)
    history_frame, history_lookup = qlib_frame(history_events, history_labels, history_indices)
    forward_frame, forward_lookup = qlib_frame(forward_events, forward_labels, forward_indices)
    print(f"qlib feature rows history={len(history_frame)} forward={len(forward_frame)} features={len(FEATURES)}", flush=True)

    detail_rows: list[dict[str, Any]] = []
    for fold in q.make_folds(history_start, history_end):
        train_end = fold["val_start"] - PURGE_MS
        train_scores, val_scores = fit_qlib(
            history_events, history_labels, history_frame, history_lookup,
            fold["train_start"], train_end, fold["val_start"], fold["val_end"],
        )
        for mode in STATE_MODES:
            for quantile in SCORE_QUANTILES:
                try:
                    threshold = threshold_for(train_scores, history_events, mode, fold["train_start"], train_end, quantile)
                except RuntimeError as exc:
                    print(f"skip fold={fold['fold']} state={mode}: {exc}", flush=True)
                    continue
                stats = metric(history_events, history_labels, history_exits, val_scores, mode, threshold, fold["val_start"], fold["val_end"])
                detail_rows.append({
                    "fold": fold["fold"], "state_mode": mode, "score_quantile": quantile,
                    "score_threshold": threshold, **stats,
                })
        print(f"completed fold {fold['fold']}", flush=True)
    detail = pd.DataFrame(detail_rows)
    detail.to_csv(OUT / "development_folds.csv", index=False)
    summary, selected = select_summary(detail)
    summary.to_csv(OUT / "development_summary.csv", index=False)
    print("development selected", selected.to_dict(), flush=True)

    final_train_end = history_end - PURGE_MS
    train_scores, forward_scores = fit_history_predict_forward(
        history_frame, history_lookup, history_events,
        forward_frame, forward_lookup, forward_events,
        history_start, final_train_end, forward_start, forward_end,
    )
    forward_rows: list[dict[str, Any]] = []
    grid: list[dict[str, Any]] = []
    for mode in STATE_MODES:
        for quantile in SCORE_QUANTILES:
            try:
                threshold = threshold_for(train_scores, history_events, mode, history_start, final_train_end, quantile)
            except RuntimeError as exc:
                print(f"skip final state={mode}: {exc}", flush=True)
                continue
            stats = metric(forward_events, forward_labels, forward_exits, forward_scores, mode, threshold, forward_start, forward_end)
            row = {
                "state_mode": mode, "score_quantile": quantile, "score_threshold": threshold,
                "selected_on_development": bool(mode == str(selected.state_mode) and quantile == float(selected.score_quantile)),
                **stats,
            }
            forward_rows.append(row)
            grid.append(row)
    forward_table = pd.DataFrame(forward_rows)
    forward_table.to_csv(OUT / "forward_comparison.csv", index=False)
    selected_forward = next(row for row in grid if row["selected_on_development"])
    result = {
        "status": "PASS",
        "study": "qlib_mtf_1m_3m_5m_15m_state_ranker",
        "timeframes": TIMEFRAMES,
        "fixed_structure": STRUCTURE_ID,
        "fixed_exit": EXIT_NAME,
        "common_symbols": len(symbols),
        "history_events": len(history_events),
        "forward_events": len(forward_events),
        "history_start": pd.to_datetime(history_start, unit="ms", utc=True).isoformat(),
        "history_end": pd.to_datetime(history_end, unit="ms", utc=True).isoformat(),
        "forward_start": pd.to_datetime(forward_start, unit="ms", utc=True).isoformat(),
        "forward_end": pd.to_datetime(forward_end, unit="ms", utc=True).isoformat(),
        "warmup_15m_bars": WARMUP_15M_BARS,
        "feature_count": len(FEATURES),
        "development_selected": selected.to_dict(),
        "forward_selected": selected_forward,
        "forward_grid": grid,
        "target_met": bool(selected_forward["signals_min_day"] >= 50 and selected_forward["win_rate_pct"] >= 70.0 and selected_forward["net_sum_pct"] > 0.0),
        "real_orders_allowed": False,
        "notes": [
            "Only 1m, 3m, 5m and 15m completed candles are used; no 1h/4h data is read.",
            "The 3m same_reclaim_w60 event and mid_cat15_48h execution label are fixed before forward evaluation.",
            "All state/quantile choices are made on June rolling folds; forward rows are diagnostic unless selected_on_development is true.",
        ],
    }
    (OUT / "mtf_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# Qlib 1m/3m/5m/15m 多周期状态实验",
        "",
        f"固定 3m 结构：`{STRUCTURE_ID}`；退出：`{EXIT_NAME}`；共同币种：{len(symbols)}。没有读取 1h 或 4h。",
        "",
        "Qlib 使用已完成的 1m、3m、5m、15m EMA34/60/80/200、ADX、斜率、RSI、ATR 和多周期一致性特征；原有执行模拟器仍负责下一根开盘、费用、滑点、同币不重叠和止损优先。",
        "",
        f"开发期选择：state=`{selected.state_mode}`，q={float(selected.score_quantile):.2f}。",
        f"冻结前向：胜率 {float(selected_forward['win_rate_pct']):.2f}%，净收益和 {float(selected_forward['net_sum_pct']):.2f}pp，最大回撤 {float(selected_forward['max_drawdown_pct']):.2f}pp，日均信号 {float(selected_forward['signals_per_day']):.2f}，最少完整日信号 {int(selected_forward['signals_min_day'])}。",
        "",
        "只有当冻结前向同时满足最少 50 个/日、胜率至少 70%、净收益为正时，才有资格进入下一轮风险审查；本脚本不会授权实盘下单。",
        "",
        "逐折结果：`development_folds.csv`；前向网格：`forward_comparison.csv`；机器汇总：`mtf_selection.json`。",
    ]
    (OUT / "MTF_RESEARCH_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
