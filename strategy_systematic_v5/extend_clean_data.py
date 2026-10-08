#!/usr/bin/env python3
"""Append a fresh post-round4 period from Binance Vision to the clean dataset."""

from __future__ import annotations

import csv
import json
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from download_round2_vision import INTERVALS, fetch_day


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE = ROOT / "kline_rolling_round2_vision6_clean"
TARGET = ROOT / "kline_rolling_round5_day1"
UNIVERSE = HERE / "results" / "universe.csv"
MAX_WORKERS = 8
NEW_END = datetime(2026, 8, 10, 0, 0, tzinfo=timezone.utc)


def append_one(symbol: str, interval: str, old_end_ms: int, new_end_ms: int, days: list[str]) -> dict:
    step = INTERVALS[interval]
    source = SOURCE / interval / f"{symbol}_{interval}.csv"
    target = TARGET / interval / f"{symbol}_{interval}.csv"
    with source.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        raise RuntimeError(f"empty source: {source}")
    by_open = {int(row[0]): row for row in rows[1:] if len(row) >= 11}
    fetched = {}
    for day in days:
        for row in fetch_day(symbol, interval, day):
            open_time = int(row[0])
            close_time = int(row[6])
            if old_end_ms <= open_time < new_end_ms and close_time < new_end_ms:
                fetched[open_time] = row
    expected = (new_end_ms - old_end_ms) // step
    if len(fetched) != expected:
        raise RuntimeError(f"{symbol} {interval}: fetched {len(fetched)} expected {expected}")
    merged = {**by_open, **fetched}
    selected = sorted(open_time for open_time in merged if open_time < new_end_ms)
    if any(right - left != step for left, right in zip(selected, selected[1:])):
        raise RuntimeError(f"{symbol} {interval}: merged source still has a timestamp gap")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(rows[0])
        writer.writerows(merged[open_time] for open_time in selected)
    return {"symbol": symbol, "interval": interval, "old_rows": len(by_open), "new_rows": len(fetched), "expected": expected}


def main() -> None:
    if TARGET.exists():
        raise RuntimeError(f"target already exists: {TARGET}")
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    sample = SOURCE / "15m" / f"{symbols[0]}_15m.csv"
    sample_frame = pd.read_csv(sample, usecols=["close_time"])
    old_end_ms = int(sample_frame["close_time"].max()) + 1
    new_end_ms = int(NEW_END.timestamp() * 1000)
    if new_end_ms <= old_end_ms or (new_end_ms - old_end_ms) % INTERVALS["15m"]:
        raise RuntimeError(f"invalid extension boundary old={old_end_ms} new={new_end_ms}")
    start_day = datetime.fromtimestamp(old_end_ms / 1000, tz=timezone.utc).date()
    days = [start_day.isoformat()]
    jobs = [(symbol, interval) for symbol in symbols for interval in INTERVALS]
    results = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(append_one, symbol, interval, old_end_ms, new_end_ms, days): (symbol, interval) for symbol, interval in jobs}
        for index, future in enumerate(as_completed(futures), start=1):
            results.append(future.result())
            if index % 25 == 0 or index == len(jobs):
                print(f"completed {index}/{len(jobs)}", flush=True)
    report = {
        "status": "PASS",
        "source": str(SOURCE),
        "target": str(TARGET),
        "symbols": len(symbols),
        "intervals": sorted(INTERVALS),
        "old_end_ms": old_end_ms,
        "new_end_ms": new_end_ms,
        "old_end_utc": pd.to_datetime(old_end_ms, unit="ms", utc=True).isoformat(),
        "new_end_utc": pd.to_datetime(new_end_ms, unit="ms", utc=True).isoformat(),
        "days": days,
        "rows_appended": sum(item["new_rows"] for item in results),
        "results": results,
    }
    path = HERE / "results" / "round5_data_extension.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in report if key != "results"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
