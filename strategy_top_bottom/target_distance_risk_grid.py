#!/usr/bin/env python3
"""Cost-aware target-distance and stop-risk grid for top/bottom events.

The previous experiments showed that a high win rate came from many small
mid-channel wins and a few large catastrophe losses.  This experiment keeps
the 3m same_reclaim_w60 event fixed and tests two causal changes:

1. reject events whose expected distance from the signal close to the channel
   midpoint is too small to pay costs and risk; and
2. use a compact, predeclared stop/holding grid.

No Qlib model is selected here.  This isolates the payoff geometry so a model
cannot hide an unfavorable stop/target relationship.  The execution label is
still next 3m open, fee/slippage aware, stop-before-target and non-overlapping
per symbol.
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
OUT = HERE / "results_target_distance"
OUT.mkdir(parents=True, exist_ok=True)

STRUCTURE_ID = "same_reclaim_w60"
EXIT_CONFIGS: tuple[dict[str, Any], ...] = (
    {"name": "mid_stop3_24h", "stop_pct": 0.03, "hold": 480},
    {"name": "mid_stop5_24h", "stop_pct": 0.05, "hold": 480},
    {"name": "mid_stop7_24h", "stop_pct": 0.07, "hold": 480},
    {"name": "mid_stop10_24h", "stop_pct": 0.10, "hold": 480},
    {"name": "mid_stop5_48h", "stop_pct": 0.05, "hold": 960},
    {"name": "mid_stop7_48h", "stop_pct": 0.07, "hold": 960},
    {"name": "mid_stop10_48h", "stop_pct": 0.10, "hold": 960},
)
DISTANCE_THRESHOLDS = (0.0, 0.005, 0.0075, 0.010, 0.015)
STATE_MODES = ("all", "avoid_strong_countertrend", "range_or_aligned")
WARMUP_MS = 200 * 900_000
PURGE_MS = r.PURGE_BARS * r.STEP_MS


def common_symbols() -> list[str]:
    universe = pd.read_csv(r.UNIVERSE).symbol.astype(str).tolist()
    symbols = [
        symbol for symbol in universe
        if all((HIST_DATA / tf / f"{symbol}_{tf}.csv").exists() and (FORWARD_DATA / tf / f"{symbol}_{tf}.csv").exists() for tf in ("1m", "3m", "5m", "15m"))
    ]
    if len(symbols) < 90:
        raise RuntimeError(f"too few common symbols: {len(symbols)}")
    return symbols


def load_period(path: Path, symbols: list[str]) -> pd.DataFrame:
    events = pd.read_csv(path)
    events = events[(events.symbol.isin(symbols)) & (events.structure_id == STRUCTURE_ID)].copy()
    if events.empty:
        raise RuntimeError(f"no fixed events: {path}")
    return events.sort_values(["signal_time", "symbol"]).reset_index(drop=True)


def load_arrays(data_root: Path, symbols: list[str]) -> dict[str, dict[str, np.ndarray]]:
    r.DATA = data_root
    btc = r.make_tf_features(data_root / "15m" / "BTCUSDT_15m.csv")
    output: dict[str, dict[str, np.ndarray]] = {}
    for number, symbol in enumerate(symbols, start=1):
        _, arrays = r.prepare_symbol(symbol, btc)
        output[symbol] = arrays
        if number % 20 == 0 or number == len(symbols):
            print(f"prepared {data_root.name} {number}/{len(symbols)}", flush=True)
    return output


def label_all(events: pd.DataFrame, arrays: dict[str, dict[str, np.ndarray]]) -> tuple[np.ndarray, np.ndarray]:
    labels = np.full((len(events), len(EXIT_CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(EXIT_CONFIGS)), -1, dtype=np.int64)
    for number, (symbol, group) in enumerate(events.groupby("symbol", sort=False), start=1):
        positions = group.index.to_numpy(np.int64)
        for config_index, config in enumerate(EXIT_CONFIGS):
            labels[positions, config_index], exits[positions, config_index] = r.label_group(group, arrays[symbol], config)
        if number % 20 == 0 or number == events.symbol.nunique():
            print(f"labeled {number}/{events.symbol.nunique()}", flush=True)
    return labels, exits


def distance_pct(events: pd.DataFrame) -> np.ndarray:
    close = np.maximum(np.abs(events.close_at_signal.to_numpy(float)), 1e-12)
    side = events.side.to_numpy(float)
    return side * (events.mid.to_numpy(float) - events.close_at_signal.to_numpy(float)) / close


def state_mask(events: pd.DataFrame, mode: str) -> np.ndarray:
    if mode == "all":
        return np.ones(len(events), dtype=bool)
    aligned = events.relaxed_aligned.to_numpy(bool)
    strict = events.strict_aligned.to_numpy(bool)
    range_flag = events.range_flag.to_numpy(bool)
    align_score = events.ema15_align.to_numpy(float)
    if mode == "avoid_strong_countertrend":
        return align_score > -0.005
    if mode == "range_or_aligned":
        return range_flag | aligned
    raise ValueError(mode)


def period_bounds(events: pd.DataFrame) -> tuple[int, int]:
    times = events.signal_time.to_numpy(np.int64)
    return int(times.min()), int(times.max()) + r.STEP_MS


def metric(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray, mask: np.ndarray, config_index: int, start: int, end: int) -> dict[str, Any]:
    return r.metric_for_full_days(events, labels, exits, mask, config_index, start, end)


def select_summary(detail: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    summary = detail.groupby(["exit_name", "distance_threshold", "state_mode", "config_index"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_drawdown_pct=("max_drawdown_pct", "mean"), max_drawdown_pct=("max_drawdown_pct", "max"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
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
    selected = pool.sort_values(
        ["min_net_sum_pct", "risk_score", "min_win_rate_pct", "mean_signals_per_day"],
        ascending=[False, False, False, False], kind="stable",
    ).iloc[0]
    return summary, selected


def main() -> None:
    symbols = common_symbols()
    history_events_raw = load_period(HIST_EVENTS, symbols)
    forward_events_raw = load_period(FORWARD_EVENTS, symbols)
    history_start_raw, history_data_end = period_bounds(history_events_raw)
    forward_start_raw, forward_data_end = period_bounds(forward_events_raw)
    history_start = history_start_raw + WARMUP_MS
    forward_start = forward_start_raw + WARMUP_MS
    hmask = history_events_raw.signal_time.to_numpy(np.int64) >= history_start
    fmask = forward_events_raw.signal_time.to_numpy(np.int64) >= forward_start
    history_events = history_events_raw.loc[hmask].reset_index(drop=True)
    forward_events = forward_events_raw.loc[fmask].reset_index(drop=True)
    history_start, history_data_end = period_bounds(history_events)
    forward_start, forward_data_end = period_bounds(forward_events)
    # Use the longest tested holding window as a conservative common endpoint.
    history_end = history_data_end - max(config["hold"] for config in EXIT_CONFIGS) * r.STEP_MS
    forward_end = forward_data_end - max(config["hold"] for config in EXIT_CONFIGS) * r.STEP_MS
    print(f"symbols={len(symbols)} history={len(history_events)} forward={len(forward_events)}", flush=True)

    history_arrays = load_arrays(HIST_DATA, symbols)
    forward_arrays = load_arrays(FORWARD_DATA, symbols)
    history_labels, history_exits = label_all(history_events, history_arrays)
    forward_labels, forward_exits = label_all(forward_events, forward_arrays)
    hist_distance = distance_pct(history_events)
    forward_distance = distance_pct(forward_events)

    span = history_end - history_start
    folds = [
        {"fold": 1, "train_start": history_start, "val_start": history_start + span * 2 // 10 + PURGE_MS, "val_end": history_start + span * 4 // 10},
        {"fold": 2, "train_start": history_start, "val_start": history_start + span * 4 // 10 + PURGE_MS, "val_end": history_start + span * 6 // 10},
        {"fold": 3, "train_start": history_start, "val_start": history_start + span * 6 // 10 + PURGE_MS, "val_end": history_start + span * 8 // 10},
    ]
    rows: list[dict[str, Any]] = []
    for config_index, config in enumerate(EXIT_CONFIGS):
        for fold in folds:
            time_mask = (history_events.signal_time.to_numpy(np.int64) >= fold["val_start"]) & (history_events.signal_time.to_numpy(np.int64) < fold["val_end"])
            for threshold in DISTANCE_THRESHOLDS:
                distance_mask = hist_distance >= threshold
                for mode in STATE_MODES:
                    mask = time_mask & distance_mask & state_mask(history_events, mode)
                    stats = metric(history_events, history_labels, history_exits, mask, config_index, fold["val_start"], fold["val_end"])
                    rows.append({"exit_name": config["name"], "config_index": config_index, "distance_threshold": threshold, "state_mode": mode, "fold": fold["fold"], **stats})
        print(f"completed development exit={config['name']}", flush=True)
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "development_folds.csv", index=False)
    summary, selected = select_summary(detail)
    summary["selected_for_forward"] = (
        (summary.exit_name == selected.exit_name)
        & (summary.distance_threshold == selected.distance_threshold)
        & (summary.state_mode == selected.state_mode)
        & (summary.config_index == selected.config_index)
    )
    summary.to_csv(OUT / "development_summary.csv", index=False)
    print("development selected", selected.to_dict(), flush=True)

    config_index = int(selected.config_index)
    selected_mask = (forward_events.signal_time.to_numpy(np.int64) >= forward_start) & (forward_events.signal_time.to_numpy(np.int64) < forward_end)
    selected_mask &= forward_distance >= float(selected.distance_threshold)
    selected_mask &= state_mask(forward_events, str(selected.state_mode))
    forward_selected = metric(forward_events, forward_labels, forward_exits, selected_mask, config_index, forward_start, forward_end)
    grid_rows: list[dict[str, Any]] = []
    for _, row in summary.iterrows():
        fmask_grid = (forward_events.signal_time.to_numpy(np.int64) >= forward_start) & (forward_events.signal_time.to_numpy(np.int64) < forward_end)
        fmask_grid &= forward_distance >= float(row.distance_threshold)
        fmask_grid &= state_mask(forward_events, str(row.state_mode))
        stats = metric(forward_events, forward_labels, forward_exits, fmask_grid, int(row.config_index), forward_start, forward_end)
        grid_rows.append({
            "exit_name": row.exit_name, "config_index": int(row.config_index), "distance_threshold": float(row.distance_threshold), "state_mode": row.state_mode,
            "selected_on_development": bool(row.selected_for_forward), **stats,
        })
    forward_grid = pd.DataFrame(grid_rows)
    forward_grid.to_csv(OUT / "forward_comparison.csv", index=False)
    result = {
        "status": "PASS", "study": "top_bottom_target_distance_risk_grid", "timeframes": ["1m", "3m", "5m", "15m"],
        "common_symbols": len(symbols), "structure_id": STRUCTURE_ID, "history_events": len(history_events), "forward_events": len(forward_events),
        "distance_definition": "side * (mid - close_at_signal) / close_at_signal",
        "distance_thresholds": DISTANCE_THRESHOLDS, "exit_configs": EXIT_CONFIGS,
        "development_selected": selected.to_dict(), "forward_selected": forward_selected,
        "target_met": bool(forward_selected["signals_min_day"] >= 50 and forward_selected["win_rate_pct"] >= 70.0 and forward_selected["net_sum_pct"] > 0.0),
        "real_orders_allowed": False,
        "notes": [
            "All distance thresholds and exit configurations were predeclared; forward labels never choose them.",
            "The target is the midpoint, so this experiment directly tests whether small target geometry is the source of negative expectancy.",
            "The 1m/3m/5m/15m data is used for the audit/common universe; event generation remains the fixed 3m top/bottom structure.",
        ],
    }
    (OUT / "selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# 顶底反转目标距离与风险网格",
        "",
        "固定 3m `same_reclaim_w60` 事件，只使用 1m/3m/5m/15m 数据集的共同 99 个币；目标是通道中线。",
        "",
        f"开发期选择：exit=`{selected.exit_name}`，目标距离阈值={float(selected.distance_threshold):.2%}，状态=`{selected.state_mode}`。",
        f"冻结前向：胜率 {forward_selected['win_rate_pct']:.2f}%，净收益和 {forward_selected['net_sum_pct']:.2f}pp，最大回撤 {forward_selected['max_drawdown_pct']:.2f}pp，日均信号 {forward_selected['signals_per_day']:.2f}，最少完整日信号 {forward_selected['signals_min_day']}。",
        "",
        "该实验用于确认小目标距离和大止损是否造成负期望；不满足三个目标时不授权实盘。",
    ]
    (OUT / "TARGET_DISTANCE_RISK_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
