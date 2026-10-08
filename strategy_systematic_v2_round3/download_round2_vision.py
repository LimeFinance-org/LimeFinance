#!/usr/bin/env python3
"""Build an independent rolling dataset from Binance Vision daily archives."""

from __future__ import annotations

import csv
import io
import json
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from pathlib import Path

import pandas as pd
import requests


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OLD_DATA = ROOT / "kline_1mos"
NEW_DATA = ROOT / "kline_rolling_round2_vision4"
UNIVERSE = HERE / "results" / "universe.csv"
INTERVALS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
VISION = "https://data.binance.vision/data/futures/um/daily/klines"
NEW_DAYS = 4
MAX_WORKERS = 8


def fetch_day(symbol: str, interval: str, day: str) -> list[list[str]]:
    url = f"{VISION}/{symbol}/{interval}/{symbol}-{interval}-{day}.zip"
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            response = requests.get(url, timeout=30)
        except requests.RequestException as error:
            last_error = error
            time.sleep(0.5 + attempt)
            continue
        if response.status_code == 404:
            return []
        if response.status_code == 200:
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                names = archive.namelist()
                if len(names) != 1:
                    raise RuntimeError(f"{url}: expected one CSV, got {names}")
                with archive.open(names[0]) as raw:
                    text = io.TextIOWrapper(raw, encoding="utf-8")
                    rows = list(csv.reader(text))
            if rows and rows[0] and rows[0][0].strip().lower() == "open_time":
                rows = rows[1:]
            return [row[:11] for row in rows if len(row) >= 11]
        if response.status_code in (418, 429, 500, 502, 503, 504):
            time.sleep(1.0 + attempt)
            continue
        raise RuntimeError(f"{url}: HTTP {response.status_code}: {response.text[:200]}")
    raise RuntimeError(f"{url}: retries exhausted: {last_error}")


def append_one(symbol: str, interval: str, old_end_ms: int, new_end_ms: int, days: list[str]) -> dict:
    source = OLD_DATA / interval / f"{symbol}_{interval}.csv"
    target = NEW_DATA / interval / f"{symbol}_{interval}.csv"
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
    old_sample = OLD_DATA / "15m" / f"{symbols[0]}_15m.csv"
    old_frame = pd.read_csv(old_sample, usecols=["close_time"])
    old_end_ms = int(old_frame["close_time"].max()) + 1
    new_end_ms = old_end_ms + NEW_DAYS * 86_400_000
    start_day = pd.to_datetime(old_end_ms, unit="ms", utc=True).date()
    days = [(start_day + timedelta(days=offset)).isoformat() for offset in range(NEW_DAYS + 1)]
    if NEW_DATA.exists():
        raise RuntimeError(f"target data directory already exists: {NEW_DATA}")
    for interval in INTERVALS:
        (NEW_DATA / interval).mkdir(parents=True, exist_ok=True)

    jobs = [(symbol, interval) for symbol in symbols for interval in INTERVALS]
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(append_one, symbol, interval, old_end_ms, new_end_ms, days): (symbol, interval) for symbol, interval in jobs}
        for index, future in enumerate(as_completed(futures), start=1):
            result = future.result()
            results.append(result)
            if index % 25 == 0 or index == len(jobs):
                print(f"completed {index}/{len(jobs)}", flush=True)

    report = {
        "status": "PASS",
        "source": "Binance Vision daily futures archives",
        "symbols": len(symbols),
        "intervals": sorted(INTERVALS),
        "days": days,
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
