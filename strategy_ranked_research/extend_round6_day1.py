#!/usr/bin/env python3
"""Create a fresh one-day OOS extension from Binance Vision archives."""

from __future__ import annotations

import csv
import io
import json
import shutil
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE = ROOT / "kline_rolling_round5_day1"
TARGET = ROOT / "kline_rolling_round6_day1"
RESULTS = HERE / "results"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
INTERVALS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
VISION = "https://data.binance.vision/data/futures/um/daily/klines"
NEW_END = datetime(2026, 8, 11, tzinfo=timezone.utc)
MAX_WORKERS = 6


def fetch_day(symbol: str, interval: str, day: str) -> list[list[str]]:
    url = f"{VISION}/{symbol}/{interval}/{symbol}-{interval}-{day}.zip"
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            response = requests.get(url, timeout=45)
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


def append_one(symbol: str, interval: str, old_end_ms: int, new_end_ms: int, day: str) -> dict[str, object]:
    step = INTERVALS[interval]
    source = SOURCE / interval / f"{symbol}_{interval}.csv"
    target = TARGET / interval / f"{symbol}_{interval}.csv"
    source_frame = pd.read_csv(source)
    source_rows = source_frame.to_dict("records")
    fetched = fetch_day(symbol, interval, day)
    expected = (new_end_ms - old_end_ms) // step
    selected = {int(row[0]): row for row in fetched if old_end_ms <= int(row[0]) < new_end_ms and int(row[6]) < new_end_ms}
    if len(selected) != expected:
        raise RuntimeError(f"{symbol} {interval}: fetched {len(selected)} expected {expected}")
    if any(right - left != step for left, right in zip(sorted(selected), sorted(selected)[1:])):
        raise RuntimeError(f"{symbol} {interval}: extension has timestamp gaps")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(source_frame.columns.tolist())
        writer.writerows(source_frame.astype(str).itertuples(index=False, name=None))
        writer.writerows(selected[key] for key in sorted(selected))
    temporary.replace(target)
    return {"symbol": symbol, "interval": interval, "old_rows": len(source_rows), "new_rows": len(selected), "expected": expected}


def main() -> None:
    if TARGET.exists():
        raise RuntimeError(f"target already exists: {TARGET}")
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    sample = SOURCE / "15m" / f"{symbols[0]}_15m.csv"
    old_end_ms = int(pd.read_csv(sample, usecols=["close_time"])["close_time"].max()) + 1
    new_end_ms = int(NEW_END.timestamp() * 1000)
    if new_end_ms <= old_end_ms:
        raise RuntimeError(f"invalid extension boundary old={old_end_ms} new={new_end_ms}")
    day = pd.to_datetime(old_end_ms, unit="ms", utc=True).date().isoformat()
    jobs = [(symbol, interval) for symbol in symbols for interval in INTERVALS]
    results: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(append_one, symbol, interval, old_end_ms, new_end_ms, day): (symbol, interval) for symbol, interval in jobs}
        for index, future in enumerate(as_completed(futures), start=1):
            results.append(future.result())
            if index % 25 == 0 or index == len(jobs):
                print(f"completed {index}/{len(jobs)}", flush=True)
    report = {
        "status": "PASS", "source": str(SOURCE), "target": str(TARGET),
        "symbols": len(symbols), "intervals": sorted(INTERVALS), "day": day,
        "old_end_ms": old_end_ms, "new_end_ms": new_end_ms,
        "old_end_utc": pd.to_datetime(old_end_ms, unit="ms", utc=True).isoformat(),
        "new_end_utc": pd.to_datetime(new_end_ms, unit="ms", utc=True).isoformat(),
        "rows_appended": sum(int(item["new_rows"]) for item in results),
        "results": results,
    }
    (RESULTS / "round6_data_extension.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in report if key != "results"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
