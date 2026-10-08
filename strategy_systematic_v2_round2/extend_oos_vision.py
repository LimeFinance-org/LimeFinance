#!/usr/bin/env python3
"""Append one newly available Binance Vision day to the frozen round2 dataset."""

from __future__ import annotations

import csv
import json
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd
from datetime import timedelta

from download_round2_vision import INTERVALS, fetch_day


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE_DATA = ROOT / "kline_rolling_round2_vision4"
TARGET_DATA = ROOT / "kline_rolling_round2_vision5_ext"
UNIVERSE = HERE / "results" / "universe.csv"
MAX_WORKERS = 8


def append_one(symbol: str, interval: str, old_end_ms: int, new_end_ms: int, days: list[str]) -> dict:
    source = SOURCE_DATA / interval / f"{symbol}_{interval}.csv"
    target = TARGET_DATA / interval / f"{symbol}_{interval}.csv"
    shutil.copy2(source, target)
    rows_by_open: dict[int, list[str]] = {}
    for day in days:
        for row in fetch_day(symbol, interval, day):
            open_time = int(row[0])
            close_time = int(row[6])
            if old_end_ms <= open_time < new_end_ms and close_time < new_end_ms:
                rows_by_open[open_time] = row
    expected = (new_end_ms - old_end_ms) // INTERVALS[interval]
    if len(rows_by_open) < int(expected * 0.995):
        raise RuntimeError(f"{symbol} {interval}: fetched {len(rows_by_open)} of {expected} rows")
    with target.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        for open_time in sorted(rows_by_open):
            writer.writerow(rows_by_open[open_time])
    return {"symbol": symbol, "interval": interval, "rows": len(rows_by_open), "expected": expected}


def main() -> None:
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    sample = SOURCE_DATA / "15m" / f"{symbols[0]}_15m.csv"
    old_end_ms = int(pd.read_csv(sample, usecols=["close_time"])["close_time"].max()) + 1
    new_end_ms = old_end_ms + 86_400_000
    start_day = pd.to_datetime(old_end_ms, unit="ms", utc=True).date()
    days = [(start_day + timedelta(days=offset)).isoformat() for offset in range(2)]
    if TARGET_DATA.exists():
        raise RuntimeError(f"target already exists: {TARGET_DATA}")
    for interval in INTERVALS:
        (TARGET_DATA / interval).mkdir(parents=True, exist_ok=True)
    jobs = [(symbol, interval) for symbol in symbols for interval in INTERVALS]
    results = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(append_one, symbol, interval, old_end_ms, new_end_ms, days): (symbol, interval) for symbol, interval in jobs}
        for index, future in enumerate(as_completed(futures), start=1):
            results.append(future.result())
            if index % 25 == 0 or index == len(jobs):
                print(f"completed {index}/{len(jobs)}", flush=True)
    report = {
        "status": "PASS", "source": "Binance Vision daily futures archives",
        "old_end_ms": old_end_ms, "new_end_ms": new_end_ms, "days": days,
        "old_end_utc": pd.to_datetime(old_end_ms, unit="ms", utc=True).isoformat(),
        "new_end_utc": pd.to_datetime(new_end_ms, unit="ms", utc=True).isoformat(),
        "symbols": len(symbols), "intervals": sorted(INTERVALS), "rows": results,
    }
    (HERE / "results" / "round3_data_extension.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in report if key != "rows"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
