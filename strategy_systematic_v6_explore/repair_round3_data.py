#!/usr/bin/env python3
"""Repair internal timestamp gaps before the frozen-candidate extension OOS run."""

from __future__ import annotations

import csv
import json
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from download_round2_vision import INTERVALS, fetch_day


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SOURCE = ROOT / "kline_rolling_round2_vision5_ext"
TARGET = ROOT / "kline_rolling_round2_vision6_clean"
UNIVERSE = HERE / "results" / "universe.csv"
MAX_WORKERS = 8


def read_csv(path: Path) -> tuple[list[str], list[list[str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    if not rows:
        raise RuntimeError(f"empty file: {path}")
    header = rows[0]
    data = [row[:11] for row in rows[1:] if len(row) >= 11]
    return header, data


def repair_one(symbol: str, interval: str) -> dict:
    step = INTERVALS[interval]
    source = SOURCE / interval / f"{symbol}_{interval}.csv"
    target = TARGET / interval / f"{symbol}_{interval}.csv"
    header, rows = read_csv(source)
    by_open = {int(row[0]): row for row in rows}
    opens = sorted(by_open)
    missing: list[int] = []
    for left, right in zip(opens, opens[1:]):
        if right - left > step:
            missing.extend(range(left + step, right, step))
    dates = sorted(
        {
            datetime.fromtimestamp(open_time / 1000, tz=timezone.utc).date().isoformat()
            for open_time in missing
        }
    )
    fetched = 0
    for day in dates:
        for row in fetch_day(symbol, interval, day):
            open_time = int(row[0])
            if open_time in missing:
                by_open[open_time] = row
                fetched += 1
    repaired = sorted(by_open)
    unresolved = [
        (left, right)
        for left, right in zip(repaired, repaired[1:])
        if right - left != step
    ]
    if unresolved:
        raise RuntimeError(
            f"{symbol} {interval}: unresolved gaps={unresolved[:3]} missing={len(missing)} fetched={fetched}"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(by_open[open_time] for open_time in repaired)
    return {
        "symbol": symbol,
        "interval": interval,
        "original_rows": len(rows),
        "missing_before": len(missing),
        "repaired_rows": fetched,
        "final_rows": len(repaired),
        "repair_days": dates,
    }


def main() -> None:
    if TARGET.exists():
        raise RuntimeError(f"target already exists: {TARGET}")
    symbols = [str(value) for value in __import__("pandas").read_csv(UNIVERSE)["symbol"]]
    jobs = [(symbol, interval) for symbol in symbols for interval in INTERVALS]
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(repair_one, symbol, interval): (symbol, interval)
            for symbol, interval in jobs
        }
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
        "jobs": len(results),
        "files_with_repairs": sum(item["repaired_rows"] > 0 for item in results),
        "rows_repaired": sum(item["repaired_rows"] for item in results),
        "results": results,
    }
    output = HERE / "results" / "round3_data_repair.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in report if key != "results"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
