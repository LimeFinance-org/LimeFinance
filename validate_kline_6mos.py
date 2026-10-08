#!/usr/bin/env python3
"""Validate the generated kline_6mos files without loading them into memory."""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "kline_6mos"
INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
HEADER = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_vol", "trades", "taker_buy_base", "taker_buy_quote"]


def validate_file(path: Path, interval: str, start_ms: int, end_ms: int) -> dict:
    step = INTERVAL_MS[interval]
    rows = 0
    first = None
    last = None
    previous = None
    duplicate_count = 0
    bad_step_count = 0
    bad_close_count = 0
    bad_range_count = 0
    bad_width_count = 0
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header != HEADER:
            return {"file": str(path), "error": f"bad header: {header}"}
        for row in reader:
            if len(row) != 11:
                bad_width_count += 1
                continue
            try:
                open_time = int(row[0])
                close_time = int(row[6])
            except ValueError:
                bad_width_count += 1
                continue
            rows += 1
            first = open_time if first is None else first
            last = open_time
            if not start_ms <= open_time < end_ms:
                bad_range_count += 1
            if close_time != open_time + step - 1:
                bad_close_count += 1
            if previous is not None:
                delta = open_time - previous
                if delta == 0:
                    duplicate_count += 1
                elif delta != step:
                    bad_step_count += 1
            previous = open_time
    expected = (end_ms - start_ms) // step
    return {
        "file": str(path),
        "rows": rows,
        "expected": expected,
        "coverage": rows / expected if expected else 0.0,
        "first_open_time": first,
        "last_open_time": last,
        "bad_range": bad_range_count,
        "bad_close_time": bad_close_count,
        "duplicates": duplicate_count,
        "bad_steps": bad_step_count,
        "bad_width": bad_width_count,
    }


def main() -> int:
    metadata = json.loads((TARGET / "metadata.json").read_text(encoding="utf-8"))
    start_ms = int(__import__("datetime").datetime.fromisoformat(metadata["start_time_utc"]).timestamp() * 1000)
    end_ms_by_interval = {
        interval: int(__import__("datetime").datetime.fromisoformat(value).timestamp() * 1000)
        for interval, value in metadata["end_time_utc_by_interval"].items()
    }
    results = []
    for interval, end_ms in end_ms_by_interval.items():
        files = sorted((TARGET / interval).glob(f"*_{interval}.csv"))
        for path in files:
            results.append(validate_file(path, interval, start_ms, end_ms))

    errors = []
    for result in results:
        if "error" in result:
            errors.append(result)
            continue
        if result["coverage"] < 0.98 or any(result[key] for key in ("bad_range", "bad_close_time", "duplicates", "bad_steps", "bad_width")):
            errors.append(result)

    universe = {row["symbol"] for row in __import__("csv").DictReader((TARGET / "universe.csv").open(encoding="utf-8"))}
    excluded = {"USDCUSDT", "USDTUSDC", "BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "SOLUSDT", "TRXUSDT", "HYPEUSDT"}
    unexpected_excluded = sorted(universe & excluded)
    expected_files = len(universe) * len(INTERVAL_MS)
    actual_files = len(results)
    summary = {
        "status": "PASS" if not errors and not unexpected_excluded and actual_files == expected_files else "FAIL",
        "symbols": len(universe),
        "actual_files": actual_files,
        "expected_files": expected_files,
        "errors": len(errors),
        "unexpected_excluded_symbols": unexpected_excluded,
        "by_interval": {
            interval: sum(1 for result in results if f"_{interval}.csv" in result["file"])
            for interval in INTERVAL_MS
        },
        "error_samples": errors[:20],
    }
    (TARGET / "validation_report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
