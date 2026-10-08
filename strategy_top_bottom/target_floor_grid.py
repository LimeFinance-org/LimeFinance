#!/usr/bin/env python3
"""Test a minimum economic target for the top/bottom reversal.

The midpoint target creates many positive but sub-cost trades.  This study
keeps the causal 3m `same_reclaim_w60` event and immediate/one-confirmation
entries, then tests a small predeclared grid where the target is at least the
midpoint or a minimum 1.0%/1.5% move from the actual fill.  The stop and hold
grid is fixed before the June rolling validation.  Round6 is frozen forward.

This is intentionally separate from the previous confirmation/payoff grid so
the target-floor hypothesis has an auditable result directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import confirmation_payoff_grid as base
import ranked_top_bottom_research as r


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HIST_DATA = ROOT / "kline_pretest_2026_06"
FORWARD_DATA = ROOT / "kline_rolling_round6_day1"
HIST_EVENTS = HERE / "results_cross_period" / "history_events.csv"
FORWARD_EVENTS = HERE / "results_ranked" / "ranked_candidate_events.csv"
OUT = HERE / "results_target_floor"
OUT.mkdir(parents=True, exist_ok=True)

STRUCTURE_ID = "same_reclaim_w60"
TIMEFRAMES = ("1m", "3m", "5m", "15m")
ENTRY_MODES = (
    {"name": "immediate", "delay": 1, "confirm_bars": 0, "confirm_atr": 0.0},
    {"name": "confirm1_025atr", "delay": 2, "confirm_bars": 1, "confirm_atr": 0.25},
)

# All targets/stops are declared here before any evaluation.  The 48h entries
# are included only for the 1% floor to keep the test compact and reproducible.
EXIT_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "mid_stop2_24h", "target_fraction": 0.50, "target_floor_pct": 0.0, "stop_mode": "fixed", "stop_pct": 0.02, "failure_bars": None, "hold": 480},
    {"name": "mid_stop3_24h", "target_fraction": 0.50, "target_floor_pct": 0.0, "stop_mode": "fixed", "stop_pct": 0.03, "failure_bars": None, "hold": 480},
    {"name": "mid_stop5_24h", "target_fraction": 0.50, "target_floor_pct": 0.0, "stop_mode": "fixed", "stop_pct": 0.05, "failure_bars": None, "hold": 480},
    {"name": "mid_stop7_24h", "target_fraction": 0.50, "target_floor_pct": 0.0, "stop_mode": "fixed", "stop_pct": 0.07, "failure_bars": None, "hold": 480},
    {"name": "floor1_stop2_24h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.02, "failure_bars": None, "hold": 480},
    {"name": "floor1_stop3_24h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.03, "failure_bars": None, "hold": 480},
    {"name": "floor1_stop5_24h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.05, "failure_bars": None, "hold": 480},
    {"name": "floor1_stop7_24h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.07, "failure_bars": None, "hold": 480},
    {"name": "floor15_stop2_24h", "target_fraction": 0.50, "target_floor_pct": 0.015, "stop_mode": "fixed", "stop_pct": 0.02, "failure_bars": None, "hold": 480},
    {"name": "floor15_stop3_24h", "target_fraction": 0.50, "target_floor_pct": 0.015, "stop_mode": "fixed", "stop_pct": 0.03, "failure_bars": None, "hold": 480},
    {"name": "floor15_stop5_24h", "target_fraction": 0.50, "target_floor_pct": 0.015, "stop_mode": "fixed", "stop_pct": 0.05, "failure_bars": None, "hold": 480},
    {"name": "floor15_stop7_24h", "target_fraction": 0.50, "target_floor_pct": 0.015, "stop_mode": "fixed", "stop_pct": 0.07, "failure_bars": None, "hold": 480},
    {"name": "floor1_stop3_48h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.03, "failure_bars": None, "hold": 960},
    {"name": "floor1_stop5_48h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.05, "failure_bars": None, "hold": 960},
    {"name": "floor1_stop7_48h", "target_fraction": 0.50, "target_floor_pct": 0.010, "stop_mode": "fixed", "stop_pct": 0.07, "failure_bars": None, "hold": 960},
)
STATE_MODES = base.STATE_MODES
WARMUP_MS = base.WARMUP_MS
PURGE_MS = 960 * r.STEP_MS

entry_indices_global: np.ndarray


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


def load_events(path: Path, symbols: list[str]) -> pd.DataFrame:
    events = pd.read_csv(path)
    events = events[(events.symbol.isin(symbols)) & (events.structure_id == STRUCTURE_ID)].copy()
    if events.empty:
        raise RuntimeError(f"no {STRUCTURE_ID} events in {path}")
    events = events.sort_values(["signal_time", "symbol", "side"], kind="stable").reset_index(drop=True)
    events = events[events.signal_time >= int(events.signal_time.min()) + WARMUP_MS].reset_index(drop=True)
    return events


def label_period(events: pd.DataFrame, arrays: dict[str, dict[str, np.ndarray]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    labels = np.full((len(events), len(ENTRY_MODES), len(EXIT_CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(ENTRY_MODES), len(EXIT_CONFIGS)), -1, dtype=np.int64)
    entries = np.full((len(events), len(ENTRY_MODES)), -1, dtype=np.int64)
    for entry_index, mode in enumerate(ENTRY_MODES):
        entries[:, entry_index] = base.build_entry_indices(events, arrays, mode)
        mode_events = events.copy()
        mode_events["entry_idx"] = entries[:, entry_index]
        for symbol, group in mode_events.groupby("symbol", sort=False):
            positions = group.index.to_numpy(np.int64)
            for config_index, config in enumerate(EXIT_CONFIGS):
                labels[positions, entry_index, config_index], exits[positions, entry_index, config_index] = base.label_group(group, arrays[symbol], config)
        print(f"labeled entry={mode['name']}", flush=True)
    return labels, exits, entries


def load_or_build(path: Path, data_root: Path, symbols: list[str], prefix: str) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, np.ndarray]:
    events = load_events(path, symbols)
    cache_path = OUT / f"{prefix}_labels_v1.npz"
    arrays = base.load_arrays(data_root, symbols)
    events = base.augment_events(events, arrays)
    if cache_path.exists():
        cache = np.load(cache_path)
        expected = (len(events), len(ENTRY_MODES), len(EXIT_CONFIGS))
        if cache["labels"].shape == expected:
            print(f"reused {prefix} labels={expected}", flush=True)
            return events, cache["labels"], cache["exits"], cache["entry_indices"]
    labels, exits, entries = label_period(events, arrays)
    np.savez_compressed(cache_path, labels=labels, exits=exits, entry_indices=entries)
    return events, labels, exits, entries


def period_bounds(events: pd.DataFrame) -> tuple[int, int]:
    max_hold = max(int(config["hold"]) for config in EXIT_CONFIGS)
    max_delay = max(int(mode["delay"]) for mode in ENTRY_MODES)
    return int(events.signal_time.min()), int(events.signal_time.max()) + r.STEP_MS - (max_hold + max_delay) * r.STEP_MS


def metric(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, entry_index: int, config_index: int, mask: np.ndarray, start: int, end: int) -> dict[str, Any]:
    mode_events = events.copy()
    mode_events["entry_idx"] = entry_indices_global[:, entry_index]
    return r.metric_for_full_days(mode_events, labels[:, entry_index, :], exits[:, entry_index, :], mask, config_index, start, end)


def select_summary(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(["entry_mode", "exit_name", "config_index", "state_mode"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_drawdown_pct=("max_drawdown_pct", "mean"),
        max_drawdown_pct=("max_drawdown_pct", "max"), mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
        mean_trades=("trades", "mean"), worst_trade_pct=("worst_trade_pct", "min"), p05_trade_pct=("p05_trade_pct", "mean"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    summary["win_rate_ok"] = summary.min_win_rate_pct >= 70.0
    summary["positive_ok"] = summary.min_net_sum_pct > 0.0
    summary["risk_score"] = summary.min_net_sum_pct - 0.10 * summary.max_drawdown_pct
    feasible = summary[summary.frequency_ok & summary.win_rate_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.win_rate_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    selected = pool.sort_values(["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"], ascending=[False, False, False, False], kind="stable").iloc[0]
    return summary, selected


def main() -> None:
    global entry_indices_global
    symbols = common_symbols()
    history_events, history_labels, history_exits, history_entries = load_or_build(HIST_EVENTS, HIST_DATA, symbols, "history")
    forward_events, forward_labels, forward_exits, forward_entries = load_or_build(FORWARD_EVENTS, FORWARD_DATA, symbols, "forward")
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
                    mask = time_mask & base.state_mask(history_events, state)
                    rows.append({
                        "entry_mode": entry_mode["name"], "exit_name": config["name"], "config_index": config_index,
                        "state_mode": state, "fold": fold["fold"],
                        **metric(history_events, history_labels, history_exits, entry_index, config_index, mask, fold["val_start"], fold["val_end"]),
                    })
            print(f"completed development entry={entry_mode['name']} exit={config['name']}", flush=True)
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "development_folds.csv", index=False)
    summary, selected = select_summary(detail)
    summary["selected_for_forward"] = (
        (summary.entry_mode == selected.entry_mode) & (summary.exit_name == selected.exit_name)
        & (summary.config_index == selected.config_index) & (summary.state_mode == selected.state_mode)
    )
    summary.to_csv(OUT / "development_summary.csv", index=False)
    print("development selected", selected.to_dict(), flush=True)

    entry_indices_global = forward_entries
    selected_entry_index = next(i for i, mode in enumerate(ENTRY_MODES) if mode["name"] == selected.entry_mode)
    selected_config_index = int(selected.config_index)
    time_mask = (forward_events.signal_time.to_numpy(np.int64) >= forward_start) & (forward_events.signal_time.to_numpy(np.int64) < forward_end)
    forward_selected = metric(forward_events, forward_labels, forward_exits, selected_entry_index, selected_config_index, time_mask & base.state_mask(forward_events, str(selected.state_mode)), forward_start, forward_end)

    grid_rows: list[dict[str, Any]] = []
    for _, row in summary.iterrows():
        entry_index = next(i for i, mode in enumerate(ENTRY_MODES) if mode["name"] == row.entry_mode)
        stats = metric(forward_events, forward_labels, forward_exits, entry_index, int(row.config_index), time_mask & base.state_mask(forward_events, str(row.state_mode)), forward_start, forward_end)
        grid_rows.append({"entry_mode": row.entry_mode, "exit_name": row.exit_name, "config_index": int(row.config_index), "state_mode": row.state_mode, "selected_on_development": bool(row.selected_for_forward), **stats})
    pd.DataFrame(grid_rows).to_csv(OUT / "forward_comparison.csv", index=False)

    target_met = bool(forward_selected["signals_min_day"] >= 50 and forward_selected["win_rate_pct"] >= 70.0 and forward_selected["net_sum_pct"] > 0.0)
    result = {
        "status": "PASS", "study": "top_bottom_target_floor_grid", "timeframes": list(TIMEFRAMES), "common_symbols": len(symbols),
        "structure_id": STRUCTURE_ID, "history_events": len(history_events), "forward_events": len(forward_events),
        "entry_modes": ENTRY_MODES, "exit_configs": EXIT_CONFIGS, "state_modes": list(STATE_MODES),
        "development_selected": selected.to_dict(), "forward_selected": forward_selected,
        "target_met": target_met, "real_orders_allowed": False,
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "notes": [
            "A target floor is measured from the actual next-open fill and is applied without using future prices.",
            "All target floors, stops, holds and state filters are predeclared; forward outcomes are not used for selection.",
            "Same-symbol overlap is disallowed by the execution scheduler.",
        ],
    }
    (OUT / "selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# 顶底反转目标收益底线测试", "",
        f"固定 3m `{STRUCTURE_ID}`，使用共同 {len(symbols)} 个币的 1m/3m/5m/15m 数据。",
        f"开发期选择：entry=`{selected.entry_mode}`，exit=`{selected.exit_name}`，状态=`{selected.state_mode}`。",
        f"冻结前向：胜率 {forward_selected['win_rate_pct']:.2f}%，净收益和 {forward_selected['net_sum_pct']:.2f}pp，Profit Factor {forward_selected['profit_factor']:.3f}，最大回撤 {forward_selected['max_drawdown_pct']:.2f}pp，日均信号 {forward_selected['signals_per_day']:.2f}，最少完整日信号 {forward_selected['signals_min_day']}。",
        "", "前向不满足信号数、胜率和正净收益三个条件时，不授权实盘。",
    ]
    (OUT / "TARGET_FLOOR_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
