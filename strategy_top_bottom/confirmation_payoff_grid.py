#!/usr/bin/env python3
"""Causal confirmation-entry and payoff-geometry study.

The earlier studies showed that the top/bottom event often wins a small
mid-channel move, while a minority of trend-continuation trades consumes the
profit.  This study changes the mechanism rather than searching another stop
percentage:

* the event can be entered immediately or only after one/two completed 3m
  candles confirm the reversal;
* the target can be the midpoint, 75% of the channel, or the opposite band;
* the stop is either a fixed backstop or a causal channel invalidation stop;
* a close back through the extreme can trigger a delayed failure exit;
* 1m/3m/5m/15m EMA state is used only as a predeclared state filter.

All candidate rules are declared before the walk-forward evaluation.  June
has three rolling validation folds; the selected rule is frozen before the
round6 continuation test.  It is research code only and never places orders.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import ranked_top_bottom_research as r


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HIST_DATA = ROOT / "kline_pretest_2026_06"
FORWARD_DATA = ROOT / "kline_rolling_round6_day1"
HIST_EVENTS = HERE / "results_cross_period" / "history_events.csv"
FORWARD_EVENTS = HERE / "results_ranked" / "ranked_candidate_events.csv"
OUT = HERE / "results_confirmation_payoff"
OUT.mkdir(parents=True, exist_ok=True)

STRUCTURE_ID = "same_reclaim_w60"
TIMEFRAMES = ("1m", "3m", "5m", "15m")
WARMUP_MS = 200 * 900_000
PURGE_BARS = 960
PURGE_MS = PURGE_BARS * r.STEP_MS

# These candidates are fixed before the test.  The grid is deliberately
# compact: broad enough to test the mechanism, small enough to preserve an
# interpretable out-of-sample comparison.
ENTRY_MODES: tuple[dict[str, Any], ...] = (
    {"name": "immediate", "delay": 1, "confirm_bars": 0, "confirm_atr": 0.0},
    {"name": "confirm1_close", "delay": 2, "confirm_bars": 1, "confirm_atr": 0.0},
    {"name": "confirm1_025atr", "delay": 2, "confirm_bars": 1, "confirm_atr": 0.25},
    {"name": "confirm2_close", "delay": 3, "confirm_bars": 2, "confirm_atr": 0.0},
)

EXIT_CONFIGS: tuple[dict[str, Any], ...] = (
    {
        "name": "mid_fixed5_24h",
        "target_fraction": 0.50,
        "stop_mode": "fixed",
        "stop_pct": 0.05,
        "failure_bars": None,
        "hold": 480,
    },
    {
        "name": "mid_fixed7_fail8_24h",
        "target_fraction": 0.50,
        "stop_mode": "fixed",
        "stop_pct": 0.07,
        "failure_bars": 8,
        "hold": 480,
    },
    {
        "name": "mid_fixed10_fail8_24h",
        "target_fraction": 0.50,
        "stop_mode": "fixed",
        "stop_pct": 0.10,
        "failure_bars": 8,
        "hold": 480,
    },
    {
        "name": "target75_fixed7_fail8_24h",
        "target_fraction": 0.75,
        "stop_mode": "fixed",
        "stop_pct": 0.07,
        "failure_bars": 8,
        "hold": 480,
    },
    {
        "name": "target100_fixed7_fail8_48h",
        "target_fraction": 1.00,
        "stop_mode": "fixed",
        "stop_pct": 0.07,
        "failure_bars": 8,
        "hold": 960,
    },
    {
        "name": "target75_channel1atr_fail8_24h",
        "target_fraction": 0.75,
        "stop_mode": "channel",
        "stop_atr": 1.0,
        "failure_bars": 8,
        "hold": 480,
    },
    {
        "name": "target100_channel1atr_fail8_24h",
        "target_fraction": 1.00,
        "stop_mode": "channel",
        "stop_atr": 1.0,
        "failure_bars": 8,
        "hold": 480,
    },
)

STATE_MODES = (
    "all",
    "not_countertrend_3of4",
    "range_or_aligned_3of4",
    "aligned_3of4",
)


def common_symbols() -> list[str]:
    universe = pd.read_csv(r.UNIVERSE).symbol.astype(str).tolist()
    symbols = [
        symbol
        for symbol in universe
        if all(
            (root / tf / f"{symbol}_{tf}.csv").exists()
            for root in (HIST_DATA, FORWARD_DATA)
            for tf in TIMEFRAMES
        )
    ]
    if len(symbols) < 90:
        raise RuntimeError(f"too few common symbols: {len(symbols)}")
    return symbols


def load_period_events(path: Path, symbols: list[str]) -> pd.DataFrame:
    events = pd.read_csv(path)
    events = events[(events.symbol.isin(symbols)) & (events.structure_id == STRUCTURE_ID)].copy()
    if events.empty:
        raise RuntimeError(f"no {STRUCTURE_ID} events in {path}")
    events = events.sort_values(["signal_time", "symbol", "side"], kind="stable").reset_index(drop=True)
    # The first 200 15m bars are a fixed warmup.  The 3m event itself uses only
    # completed candles; the warmup is for EMA state stabilization.
    warm_start = int(events.signal_time.min()) + WARMUP_MS
    events = events[events.signal_time >= warm_start].reset_index(drop=True)
    return events


def load_arrays(data_root: Path, symbols: list[str]) -> dict[str, dict[str, np.ndarray]]:
    """Load 3m execution arrays plus causal 1m/5m/15m EMA states."""
    r.DATA = data_root
    btc = r.make_tf_features(data_root / "15m" / "BTCUSDT_15m.csv")
    result: dict[str, dict[str, np.ndarray]] = {}
    for number, symbol in enumerate(symbols, start=1):
        frame, arrays = r.prepare_symbol(symbol, btc)
        close_times = frame.close_time.to_numpy(np.int64)
        for tf in ("1m", "5m"):
            feature = r.make_tf_features(data_root / tf / f"{symbol}_{tf}.csv")
            arrays[f"{tf}_spread"] = r.map_completed(feature["times"], feature["spread"], close_times)
            arrays[f"{tf}_adx"] = r.map_completed(feature["times"], feature["adx"], close_times)
        result[symbol] = arrays
        if number % 20 == 0 or number == len(symbols):
            print(f"prepared {data_root.name} {number}/{len(symbols)}", flush=True)
    return result


def augment_events(events: pd.DataFrame, arrays: dict[str, dict[str, np.ndarray]]) -> pd.DataFrame:
    """Attach 1m/5m causal state at each completed 3m event."""
    output = events.copy()
    output["tf1_spread"] = np.nan
    output["tf5_spread"] = np.nan
    output["tf1_adx"] = np.nan
    output["tf5_adx"] = np.nan
    for symbol, group in output.groupby("symbol", sort=False):
        positions = group.index.to_numpy(np.int64)
        idx = group.idx.to_numpy(np.int64)
        a = arrays[symbol]
        valid = (idx >= 0) & (idx < len(a["close"]))
        safe = np.clip(idx, 0, len(a["close"]) - 1)
        output.loc[positions[valid], "tf1_spread"] = a["1m_spread"][safe[valid]]
        output.loc[positions[valid], "tf5_spread"] = a["5m_spread"][safe[valid]]
        output.loc[positions[valid], "tf1_adx"] = a["1m_adx"][safe[valid]]
        output.loc[positions[valid], "tf5_adx"] = a["5m_adx"][safe[valid]]
    return output


def build_entry_indices(events: pd.DataFrame, arrays: dict[str, dict[str, np.ndarray]], mode: dict[str, Any]) -> np.ndarray:
    """Return causal execution indices; failed confirmations are -1."""
    base_idx = events.idx.to_numpy(np.int64)
    side = events.side.to_numpy(np.int8)
    out = base_idx + int(mode["delay"])
    if int(mode["confirm_bars"]) == 0:
        return out

    valid = np.ones(len(events), dtype=bool)
    threshold = float(mode["confirm_atr"])
    for symbol, group in events.groupby("symbol", sort=False):
        positions = group.index.to_numpy(np.int64)
        idx = group.idx.to_numpy(np.int64)
        sides = group.side.to_numpy(np.int8)
        a = arrays[symbol]
        n = len(a["close"])
        local_valid = (idx >= 0) & (idx + int(mode["confirm_bars"]) < n)
        local_ok = local_valid.copy()
        for bar in range(1, int(mode["confirm_bars"]) + 1):
            prior = np.clip(idx + bar - 1, 0, n - 1)
            current = np.clip(idx + bar, 0, n - 1)
            # Confirmation is a completed 3m close moving in the reversal
            # direction.  ATR is measured at the event candle, never after it.
            move = sides * (a["close"][current] - a["close"][prior])
            local_ok &= move >= threshold * np.maximum(a["atr"][np.clip(idx, 0, n - 1)], 1e-12)
        valid[positions] = local_ok
    out[~valid] = -1
    return out


def state_mask(events: pd.DataFrame, mode: str) -> np.ndarray:
    if mode == "all":
        return np.ones(len(events), dtype=bool)
    side = events.side.to_numpy(float)
    # These are side-adjusted: positive means the EMA direction agrees with
    # the reversal trade, negative means the trade fights that timeframe.
    alignments = np.column_stack(
        [
            side * events.ema3_align.to_numpy(float),
            side * events.tf1_spread.to_numpy(float),
            side * events.tf5_spread.to_numpy(float),
            side * events.ema15_align.to_numpy(float),
        ]
    )
    finite = np.isfinite(alignments).all(axis=1)
    aligned_count = (alignments > 0.0).sum(axis=1)
    strong_counter_count = (alignments < -0.005).sum(axis=1)
    low_state = (np.abs(alignments) <= 0.010).all(axis=1)
    if mode == "not_countertrend_3of4":
        return finite & (strong_counter_count <= 1)
    if mode == "range_or_aligned_3of4":
        return finite & (low_state | (aligned_count >= 3))
    if mode == "aligned_3of4":
        return finite & (aligned_count >= 3)
    raise ValueError(mode)


def label_group(
    group: pd.DataFrame,
    arrays: dict[str, np.ndarray],
    config: dict[str, Any],
) -> tuple[np.ndarray, np.ndarray]:
    """Label one symbol with realistic target, stop, failure and timeout exits."""
    entry_idx = group.entry_idx.to_numpy(np.int64)
    side = group.side.to_numpy(np.int8)
    n = len(arrays["open"])
    hold = int(config["hold"])
    offsets = np.arange(hold + 2, dtype=np.int64)
    matrix_idx = entry_idx[:, None] + offsets[None, :]
    valid_matrix = matrix_idx >= 0
    valid_matrix &= matrix_idx < n
    safe_idx = np.clip(matrix_idx, 0, n - 1)
    open_m = arrays["open"][safe_idx]
    high_m = arrays["high"][safe_idx]
    low_m = arrays["low"][safe_idx]
    close_m = arrays["close"][safe_idx]
    safe_entry = np.clip(entry_idx, 0, n - 1)
    entry_raw = arrays["open"][safe_entry]
    entry_fill = entry_raw * (1.0 + r.SLIP_SIDE * side)

    top = group.top.to_numpy(float)
    bottom = group.bottom.to_numpy(float)
    width = np.maximum(top - bottom, 0.0)
    fraction = float(config["target_fraction"])
    target = np.where(side == 1, bottom + fraction * width, top - fraction * width)
    target_floor_pct = float(config.get("target_floor_pct", 0.0))
    if target_floor_pct > 0.0:
        target_distance = side * (target - entry_fill) / np.maximum(np.abs(entry_fill), 1e-12)
        floor_target = entry_fill * (1.0 + target_floor_pct * side)
        target = np.where(target_distance < target_floor_pct, floor_target, target)
    target_valid = side * (target - entry_fill) > 0.0

    if config["stop_mode"] == "fixed":
        stop = entry_fill * (1.0 - float(config["stop_pct"]) * side)
    elif config["stop_mode"] == "channel":
        atr = np.maximum(group.atr.to_numpy(float), entry_fill * 1e-6)
        stop = np.where(side == 1, bottom - float(config["stop_atr"]) * atr, top + float(config["stop_atr"]) * atr)
    else:
        raise ValueError(config["stop_mode"])
    stop_valid = side * (entry_fill - stop) > 0.0
    valid_trade = target_valid & stop_valid & (entry_idx >= 0) & (entry_idx < n) & ((entry_idx + hold) < n)

    stop_hit = (((side[:, None] == 1) & (open_m <= stop[:, None])) | ((side[:, None] == -1) & (open_m >= stop[:, None])))
    stop_hit |= (((side[:, None] == 1) & (low_m <= stop[:, None])) | ((side[:, None] == -1) & (high_m >= stop[:, None])))
    target_hit = (((side[:, None] == 1) & (open_m >= target[:, None])) | ((side[:, None] == -1) & (open_m <= target[:, None])))
    target_hit |= (((side[:, None] == 1) & (high_m >= target[:, None])) | ((side[:, None] == -1) & (low_m <= target[:, None])))
    stop_hit &= valid_matrix
    target_hit &= valid_matrix

    failure_hit = np.zeros_like(stop_hit, dtype=bool)
    failure_bars = config.get("failure_bars")
    if failure_bars is not None:
        grace = int(failure_bars)
        if grace < hold:
            broken = (((side[:, None] == 1) & (close_m < bottom[:, None])) | ((side[:, None] == -1) & (close_m > top[:, None])))
            # A close at offset j is actionable at the next open j+1.  The
            # first grace bars are deliberately ignored to avoid treating the
            # normal post-entry retest as an immediate failure.
            failure_hit[:, grace + 1 : hold + 1] = broken[:, grace:hold]
            failure_hit &= valid_matrix

    hit = stop_hit | failure_hit | target_hit
    has_hit = hit.any(axis=1)
    first_offset = np.argmax(hit, axis=1)
    timeout_offset = np.minimum(hold, np.maximum(0, n - 1 - entry_idx))
    chosen_offset = np.where(has_hit, first_offset, timeout_offset)
    row_index = np.arange(len(group))
    chosen_idx = safe_idx[row_index, chosen_offset].astype(np.int64)
    stop_chosen = stop_hit[row_index, chosen_offset]
    failure_chosen = failure_hit[row_index, chosen_offset] & ~stop_chosen
    target_chosen = target_hit[row_index, chosen_offset] & ~stop_chosen & ~failure_chosen
    raw_exit = close_m[row_index, chosen_offset].copy()
    raw_exit[stop_chosen] = stop[stop_chosen]
    raw_exit[failure_chosen] = open_m[row_index, chosen_offset][failure_chosen]
    raw_exit[target_chosen] = target[target_chosen]
    open_chosen = open_m[row_index, chosen_offset]
    gap_stop = (stop_chosen & (side == 1) & (open_chosen < raw_exit)) | (stop_chosen & (side == -1) & (open_chosen > raw_exit))
    raw_exit[gap_stop] = open_chosen[gap_stop]
    exit_fill = raw_exit * (1.0 - r.SLIP_SIDE * side)
    execution = (exit_fill - entry_fill) / entry_fill * side
    fees = r.FEE_SIDE * (1.0 + exit_fill / entry_fill)
    label = execution - fees
    label[~valid_trade] = np.nan
    chosen_idx[~valid_trade] = -1
    return label, chosen_idx


def label_period(
    events: pd.DataFrame,
    arrays: dict[str, dict[str, np.ndarray]],
    entry_modes: tuple[dict[str, Any], ...],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    labels = np.full((len(events), len(entry_modes), len(EXIT_CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(entry_modes), len(EXIT_CONFIGS)), -1, dtype=np.int64)
    entry_indices = np.full((len(events), len(entry_modes)), -1, dtype=np.int64)
    for entry_index, mode in enumerate(entry_modes):
        entry_indices[:, entry_index] = build_entry_indices(events, arrays, mode)
        mode_events = events.copy()
        mode_events["entry_idx"] = entry_indices[:, entry_index]
        for symbol, group in mode_events.groupby("symbol", sort=False):
            positions = group.index.to_numpy(np.int64)
            for config_index, config in enumerate(EXIT_CONFIGS):
                labels[positions, entry_index, config_index], exits[positions, entry_index, config_index] = label_group(group, arrays[symbol], config)
        print(f"labeled entry={mode['name']}", flush=True)
    return labels, exits, entry_indices


def period_bounds(events: pd.DataFrame) -> tuple[int, int]:
    start = int(events.signal_time.min())
    end = int(events.signal_time.max()) + r.STEP_MS
    max_hold = max(int(config["hold"]) for config in EXIT_CONFIGS)
    max_delay = max(int(mode["delay"]) for mode in ENTRY_MODES)
    return start, end - (max_hold + max_delay) * r.STEP_MS


def metric(
    events: pd.DataFrame,
    labels: np.ndarray,
    exits: np.ndarray,
    entry_index: int,
    config_index: int,
    mask: np.ndarray,
    start: int,
    end: int,
) -> dict[str, Any]:
    mode_events = events.copy()
    # Labels/exits already use this execution index; metric uses it for the
    # same-symbol non-overlap scheduler.
    mode_events["entry_idx"] = entry_indices_global[:, entry_index]
    return r.metric_for_full_days(mode_events, labels[:, entry_index, :], exits[:, entry_index, :], mask, config_index, start, end)


def select_summary(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(
        ["entry_mode", "exit_name", "config_index", "state_mode"], as_index=False
    ).agg(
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
    summary["risk_score"] = summary.min_net_sum_pct - 0.10 * summary.max_drawdown_pct
    feasible = summary[summary.frequency_ok & summary.win_rate_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.win_rate_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"],
        ascending=[False, False, False, False],
        kind="stable",
    ).iloc[0]
    return summary, selected


def load_or_label(
    event_path: Path,
    data_root: Path,
    symbols: list[str],
    cache_prefix: str,
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, np.ndarray]:
    events = load_period_events(event_path, symbols)
    label_path = OUT / f"{cache_prefix}_labels_v1.npz"
    if label_path.exists():
        cache = np.load(label_path)
        if cache["labels"].shape[0] == len(events) and cache["labels"].shape[1:] == (len(ENTRY_MODES), len(EXIT_CONFIGS)):
            print(f"reused {cache_prefix} labels={cache['labels'].shape}", flush=True)
            # State columns are cheap to rebuild but depend on 1m/5m values;
            # recalculate them from the current data to keep the cache honest.
            arrays = load_arrays(data_root, symbols)
            events = augment_events(events, arrays)
            return events, cache["labels"], cache["exits"], cache["entry_indices"]
    arrays = load_arrays(data_root, symbols)
    events = augment_events(events, arrays)
    labels, exits, entry_indices = label_period(events, arrays, ENTRY_MODES)
    np.savez_compressed(label_path, labels=labels, exits=exits, entry_indices=entry_indices)
    return events, labels, exits, entry_indices


# metric() receives the selected entry-index matrix without copying it through
# every grid call.  It is assigned separately for history and forward.
entry_indices_global: np.ndarray


def main() -> None:
    global entry_indices_global
    symbols = common_symbols()
    history_events, history_labels, history_exits, history_entries = load_or_label(HIST_EVENTS, HIST_DATA, symbols, "history")
    forward_events, forward_labels, forward_exits, forward_entries = load_or_label(FORWARD_EVENTS, FORWARD_DATA, symbols, "forward")
    print(f"symbols={len(symbols)} history={len(history_events)} forward={len(forward_events)}", flush=True)

    history_start, history_end = period_bounds(history_events)
    forward_start, forward_end = period_bounds(forward_events)
    span = history_end - history_start
    folds = [
        {"fold": 1, "val_start": history_start + span * 2 // 10 + PURGE_MS, "val_end": history_start + span * 4 // 10},
        {"fold": 2, "val_start": history_start + span * 4 // 10 + PURGE_MS, "val_end": history_start + span * 6 // 10},
        {"fold": 3, "val_start": history_start + span * 6 // 10 + PURGE_MS, "val_end": history_start + span * 8 // 10},
    ]

    entry_indices_global = history_entries
    rows: list[dict[str, Any]] = []
    for entry_index, entry_mode in enumerate(ENTRY_MODES):
        for config_index, config in enumerate(EXIT_CONFIGS):
            for fold in folds:
                time_mask = (history_events.signal_time.to_numpy(np.int64) >= fold["val_start"]) & (history_events.signal_time.to_numpy(np.int64) < fold["val_end"])
                for state in STATE_MODES:
                    mask = time_mask & state_mask(history_events, state)
                    stats = metric(history_events, history_labels, history_exits, entry_index, config_index, mask, fold["val_start"], fold["val_end"])
                    rows.append(
                        {
                            "entry_mode": entry_mode["name"],
                            "exit_name": config["name"],
                            "config_index": config_index,
                            "state_mode": state,
                            "fold": fold["fold"],
                            **stats,
                        }
                    )
            print(f"completed development entry={entry_mode['name']} exit={config['name']}", flush=True)

    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "development_folds.csv", index=False)
    summary, selected = select_summary(detail)
    summary["selected_for_forward"] = (
        (summary.entry_mode == selected.entry_mode)
        & (summary.exit_name == selected.exit_name)
        & (summary.config_index == selected.config_index)
        & (summary.state_mode == selected.state_mode)
    )
    summary.to_csv(OUT / "development_summary.csv", index=False)
    print("development selected", selected.to_dict(), flush=True)

    selected_entry_index = next(i for i, mode in enumerate(ENTRY_MODES) if mode["name"] == selected.entry_mode)
    selected_config_index = int(selected.config_index)
    entry_indices_global = forward_entries
    forward_time_mask = (forward_events.signal_time.to_numpy(np.int64) >= forward_start) & (forward_events.signal_time.to_numpy(np.int64) < forward_end)
    selected_mask = forward_time_mask & state_mask(forward_events, str(selected.state_mode))
    forward_selected = metric(
        forward_events,
        forward_labels,
        forward_exits,
        selected_entry_index,
        selected_config_index,
        selected_mask,
        forward_start,
        forward_end,
    )

    grid_rows: list[dict[str, Any]] = []
    for _, row in summary.iterrows():
        entry_index = next(i for i, mode in enumerate(ENTRY_MODES) if mode["name"] == row.entry_mode)
        mask = forward_time_mask & state_mask(forward_events, str(row.state_mode))
        stats = metric(forward_events, forward_labels, forward_exits, entry_index, int(row.config_index), mask, forward_start, forward_end)
        grid_rows.append(
            {
                "entry_mode": row.entry_mode,
                "exit_name": row.exit_name,
                "config_index": int(row.config_index),
                "state_mode": row.state_mode,
                "selected_on_development": bool(row.selected_for_forward),
                **stats,
            }
        )
    forward_grid = pd.DataFrame(grid_rows)
    forward_grid.to_csv(OUT / "forward_comparison.csv", index=False)

    target_met = bool(
        forward_selected["signals_min_day"] >= 50
        and forward_selected["win_rate_pct"] >= 70.0
        and forward_selected["net_sum_pct"] > 0.0
    )
    result = {
        "status": "PASS",
        "study": "top_bottom_confirmation_payoff_grid",
        "timeframes": list(TIMEFRAMES),
        "common_symbols": len(symbols),
        "structure_id": STRUCTURE_ID,
        "history_events": len(history_events),
        "forward_events": len(forward_events),
        "entry_modes": ENTRY_MODES,
        "exit_configs": EXIT_CONFIGS,
        "state_modes": list(STATE_MODES),
        "development_selected": selected.to_dict(),
        "forward_selected": forward_selected,
        "target_met": target_met,
        "real_orders_allowed": False,
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "notes": [
            "Entry confirmation uses only completed 3m candles and enters at the following 3m open.",
            "1m/5m/15m EMA state is mapped only from completed source candles.",
            "The forward period is never used for selection; forward_comparison is diagnostic only.",
            "Same-symbol overlap is disallowed, which is stricter than only blocking same-direction overlap.",
            "No real orders are authorized unless all frequency, win-rate and positive-net conditions pass in frozen forward data.",
        ],
    }
    (OUT / "selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# 顶底反转确认入场与收益结构测试",
        "",
        f"固定 3m `{STRUCTURE_ID}`，使用共同 {len(symbols)} 个币的 1m/3m/5m/15m 数据。",
        "",
        f"开发期选择：entry=`{selected.entry_mode}`，exit=`{selected.exit_name}`，状态=`{selected.state_mode}`。",
        f"冻结前向：胜率 {forward_selected['win_rate_pct']:.2f}%，净收益和 {forward_selected['net_sum_pct']:.2f}pp，Profit Factor {forward_selected['profit_factor']:.3f}，最大回撤 {forward_selected['max_drawdown_pct']:.2f}pp，日均信号 {forward_selected['signals_per_day']:.2f}，最少完整日信号 {forward_selected['signals_min_day']}。",
        "",
        "本测试重点是延迟确认、扩大目标和失败退出；前向不满足三项目标时不授权实盘。",
    ]
    (OUT / "CONFIRMATION_PAYOFF_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
