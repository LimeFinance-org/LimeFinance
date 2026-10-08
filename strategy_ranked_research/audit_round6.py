#!/usr/bin/env python3
"""Audit the completed Binance Vision one-day extension without changing it."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE = ROOT / "kline_rolling_round5_day1"
TARGET = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
RESULTS = HERE / "results"
STEPS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
NEW_END = 1786406400000  # 2026-08-11 00:00 UTC


def main() -> None:
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    sample = SOURCE / "15m" / f"{symbols[0]}_15m.csv"
    old_end = int(pd.read_csv(sample, usecols=["close_time"])["close_time"].max()) + 1
    rows = []
    for symbol in symbols:
        for tf, step in STEPS.items():
            source = pd.read_csv(SOURCE / tf / f"{symbol}_{tf}.csv", usecols=["open_time", "close_time"])
            target = pd.read_csv(TARGET / tf / f"{symbol}_{tf}.csv")
            ts = target.open_time.to_numpy("int64")
            if len(ts) != len(source) + (NEW_END - old_end) // step:
                raise RuntimeError(f"{symbol} {tf}: row count mismatch")
            if ts[-1] + step != NEW_END or (ts[1:] - ts[:-1] != step).any():
                raise RuntimeError(f"{symbol} {tf}: timestamp continuity failure")
            invalid = (
                (target.open <= 0) | (target.high <= 0) | (target.low <= 0) | (target.close <= 0)
                | (target.high < target[["open", "close"]].max(axis=1))
                | (target.low > target[["open", "close"]].min(axis=1))
                | (target.high < target.low)
            ).sum()
            if invalid:
                raise RuntimeError(f"{symbol} {tf}: invalid OHLC rows={invalid}")
            rows.append({"symbol": symbol, "interval": tf, "rows": len(target), "appended": (NEW_END - old_end) // step})
    report = {
        "status": "PASS", "source": str(SOURCE), "target": str(TARGET), "symbols": len(symbols),
        "old_end_ms": old_end, "new_end_ms": NEW_END, "rows_appended": sum(item["appended"] for item in rows),
        "results": rows,
    }
    (RESULTS / "round6_data_extension.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in report if key != "results"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
