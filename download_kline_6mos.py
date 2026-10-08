#!/usr/bin/env python3
"""Download the latest six months of Binance USDⓈ-M futures klines.

The bulk of the history comes from Binance's official data archive.  The
current calendar month is read from daily archives and the current day is
filled from the REST API.  The output CSV layout matches kline_1mos.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests


ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "kline_6mos"
API_ROOT = "https://fapi.binance.com"
# Official Binance data bucket, using the regional S3 endpoint for faster
# bulk access than the documentation site's CDN hostname.
ARCHIVE_ROOT = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um"
INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
INTERVALS = tuple(INTERVAL_MS)
CSV_HEADER = [
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_vol",
    "trades",
    "taker_buy_base",
    "taker_buy_quote",
]
EXCLUDED_SYMBOLS = {"USDCUSDT", "USDTUSDC"}
MAX_WORKERS = 64
REQUEST_TIMEOUT = 60


def utc_ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def month_start(value: datetime) -> datetime:
    return value.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def add_months(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + value.month - 1 + months
    year, month0 = divmod(month_index, 12)
    return value.replace(year=year, month=month0 + 1, day=1)


def session_get(session: requests.Session, url: str, *, params: dict | None = None) -> requests.Response:
    last_error: Exception | None = None
    for attempt in range(6):
        try:
            response = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
            if response.status_code == 200:
                return response
            if response.status_code == 404:
                return response
            if response.status_code in {418, 429, 500, 502, 503, 504}:
                time.sleep(min(30.0, 1.5 * (attempt + 1)))
                continue
            response.raise_for_status()
        except requests.RequestException as error:
            last_error = error
            time.sleep(min(30.0, 1.5 * (attempt + 1)))
    raise RuntimeError(f"request failed after retries: {url}; {last_error}")


class WeightLimiter:
    """Keep REST request weight below Binance's 2400/minute IP limit."""

    def __init__(self, capacity: int = 2200, window_seconds: float = 60.0) -> None:
        self.capacity = capacity
        self.window_seconds = window_seconds
        self.events: deque[tuple[float, int]] = deque()
        self.total = 0
        self.condition = threading.Condition()

    def acquire(self, weight: int) -> None:
        with self.condition:
            while True:
                now = time.monotonic()
                while self.events and now - self.events[0][0] >= self.window_seconds:
                    _, old_weight = self.events.popleft()
                    self.total -= old_weight
                if self.total + weight <= self.capacity:
                    self.events.append((now, weight))
                    self.total += weight
                    return
                wait_for = self.window_seconds - (now - self.events[0][0]) + 0.02
                self.condition.wait(timeout=max(0.05, wait_for))


def fetch_exchange_and_universe(session: requests.Session) -> tuple[dict, list[dict], list[dict], int, int]:
    exchange = session_get(session, f"{API_ROOT}/fapi/v1/exchangeInfo").json()
    server_time = session_get(session, f"{API_ROOT}/fapi/v1/time").json()["serverTime"]
    now = datetime.fromtimestamp(server_time / 1000, timezone.utc)
    # Calendar-aware six-month subtraction: the requested period is rolling,
    # not six fixed calendar files.
    start_dt = add_months(now, -6).replace(
        day=now.day,
        hour=now.hour,
        minute=now.minute,
        second=now.second,
        microsecond=now.microsecond,
    )
    start_ms = utc_ms(start_dt)

    market_cap_response = session_get(
        session,
        "https://api.coingecko.com/api/v3/coins/markets",
        params={
            "vs_currency": "usd",
            "order": "market_cap_desc",
            "per_page": 10,
            "page": 1,
            "sparkline": "false",
        },
    )
    top10 = market_cap_response.json()
    top10_assets = {str(item["symbol"]).upper() for item in top10}

    candidates = [
        item
        for item in exchange["symbols"]
        if item.get("status") == "TRADING"
        and item.get("contractType") == "PERPETUAL"
        and item.get("quoteAsset") == "USDT"
        and item.get("marginAsset") == "USDT"
        and int(item["onboardDate"]) <= start_ms
    ]
    excluded = [
        item
        for item in candidates
        if item["symbol"] in EXCLUDED_SYMBOLS or str(item.get("baseAsset", "")).upper() in top10_assets
    ]
    universe = [item for item in candidates if item not in excluded]
    return exchange, top10, universe, start_ms, server_time


def archive_specs(symbol: str, interval: str, start_dt: datetime, end_dt: datetime) -> list[tuple[str, str]]:
    """Return (kind, URL) entries in chronological order."""
    specs: list[tuple[str, str]] = []
    current_month = month_start(end_dt)
    cursor = month_start(start_dt)
    while cursor < current_month:
        ym = cursor.strftime("%Y-%m")
        safe_symbol = quote(symbol, safe="")
        url = f"{ARCHIVE_ROOT}/monthly/klines/{safe_symbol}/{interval}/{safe_symbol}-{interval}-{ym}.zip"
        specs.append(("archive", url))
        cursor = add_months(cursor, 1)

    # The monthly archive for the in-progress month is not published yet.
    day = max(start_dt.date(), current_month.date())
    final_archive_day = (end_dt - timedelta(days=1)).date()
    while day <= final_archive_day:
        day_text = day.isoformat()
        safe_symbol = quote(symbol, safe="")
        url = f"{ARCHIVE_ROOT}/daily/klines/{safe_symbol}/{interval}/{safe_symbol}-{interval}-{day_text}.zip"
        specs.append(("archive", url))
        day += timedelta(days=1)
    return specs


def write_archive_rows(
    response: requests.Response,
    output: io.TextIOBase,
    start_ms: int,
    end_ms: int,
    seen: set[int],
) -> int:
    written = 0
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if not members:
            raise RuntimeError("archive does not contain a CSV")
        with archive.open(members[0], "r") as binary_stream:
            text_stream = io.TextIOWrapper(binary_stream, encoding="utf-8-sig", newline="")
            reader = csv.reader(text_stream)
            writer = csv.writer(output, lineterminator="\n")
            for row in reader:
                if not row or row[0].strip().lower() in {"open_time", "open time"}:
                    continue
                try:
                    open_time = int(float(row[0]))
                except (ValueError, TypeError):
                    continue
                if start_ms <= open_time < end_ms and open_time not in seen:
                    writer.writerow(row[:11])
                    seen.add(open_time)
                    written += 1
    return written


def api_rows(
    session: requests.Session,
    limiter: WeightLimiter,
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
) -> list[list]:
    if start_ms >= end_ms:
        return []
    limiter.acquire(10)  # limit=1500, per the official Kline weight table
    response = session_get(
        session,
        f"{API_ROOT}/fapi/v1/klines",
        params={
            "symbol": symbol,
            "interval": interval,
            "startTime": start_ms,
            "endTime": end_ms - 1,
            "limit": 1500,
        },
    )
    if response.status_code == 404:
        return []
    payload = response.json()
    if not isinstance(payload, list):
        raise RuntimeError(f"unexpected Kline response for {symbol} {interval}: {payload}")
    return [row[:11] for row in payload if int(row[0]) >= start_ms and int(row[0]) < end_ms]


def process_job(
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    start_dt: datetime,
    end_dt: datetime,
    limiter: WeightLimiter,
) -> dict:
    interval_dir = TARGET / interval
    interval_dir.mkdir(parents=True, exist_ok=True)
    final_path = interval_dir / f"{symbol}_{interval}.csv"
    if final_path.exists() and final_path.stat().st_size > len(",".join(CSV_HEADER)):
        return {"symbol": symbol, "interval": interval, "status": "EXISTING", "rows": -1}

    part_path = final_path.with_suffix(".csv.part")
    seen: set[int] = set()
    rows_written = 0
    missing_archives: list[str] = []
    session = requests.Session()
    try:
        with part_path.open("w", encoding="utf-8", newline="") as output:
            csv.writer(output, lineterminator="\n").writerow(CSV_HEADER)
            for _, url in archive_specs(symbol, interval, start_dt, end_dt):
                response = session_get(session, url)
                if response.status_code == 404:
                    missing_archives.append(url)
                    continue
                rows_written += write_archive_rows(response, output, start_ms, end_ms, seen)

            # The current day is not yet in data.binance.vision.  Fetch only
            # completed candles from the REST endpoint.
            current_day_start = utc_ms(end_dt.replace(hour=0, minute=0, second=0, microsecond=0))
            rows = api_rows(session, limiter, symbol, interval, max(start_ms, current_day_start), end_ms)
            writer = csv.writer(output, lineterminator="\n")
            for row in rows:
                open_time = int(row[0])
                if open_time not in seen:
                    writer.writerow(row)
                    seen.add(open_time)
                    rows_written += 1
        expected = (end_ms - start_ms) // INTERVAL_MS[interval]
        coverage = rows_written / expected if expected else 0.0
        if coverage < 0.98:
            raise RuntimeError(
                f"{symbol} {interval}: only {rows_written}/{expected} rows ({coverage:.2%}); "
                f"missing_archives={len(missing_archives)}"
            )
        os.replace(part_path, final_path)
    except Exception:
        if part_path.exists():
            part_path.unlink()
        raise
    finally:
        session.close()

    return {
        "symbol": symbol,
        "interval": interval,
        "status": "PASS",
        "rows": rows_written,
        "expected": expected,
        "coverage": coverage,
        "missing_archives": len(missing_archives),
    }


def main() -> int:
    TARGET.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    exchange, top10, universe, start_ms, server_time = fetch_exchange_and_universe(session)
    session.close()
    end_dt = datetime.fromtimestamp(server_time / 1000, timezone.utc)
    start_dt = datetime.fromtimestamp(start_ms / 1000, timezone.utc)
    end_ms_by_interval = {interval: (server_time // step) * step for interval, step in INTERVAL_MS.items()}

    metadata = {
        "source": "Binance USDⓈ-M Futures REST API and official data.binance.vision archive",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "server_time_utc": end_dt.isoformat(),
        "start_time_utc": start_dt.isoformat(),
        "end_time_utc_by_interval": {
            interval: datetime.fromtimestamp(end_ms / 1000, timezone.utc).isoformat()
            for interval, end_ms in end_ms_by_interval.items()
        },
        "filters": {
            "contractType": "PERPETUAL",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "status": "TRADING",
            "listed_at_least_six_months": True,
            "excluded_symbols": sorted(EXCLUDED_SYMBOLS),
            "excluded_top10_market_cap_assets": sorted({str(item["symbol"]).upper() for item in top10}),
        },
        "top10_market_cap": top10,
        "symbols": len(universe),
        "intervals": list(INTERVALS),
    }
    (TARGET / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (TARGET / "universe.csv").open("w", encoding="utf-8", newline="") as handle:
        fieldnames = ["symbol", "baseAsset", "onboardDate", "onboardDateUTC", "contractType", "quoteAsset", "marginAsset"]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for item in sorted(universe, key=lambda x: x["symbol"]):
            row = {key: item.get(key, "") for key in fieldnames if key != "onboardDateUTC"}
            row["onboardDateUTC"] = datetime.fromtimestamp(int(item["onboardDate"]) / 1000, timezone.utc).isoformat()
            writer.writerow(row)

    jobs = [(item["symbol"], interval) for item in universe for interval in INTERVALS]
    limiter = WeightLimiter()
    results: list[dict] = []
    failures: list[dict] = []
    started = time.monotonic()
    print(
        json.dumps(
            {
                "start_time_utc": start_dt.isoformat(),
                "end_time_utc": end_dt.isoformat(),
                "symbols": len(universe),
                "jobs": len(jobs),
                "workers": MAX_WORKERS,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        future_map = {
            pool.submit(
                process_job,
                symbol,
                interval,
                start_ms,
                end_ms_by_interval[interval],
                start_dt,
                end_dt,
                limiter,
            ): (symbol, interval)
            for symbol, interval in jobs
        }
        for index, future in enumerate(as_completed(future_map), start=1):
            symbol, interval = future_map[future]
            try:
                result = future.result()
                results.append(result)
            except Exception as error:
                result = {"symbol": symbol, "interval": interval, "status": "FAIL", "error": str(error)}
                failures.append(result)
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if index % 25 == 0 or index == len(jobs):
                elapsed = time.monotonic() - started
                print(json.dumps({"completed": index, "total": len(jobs), "failures": len(failures), "elapsed_sec": round(elapsed, 1)}, ensure_ascii=False), flush=True)

    results.sort(key=lambda x: (x["symbol"], x["interval"]))
    report = {
        "status": "PASS" if not failures else "FAIL",
        "completed_at_utc": datetime.now(timezone.utc).isoformat(),
        "symbols": len(universe),
        "jobs": len(jobs),
        "failures": failures,
        "results": results,
    }
    (TARGET / "download_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (TARGET / "download_manifest.csv").open("w", encoding="utf-8", newline="") as handle:
        keys = ["symbol", "interval", "status", "rows", "expected", "coverage", "missing_archives", "error"]
        writer = csv.DictWriter(handle, fieldnames=keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(results + failures)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
