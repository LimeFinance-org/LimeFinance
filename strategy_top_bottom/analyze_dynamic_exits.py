#!/usr/bin/env python3
"""Test causal trend-invalidated exits for selected top/bottom candidates."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import top_bottom_research as research


HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
EVENTS_PATH = OUT / "candidate_events.csv"
AUDIT = research.AUDIT

STRATEGIES = (
    "lagged|cross|w240|none|rsi_reclaim",
    "same_bar|cross|w60|ema15_strict|rsi_none",
    "same_bar|cross|w60|ema15_strict|rsi_reclaim",
    "lagged|cross|w120|none|rsi_reclaim",
    "same_bar|reclaim|w120|ema15_strict|rsi_reclaim",
)
DYNAMIC_CONFIGS = (
    {"name": "mid_ema34_exit_12h", "hold": 240, "trend": "ema34"},
    {"name": "mid_ema34_exit_24h", "hold": 480, "trend": "ema34"},
    {"name": "mid_ema15_exit_12h", "hold": 240, "trend": "ema15"},
    {"name": "mid_ema15_exit_24h", "hold": 480, "trend": "ema15"},
    {"name": "mid_ema3_stack_exit_24h", "hold": 480, "trend": "ema3_stack"},
)


def simulate(row: object, arrays: dict[str, np.ndarray], config: dict[str, object]) -> tuple[float, int]:
    entry_idx = int(row.entry_idx)
    side = int(row.side)
    n = len(arrays["open"])
    if entry_idx >= n:
        return float("nan"), -1
    entry_raw = float(arrays["open"][entry_idx])
    entry_fill = entry_raw * (1.0 + research.SLIP_SIDE * side)
    target = float(row.mid)
    if side * (target - entry_fill) <= 0:
        return float("nan"), -1
    last = min(n, entry_idx + int(config["hold"]) + 1)
    exit_raw = float(arrays["close"][last - 1])
    exit_idx = last - 1
    trend = str(config["trend"])
    for j in range(entry_idx, last):
        open_j = float(arrays["open"][j])
        high_j = float(arrays["high"][j])
        low_j = float(arrays["low"][j])
        target_open = (side == 1 and open_j >= target) or (side == -1 and open_j <= target)
        target_hit = (side == 1 and high_j >= target) or (side == -1 and low_j <= target)
        if target_open or target_hit:
            exit_raw = open_j if target_open else target
            exit_idx = j
            break
        if trend == "ema34":
            invalid = (side == 1 and arrays["close"][j] < arrays["e34"][j]) or (side == -1 and arrays["close"][j] > arrays["e34"][j])
        elif trend == "ema15":
            invalid = (side == 1 and not arrays["ema15_long"][j]) or (side == -1 and not arrays["ema15_short"][j])
        elif trend == "ema3_stack":
            invalid = (side == 1 and not arrays["ema3_long"][j]) or (side == -1 and not arrays["ema3_short"][j])
        else:
            raise ValueError(trend)
        if invalid:
            next_idx = min(j + 1, last - 1)
            exit_raw = float(arrays["open"][next_idx]) if next_idx > j else open_j
            exit_idx = next_idx
            break
    exit_fill = exit_raw * (1.0 - research.SLIP_SIDE * side)
    execution = (exit_fill - entry_fill) / entry_fill * side
    fees = research.FEE_SIDE * (1.0 + exit_fill / entry_fill)
    return execution - fees, exit_idx


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = pd.read_csv(EVENTS_PATH)
    selected = events[events.strategy_id.isin(STRATEGIES)].copy()
    labels = np.full((len(events), len(DYNAMIC_CONFIGS)), np.nan, dtype=float)
    exits = np.full((len(events), len(DYNAMIC_CONFIGS)), -1, dtype=np.int64)
    for symbol, group in selected.groupby("symbol", sort=False):
        _, arrays = research.prepare_symbol(symbol)
        for row in group.itertuples(index=True):
            for config_index, config in enumerate(DYNAMIC_CONFIGS):
                labels[int(row.Index), config_index], exits[int(row.Index), config_index] = simulate(row, arrays, config)
        print(f"simulated {symbol}", flush=True)

    # Use the same three purged development blocks as the main research.
    dev_span = dev_end - start_ms
    purge = (max(x["hold"] for x in DYNAMIC_CONFIGS) + 1) * research.STEP_MS
    folds = [
        (start_ms + dev_span * 2 // 10 + purge, start_ms + dev_span * 4 // 10),
        (start_ms + dev_span * 4 // 10 + purge, start_ms + dev_span * 6 // 10),
        (start_ms + dev_span * 6 // 10 + purge, start_ms + dev_span * 8 // 10),
    ]
    rows: list[dict[str, object]] = []
    for strategy_id in STRATEGIES:
        idx = events.index[events.strategy_id == strategy_id].to_numpy(np.int64)
        for config_index, config in enumerate(DYNAMIC_CONFIGS):
            for fold, (left, right) in enumerate(folds, start=1):
                rows.append({"split": "development", "fold": fold, "strategy_id": strategy_id, "exit_config": config["name"], "config_index": config_index, **research.metric_for_indices(events, labels, exits, idx, config_index, left, right)})
            rows.append({"split": "frozen_oos", "fold": 0, "strategy_id": strategy_id, "exit_config": config["name"], "config_index": config_index, **research.metric_for_indices(events, labels, exits, idx, config_index, dev_end, study_end)})
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "dynamic_exit_comparison.csv", index=False)
    print(detail[detail.split == "frozen_oos"].to_string(index=False))


if __name__ == "__main__":
    main()
