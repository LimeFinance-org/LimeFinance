#!/usr/bin/env python3
"""Copy the frozen 30-day data and append the next 7 completed Binance Futures days."""

from __future__ import annotations

import csv
import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd
import requests


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OLD_DATA = ROOT / "kline_1mos"
NEW_DATA = ROOT / "kline_rolling_round2"
UNIVERSE = HERE / "results" / "universe.csv"
INTERVALS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
API = "https://fapi.binance.com/fapi/v1/klines"
NEW_DAYS = 7
MAX_WORKERS = 2


def api_rows(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[list]:
    step = INTERVALS[interval]
    result: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        payload = None
        last_error: Exception | None = None
        for attempt in range(5):
            try:
                response = requests.get(
                    API,
                    params={"symbol": symbol, "interval": interval, "startTime": cursor, "endTime": end_ms - 1, "limit": 1500},
                    timeout=30,
                )
            except requests.RequestException as error:
                last_error = error
                time.sleep(1.0 + attempt)
                continue
            if response.status_code == 200:
                payload = response.json()
                if not isinstance(payload, list):
                    raise RuntimeError(f"{symbol} {interval}: unexpected response {payload}")
                break
            if response.status_code in (418, 429, 500, 502, 503, 504):
                time.sleep(1.0 + attempt)
                continue
            raise RuntimeError(f"{symbol} {interval}: HTTP {response.status_code}: {response.text[:200]}")
        else:
            raise RuntimeError(f"{symbol} {interval}: retries exhausted: {last_error}")
        if not payload:
            break
        valid = [row for row in payload if int(row[0]) >= cursor and int(row[0]) < end_ms]
        result.extend(valid)
        last_open = int(payload[-1][0])
        next_cursor = last_open + step
        if next_cursor <= cursor:
            raise RuntimeError(f"{symbol} {interval}: cursor did not advance")
        cursor = next_cursor
        if len(payload) < 1500:
            break
        time.sleep(0.05)
    deduped = {int(row[0]): row for row in result}
    return [deduped[key] for key in sorted(deduped)]


def append_one(symbol: str, interval: str, start_ms: int, end_ms: int) -> dict:
    source = OLD_DATA / interval / f"{symbol}_{interval}.csv"
    target = NEW_DATA / interval / f"{symbol}_{interval}.csv"
    if not source.exists():
        raise FileNotFoundError(source)
    shutil.copy2(source, target)
    rows = api_rows(symbol, interval, start_ms, end_ms)
    expected = (end_ms - start_ms) // INTERVALS[interval]
    if len(rows) < int(expected * 0.995):
        raise RuntimeError(f"{symbol} {interval}: fetched {len(rows)} of {expected} rows")
    with target.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        for row in rows:
            writer.writerow(row[:11])
    return {"symbol": symbol, "interval": interval, "rows": len(rows), "expected": expected}


def main() -> None:
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    old_sample = OLD_DATA / "15m" / f"{symbols[0]}_15m.csv"
    old_frame = pd.read_csv(old_sample, usecols=["close_time"])
    old_end_ms = int(old_frame["close_time"].max()) + 1
    new_end_ms = old_end_ms + NEW_DAYS * 86_400_000
    if NEW_DATA.exists() and (HERE / "results" / "round2_data_download.json").exists():
        raise RuntimeError(f"completed target data directory already exists: {NEW_DATA}")
    for interval in INTERVALS:
        (NEW_DATA / interval).mkdir(parents=True, exist_ok=True)

    jobs = [(symbol, interval) for symbol in symbols for interval in INTERVALS]
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(append_one, symbol, interval, old_end_ms, new_end_ms): (symbol, interval) for symbol, interval in jobs}
        for index, future in enumerate(as_completed(futures), start=1):
            result = future.result()
            results.append(result)
            if index % 50 == 0 or index == len(jobs):
                print(f"completed {index}/{len(jobs)}")

    report = {
        "status": "PASS",
        "symbols": len(symbols),
        "intervals": sorted(INTERVALS),
        "old_end_ms": old_end_ms,
        "new_end_ms": new_end_ms,
        "old_end_utc": pd.to_datetime(old_end_ms, unit="ms", utc=True).isoformat(),
        "new_end_utc": pd.to_datetime(new_end_ms, unit="ms", utc=True).isoformat(),
        "rows": results,
    }
    (HERE / "results" / "round2_data_download.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in report if key != "rows"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
