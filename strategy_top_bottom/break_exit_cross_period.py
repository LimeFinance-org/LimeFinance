#!/usr/bin/env python3
"""Test confirmation-based channel-break exits across two periods."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import ranked_top_bottom_research as r


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HIST_DATA = ROOT / "kline_pretest_2026_06"
TEST_DATA = ROOT / "kline_rolling_round6_day1"
HIST_OUT = HERE / "results_cross_period"
TEST_OUT = HERE / "results_ranked"
OUT = HERE / "results_break_exit"
OUT.mkdir(parents=True, exist_ok=True)

EXIT_CONFIGS = (
    {"name": "mid_cat10_24h", "stop_pct": 0.10, "hold": 480, "break_atr": None, "break_n": 0},
    {"name": "mid_break05_2close_cat10_24h", "stop_pct": 0.10, "hold": 480, "break_atr": 0.5, "break_n": 2},
    {"name": "mid_break10_2close_cat10_24h", "stop_pct": 0.10, "hold": 480, "break_atr": 1.0, "break_n": 2},
    {"name": "mid_break15_2close_cat10_24h", "stop_pct": 0.10, "hold": 480, "break_atr": 1.5, "break_n": 2},
    {"name": "mid_break10_3close_cat10_24h", "stop_pct": 0.10, "hold": 480, "break_atr": 1.0, "break_n": 3},
    {"name": "mid_break10_2close_cat15_48h", "stop_pct": 0.15, "hold": 960, "break_atr": 1.0, "break_n": 2},
)


def load_events(path: Path) -> pd.DataFrame:
    return pd.read_csv(path)


def load_arrays(data_root: Path, symbols: list[str]) -> dict[str, dict[str, np.ndarray]]:
    r.DATA = data_root
    btc = r.make_tf_features(data_root / "15m" / "BTCUSDT_15m.csv")
    result: dict[str, dict[str, np.ndarray]] = {}
    for count, symbol in enumerate(symbols, start=1):
        _, arrays = r.prepare_symbol(symbol, btc)
        result[symbol] = arrays
        if count % 20 == 0 or count == len(symbols):
            print(f"prepared {data_root.name} {count}/{len(symbols)}", flush=True)
    return result


def label_group(group: pd.DataFrame, arrays: dict[str, np.ndarray], config: dict[str, object]) -> tuple[np.ndarray, np.ndarray]:
    entry_idx = group.entry_idx.to_numpy(np.int64)
    side = group.side.to_numpy(np.int8)
    n = len(arrays["open"])
    hold = int(config["hold"])
    offsets = np.arange(hold + 2, dtype=np.int64)
    matrix_idx = entry_idx[:, None] + offsets[None, :]
    valid_matrix = matrix_idx < n
    safe_idx = np.minimum(matrix_idx, n - 1)
    open_m = arrays["open"][safe_idx]
    high_m = arrays["high"][safe_idx]
    low_m = arrays["low"][safe_idx]
    close_m = arrays["close"][safe_idx]
    entry_raw = arrays["open"][entry_idx]
    entry_fill = entry_raw * (1.0 + r.SLIP_SIDE * side)
    target = group.mid.to_numpy(float)
    target_valid = side * (target - entry_fill) > 0.0
    stop = entry_fill * (1.0 - float(config["stop_pct"]) * side)
    valid_trade = target_valid & (entry_idx >= 0) & (entry_idx < n) & ((entry_idx + hold + 1) < n)

    stop_hit = (((side[:, None] == 1) & (open_m <= stop[:, None])) | ((side[:, None] == -1) & (open_m >= stop[:, None])))
    stop_hit |= (((side[:, None] == 1) & (low_m <= stop[:, None])) | ((side[:, None] == -1) & (high_m >= stop[:, None])))
    target_hit = (((side[:, None] == 1) & (open_m >= target[:, None])) | ((side[:, None] == -1) & (open_m <= target[:, None])))
    target_hit |= (((side[:, None] == 1) & (high_m >= target[:, None])) | ((side[:, None] == -1) & (low_m <= target[:, None])))

    break_atr = config["break_atr"]
    break_hit = np.zeros_like(stop_hit, dtype=bool)
    if break_atr is not None:
        bottom = group.bottom.to_numpy(float)
        top = group.top.to_numpy(float)
        atr = group.atr.to_numpy(float)
        level_long = bottom - float(break_atr) * atr
        level_short = top + float(break_atr) * atr
        broken = ((side[:, None] == 1) & (close_m < level_long[:, None])) | ((side[:, None] == -1) & (close_m > level_short[:, None]))
        consecutive = int(config["break_n"])
        trigger = broken.copy()
        for lag in range(1, consecutive):
            trigger[:, lag:] &= broken[:, :-lag]
        # The close confirmation at t can only be acted on at t+1 open.
        break_hit[:, 1:] = trigger[:, :-1]

    stop_hit &= valid_matrix
    target_hit &= valid_matrix
    break_hit &= valid_matrix
    hit = stop_hit | break_hit | target_hit
    has_hit = hit.any(axis=1)
    first_offset = np.argmax(hit, axis=1)
    timeout_offset = np.minimum(hold, n - 1 - entry_idx)
    chosen_offset = np.where(has_hit, first_offset, timeout_offset)
    row_index = np.arange(len(group))
    chosen_idx = safe_idx[row_index, chosen_offset]
    stop_chosen = stop_hit[row_index, chosen_offset]
    break_chosen = break_hit[row_index, chosen_offset] & ~stop_chosen
    target_chosen = target_hit[row_index, chosen_offset] & ~stop_chosen & ~break_chosen
    raw_exit = close_m[row_index, chosen_offset].copy()
    raw_exit[stop_chosen] = stop[stop_chosen]
    raw_exit[target_chosen] = target[target_chosen]
    open_chosen = open_m[row_index, chosen_offset]
    raw_exit[break_chosen] = open_chosen[break_chosen]
    gap_stop = (stop_chosen & (side == 1) & (open_chosen < raw_exit)) | (stop_chosen & (side == -1) & (open_chosen > raw_exit))
    raw_exit[gap_stop] = open_chosen[gap_stop]
    exit_fill = raw_exit * (1.0 - r.SLIP_SIDE * side)
    execution = (exit_fill - entry_fill) / entry_fill * side
    fees = r.FEE_SIDE * (1.0 + exit_fill / entry_fill)
    label = execution - fees
    label[~valid_trade] = np.nan
    return label, chosen_idx.astype(np.int64)


def label_all(events: pd.DataFrame, arrays: dict[str, dict[str, np.ndarray]]) -> tuple[np.ndarray, np.ndarray]:
    labels = np.full((len(events), len(EXIT_CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(EXIT_CONFIGS)), -1, dtype=np.int64)
    for symbol, group in events.groupby("symbol", sort=False):
        positions = group.index.to_numpy(np.int64)
        for config_index, config in enumerate(EXIT_CONFIGS):
            labels[positions, config_index], exits[positions, config_index] = label_group(group, arrays[symbol], config)
        print(f"labeled {symbol}", flush=True)
    return labels, exits


def metric(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, mask: np.ndarray, config_index: int, start: int, end: int) -> dict[str, object]:
    return r.metric_for_full_days(events, labels, exits, mask, config_index, start, end)


def main() -> None:
    history_events = load_events(HIST_OUT / "history_events.csv")
    test_events = load_events(TEST_OUT / "ranked_candidate_events.csv")
    hist_cache_path = OUT / "history_break_labels.npz"
    test_cache_path = OUT / "test_break_labels.npz"
    hist_symbols = sorted(history_events.symbol.unique().tolist())
    test_symbols = sorted(test_events.symbol.unique().tolist())
    if hist_cache_path.exists():
        hist_cache = np.load(hist_cache_path)
        hist_labels, hist_exits = hist_cache["labels"], hist_cache["exits"]
    else:
        hist_arrays = load_arrays(HIST_DATA, hist_symbols)
        hist_labels, hist_exits = label_all(history_events, hist_arrays)
        np.savez_compressed(hist_cache_path, labels=hist_labels, exits=hist_exits)
    if test_cache_path.exists():
        test_cache = np.load(test_cache_path)
        test_labels, test_exits = test_cache["labels"], test_cache["exits"]
    else:
        test_arrays = load_arrays(TEST_DATA, test_symbols)
        test_labels, test_exits = label_all(test_events, test_arrays)
        np.savez_compressed(test_cache_path, labels=test_labels, exits=test_exits)

    hist_start = int(history_events.signal_time.min())
    hist_end = int(history_events.signal_time.max()) + r.STEP_MS
    span = hist_end - hist_start
    purge = r.PURGE_BARS * r.STEP_MS
    folds = [
        (hist_start + span * 2 // 10 + purge, hist_start + span * 4 // 10),
        (hist_start + span * 4 // 10 + purge, hist_start + span * 6 // 10),
        (hist_start + span * 6 // 10 + purge, hist_start + span * 8 // 10),
    ]
    rows: list[dict[str, object]] = []
    for config_index, config in enumerate(EXIT_CONFIGS):
        for fold_index, (start, end) in enumerate(folds, start=1):
            for spec in r.STRUCTURES:
                for state in r.STATE_MODES:
                    mask = (history_events.structure_id.to_numpy() == spec["id"]) & r.state_mask(history_events, state)
                    rows.append({
                        "exit_name": config["name"], "config_index": config_index, "structure_id": spec["id"],
                        "state_mode": state, "fold": fold_index, **metric(history_events, hist_labels, hist_exits, mask, config_index, start, end),
                    })
            print(f"history exit={config['name']} fold={fold_index}", flush=True)
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "break_history_folds.csv", index=False)
    summary = detail.groupby(["exit_name", "config_index", "structure_id", "state_mode"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), max_drawdown_pct=("max_drawdown_pct", "max"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"), mean_trades=("trades", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    summary["win_rate_ok"] = summary.min_win_rate_pct >= 70
    summary["positive_ok"] = summary.min_net_sum_pct > 0
    feasible = summary[summary.frequency_ok & summary.win_rate_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.win_rate_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    selected = pool.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    summary["selected_for_forward"] = (
        (summary.exit_name == selected.exit_name) & (summary.structure_id == selected.structure_id) & (summary.state_mode == selected.state_mode)
    )
    summary.to_csv(OUT / "break_history_summary.csv", index=False)
    print("history selected", selected.to_dict(), flush=True)

    config_index = int(selected.config_index)
    test_start = int(json.loads(r.AUDIT.read_text(encoding="utf-8"))["study_start_ms"])
    data_end = int(test_events.signal_time.max()) + r.STEP_MS
    test_end = data_end - int(EXIT_CONFIGS[config_index]["hold"]) * r.STEP_MS
    mask = (test_events.structure_id.to_numpy() == selected.structure_id) & r.state_mask(test_events, str(selected.state_mode))
    forward = metric(test_events, test_labels, test_exits, mask, config_index, test_start, test_end)
    result = {
        "status": "PASS", "study": "top_bottom_confirmation_break_exit_cross_period", "history_symbols": len(hist_symbols),
        "selected": selected.to_dict(), "history_development": selected.to_dict(), "forward_frozen": forward,
        "history_start": pd.to_datetime(hist_start, unit="ms", utc=True).isoformat(), "history_end": pd.to_datetime(hist_end, unit="ms", utc=True).isoformat(),
        "forward_start": pd.to_datetime(test_start, unit="ms", utc=True).isoformat(), "forward_complete_end": pd.to_datetime(test_end, unit="ms", utc=True).isoformat(),
        "target_met": bool(forward["signals_min_day"] >= 50 and forward["win_rate_pct"] >= 70.0 and forward["net_sum_pct"] > 0.0),
        "real_orders_allowed": False,
    }
    (OUT / "break_exit_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
