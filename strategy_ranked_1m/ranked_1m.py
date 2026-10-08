#!/usr/bin/env python3
"""Shared 1m-entry/15m-trend ranked research helpers."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "kline_rolling_round5_day1"
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)
STEP = 60_000
RISKS = base.RISKS
HOLDS = (60, 180, 720)  # 1h, 3h, 12h in 1m bars
FEATURES = base.FEATURES + ["hour_sin", "hour_cos", "weekday"]


def build_dataset(symbols: list[str], start_ms: int, end_ms: int) -> tuple[pd.DataFrame, dict[str, base.SymbolData]]:
    records: list[pd.DataFrame] = []
    data: dict[str, base.SymbolData] = {}
    for n, symbol in enumerate(symbols, start=1):
        entry = pd.read_csv(DATA / "1m" / f"{symbol}_1m.csv", usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
        trend = pd.read_csv(DATA / "15m" / f"{symbol}_15m.csv", usecols=["open_time", "close_time", "open", "high", "low", "close"])
        events, bars = base.add_features(entry, trend)
        bars = bars.sort_values("open_time").reset_index(drop=True)
        ts = bars.open_time.to_numpy("int64")
        if np.any(np.diff(ts) != STEP):
            raise RuntimeError(f"{symbol}: 1m data is not continuous")
        data[symbol] = base.SymbolData(
            ts=ts, open=bars.open.to_numpy(float), high=bars.high.to_numpy(float),
            low=bars.low.to_numpy(float), close=bars.close.to_numpy(float),
        )
        events["symbol"] = symbol
        events = events[(events.signal_time >= start_ms) & (events.signal_time < end_ms)].copy()
        if not events.empty:
            records.append(events)
        if n % 10 == 0 or n == len(symbols):
            print(f"loaded {n}/{len(symbols)}", flush=True)
    if not records:
        raise RuntimeError("no 1m candidate events")
    return pd.concat(records, ignore_index=True), data


def label_all(events: pd.DataFrame, data: dict[str, base.SymbolData]) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    configs = [(risk, hold) for risk in RISKS for hold in HOLDS]
    labels = np.zeros((len(events), len(configs)), dtype=float)
    exits = np.zeros((len(events), len(configs)), dtype=np.int64)
    for symbol, group in events.groupby("symbol", sort=False):
        positions = group.index.to_numpy("int64")
        entry_idx = group.entry_idx.to_numpy("int64")
        side = group.side.to_numpy("int8")
        symbol_data = data[symbol]
        for k, (risk, hold) in enumerate(configs):
            offsets = np.arange(hold + 1, dtype=np.int64)
            matrix_idx = entry_idx[:, None] + offsets[None, :]
            safe_idx = np.minimum(matrix_idx, len(symbol_data.open) - 1)
            open_m = symbol_data.open[safe_idx]
            high_m = symbol_data.high[safe_idx]
            low_m = symbol_data.low[safe_idx]
            close_m = symbol_data.close[safe_idx]
            entry_raw = symbol_data.open[entry_idx]
            entry_fill = entry_raw * (1.0 + base.SLIP_SIDE * side)
            stop = entry_fill * (1.0 - risk * side)
            target = entry_fill * (1.0 + risk * side)
            stop_hit = (((side[:, None] == 1) & (open_m <= stop[:, None])) | ((side[:, None] == -1) & (open_m >= stop[:, None]))) | (((side[:, None] == 1) & (low_m <= stop[:, None])) | ((side[:, None] == -1) & (high_m >= stop[:, None])))
            target_hit = (((side[:, None] == 1) & (open_m >= target[:, None])) | ((side[:, None] == -1) & (open_m <= target[:, None]))) | (((side[:, None] == 1) & (high_m >= target[:, None])) | ((side[:, None] == -1) & (low_m <= target[:, None])))
            hit = stop_hit | target_hit
            has_hit = hit.any(axis=1)
            first_offset = np.argmax(hit, axis=1)
            timeout_offset = np.minimum(hold, len(symbol_data.open) - 1 - entry_idx)
            chosen_offset = np.where(has_hit, first_offset, timeout_offset)
            row_index = np.arange(len(group))
            chosen_idx = safe_idx[row_index, chosen_offset]
            stop_chosen = stop_hit[row_index, chosen_offset]
            target_chosen = target_hit[row_index, chosen_offset] & ~stop_chosen
            raw_exit = close_m[row_index, chosen_offset].copy()
            raw_exit[stop_chosen] = stop[stop_chosen]
            raw_exit[target_chosen] = target[target_chosen]
            open_chosen = open_m[row_index, chosen_offset]
            gap_stop = stop_chosen & (((side == 1) & (open_chosen < raw_exit)) | ((side == -1) & (open_chosen > raw_exit)))
            raw_exit[gap_stop] = open_chosen[gap_stop]
            exit_fill = raw_exit * (1.0 - base.SLIP_SIDE * side)
            execution = (exit_fill - entry_fill) / entry_fill * side
            fees = base.FEE_SIDE * (1.0 + exit_fill / entry_fill)
            labels[positions, k] = execution - fees
            exits[positions, k] = chosen_idx
    return events, labels, exits
