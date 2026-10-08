#!/usr/bin/env python3
"""Download a non-overlapping recent BTC/ETH 1m extension for fresh audit.

The frozen six-month files are never overwritten.  This extension starts at
the existing manifest cutoff and ends at the latest completed Binance Futures
1m candle available when the script runs.
"""

from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import requests


MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data_recent" / "1m"
BASE_MANIFEST = MODULE_DIR / "data" / "manifest.json"
API_ROOT = "https://fapi.binance.com"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
INTERVAL_MS = 60_000
HEADER = [
    "open_time", "open", "high", "low", "close", "volume", "close_time",
    "quote_vol", "trades", "taker_buy_base", "taker_buy_quote",
]


def _get(session: requests.Session, url: str, params: dict | None = None):
    for attempt in range(6):
        response = session.get(url, params=params, timeout=30)
        if response.status_code == 200:
            return response
        if response.status_code in {418, 429, 500, 502, 503, 504}:
            time.sleep(1.5 * (attempt + 1))
            continue
        response.raise_for_status()
    raise RuntimeError(f"request failed after retries: {url}")


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


def _fetch_symbol(session: requests.Session, symbol: str, start_ms: int, end_ms: int) -> int:
    rows: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        payload = _get(
            session,
            f"{API_ROOT}/fapi/v1/klines",
            {
                "symbol": symbol,
                "interval": "1m",
                "startTime": cursor,
                "endTime": end_ms - 1,
                "limit": 1500,
            },
        ).json()
        if not payload:
            break
        rows.extend(row[:11] for row in payload if start_ms <= int(row[0]) < end_ms)
        last_open = int(payload[-1][0])
        next_cursor = last_open + INTERVAL_MS
        if next_cursor <= cursor:
            break
        cursor = next_cursor
    rows = sorted({int(row[0]): row for row in rows}.values(), key=lambda row: int(row[0]))
    expected = (end_ms - start_ms) // INTERVAL_MS
    if len(rows) != expected:
        raise RuntimeError(f"{symbol}: expected {expected} rows, got {len(rows)}")
    for left, right in zip(rows, rows[1:]):
        if int(right[0]) - int(left[0]) != INTERVAL_MS:
            raise RuntimeError(f"{symbol}: recent extension has a timestamp gap")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / f"{symbol}_1m.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(rows)
    return len(rows)


def main() -> int:
    manifest = json.loads(BASE_MANIFEST.read_text(encoding="utf-8"))
    start_ms = _ms(manifest["end_time_utc"])
    with requests.Session() as session:
        server_time = int(_get(session, f"{API_ROOT}/fapi/v1/time").json()["serverTime"])
        end_ms = (server_time // INTERVAL_MS) * INTERVAL_MS
        counts = {symbol: _fetch_symbol(session, symbol, start_ms, end_ms) for symbol in SYMBOLS}
    metadata = {
        "source": "Binance USD-M Futures REST API",
        "base_manifest": str(BASE_MANIFEST),
        "start_time_utc": datetime.fromtimestamp(start_ms / 1000, timezone.utc).isoformat(),
        "end_time_utc": datetime.fromtimestamp(end_ms / 1000, timezone.utc).isoformat(),
        "symbols": list(SYMBOLS),
        "interval": "1m",
        "rows": counts,
    }
    (DATA_DIR.parent / "manifest_recent.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
