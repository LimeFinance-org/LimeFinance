#!/usr/bin/env python3
"""Align all existing kline_6mos files to one frozen six-month window.

This repairs files produced before a resumable download was restarted: rows
outside the final window are removed and only missing trailing candles are
requested from Binance's REST API.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import requests

import download_kline_6mos as downloader


ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "kline_6mos"
INTERVAL_MS = downloader.INTERVAL_MS
HEADER = downloader.CSV_HEADER
MAX_WORKERS = 32


def iso_ms(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp() * 1000)


def repair_one(symbol: str, interval: str, start_ms: int, end_ms: int, limiter: downloader.WeightLimiter) -> dict:
    step = INTERVAL_MS[interval]
    source = TARGET / interval / f"{symbol}_{interval}.csv"
    part = source.with_suffix(".csv.repair")
    first_expected = ((start_ms + step - 1) // step) * step
    expected = (end_ms - first_expected) // step

    # Most files have already been repaired.  Check their first and last data
    # lines without scanning the full file so resumptions are inexpensive.
    if source.exists():
        with source.open("rb") as handle:
            header = handle.readline().decode("utf-8-sig").rstrip("\r\n").split(",")
            first_line = handle.readline().decode("utf-8").rstrip("\r\n")
            handle.seek(0, 2)
            end_position = handle.tell()
            handle.seek(max(0, end_position - 4096))
            tail = handle.read().decode("utf-8").splitlines()
            last_line = tail[-1] if tail else ""
        if header == HEADER and first_line and last_line:
            try:
                first_open = int(first_line.split(",", 1)[0])
                last_open = int(last_line.split(",", 1)[0])
            except ValueError:
                first_open = last_open = -1
            if first_open == first_expected and last_open == end_ms - step:
                return {"symbol": symbol, "interval": interval, "status": "EXISTING_ALIGNED", "rows": expected, "fetched": 0}

    seen: set[int] = set()
    last_open: int | None = None
    existing_count = 0
    with part.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(HEADER)
        if source.exists():
            with source.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.reader(handle)
                header = next(reader, None)
                if header != HEADER:
                    raise RuntimeError(f"{source}: bad header")
                for row in reader:
                    if len(row) != 11:
                        raise RuntimeError(f"{source}: malformed row")
                    open_time = int(row[0])
                    if first_expected <= open_time < end_ms and open_time not in seen:
                        writer.writerow(row)
                        seen.add(open_time)
                        last_open = open_time
                        existing_count += 1

        missing_start = first_expected if last_open is None else last_open + step
        fetched_rows: list[list] = []
        if missing_start < end_ms:
            session = requests.Session()
            try:
                fetched_rows = downloader.api_rows(session, limiter, symbol, interval, missing_start, end_ms)
            finally:
                session.close()
        for row in fetched_rows:
            open_time = int(row[0])
            if first_expected <= open_time < end_ms and open_time not in seen:
                writer.writerow(row)
                seen.add(open_time)
                last_open = open_time

    rows_count = len(seen)
    if rows_count != expected:
        if part.exists():
            part.unlink()
        raise RuntimeError(f"{symbol} {interval}: repaired {rows_count}/{expected} rows; fetched={len(fetched_rows)}")
    if last_open != end_ms - step:
        if part.exists():
            part.unlink()
        raise RuntimeError(f"{symbol} {interval}: bad repaired last bound {last_open}")
    os.replace(part, source)
    return {"symbol": symbol, "interval": interval, "status": "PASS", "rows": rows_count, "existing": existing_count, "fetched": len(fetched_rows)}


def main() -> int:
    metadata = json.loads((TARGET / "metadata.json").read_text(encoding="utf-8"))
    start_ms = iso_ms(metadata["start_time_utc"])
    end_ms_by_interval = {interval: iso_ms(value) for interval, value in metadata["end_time_utc_by_interval"].items()}
    universe = [row["symbol"] for row in csv.DictReader((TARGET / "universe.csv").open(encoding="utf-8", newline=""))]
    jobs = [(symbol, interval) for symbol in universe for interval in INTERVAL_MS]
    limiter = downloader.WeightLimiter()
    results: list[dict] = []
    failures: list[dict] = []
    started = time.monotonic()
    print(json.dumps({"jobs": len(jobs), "workers": MAX_WORKERS, "start_time_utc": metadata["start_time_utc"]}, ensure_ascii=False), flush=True)
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(repair_one, symbol, interval, start_ms, end_ms_by_interval[interval], limiter): (symbol, interval)
            for symbol, interval in jobs
        }
        for index, future in enumerate(as_completed(futures), start=1):
            symbol, interval = futures[future]
            try:
                results.append(future.result())
            except Exception as error:
                result = {"symbol": symbol, "interval": interval, "status": "FAIL", "error": str(error)}
                failures.append(result)
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if index % 100 == 0 or index == len(jobs):
                print(json.dumps({"completed": index, "total": len(jobs), "failures": len(failures), "elapsed_sec": round(time.monotonic() - started, 1)}, ensure_ascii=False), flush=True)
    report = {"status": "PASS" if not failures else "FAIL", "jobs": len(jobs), "failures": failures, "results": results}
    (TARGET / "repair_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
