#!/usr/bin/env python3
"""Download exact-symbol Binance USD-M funding rates for V157.

This dataset is deliberately separate from the event-contract price files.
It contains only BTCUSDT and ETHUSDT funding records, never a ticker search
result.  Published monthly archives are used through the last available
month; the non-overlapping recent window is filled from the official REST
funding-history endpoint.  The model later applies an event-time as-of guard
so a funding record at the event timestamp cannot enter that signal.
"""

from __future__ import annotations

import io
import json
import time
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import requests


MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data_funding_rate_v157"
MANIFEST_PATH = DATA_DIR / "manifest_v157.json"
ARCHIVE_ROOT = "https://data.binance.vision/data/futures/um/monthly/fundingRate"
REST_ROOT = "https://fapi.binance.com"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
ARCHIVE_MONTHS = tuple(pd.period_range("2026-02", "2026-07", freq="M").astype(str))
REST_START = pd.Timestamp("2026-08-01T00:00:00Z")
RECENT_MANIFEST = MODULE_DIR / "data_recent" / "manifest_recent.json"
USER_AGENT = "LimeFinance-funding-rate-v157/1.0"


def _request(session: requests.Session, url: str, params: dict | None = None) -> requests.Response:
    last_error: Exception | None = None
    for attempt in range(6):
        try:
            response = session.get(
                url,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
                timeout=60,
            )
            if response.status_code == 200:
                return response
            if response.status_code in {418, 429, 500, 502, 503, 504}:
                time.sleep(min(8.0, 1.5 ** attempt))
                continue
            response.raise_for_status()
        except (requests.RequestException, OSError) as exc:
            last_error = exc
            if attempt + 1 < 6:
                time.sleep(min(8.0, 1.5 ** attempt))
    raise RuntimeError(f"request failed after retries: {url}: {last_error}")


def _archive_month(session: requests.Session, symbol: str, month: str) -> pd.DataFrame:
    url = f"{ARCHIVE_ROOT}/{symbol}/{symbol}-fundingRate-{month}.zip"
    response = _request(session, url)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        csv_names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if len(csv_names) != 1:
            raise RuntimeError(f"unexpected CSV members for {url}: {csv_names}")
        with archive.open(csv_names[0]) as handle:
            raw = pd.read_csv(handle)
    expected = {"calc_time", "funding_interval_hours", "last_funding_rate"}
    if not expected.issubset(raw.columns):
        raise RuntimeError(f"unexpected funding columns for {url}: {list(raw.columns)}")
    output = pd.DataFrame(
        {
            "symbol": symbol,
            "funding_time": pd.to_datetime(raw["calc_time"], unit="ms", utc=True),
            "funding_interval_hours": pd.to_numeric(
                raw["funding_interval_hours"], errors="coerce"
            ),
            "funding_rate": pd.to_numeric(raw["last_funding_rate"], errors="coerce"),
            "source": "monthly_archive",
        }
    )
    return output


def _rest_history(
    session: requests.Session,
    symbol: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    cursor = start_ms
    rows: list[dict] = []
    while cursor < end_ms:
        payload = _request(
            session,
            f"{REST_ROOT}/fapi/v1/fundingRate",
            {"symbol": symbol, "startTime": cursor, "endTime": end_ms - 1, "limit": 1000},
        ).json()
        if not payload:
            break
        rows.extend(payload)
        last_time = max(int(item["fundingTime"]) for item in payload)
        next_cursor = last_time + 1
        if next_cursor <= cursor:
            raise RuntimeError(f"funding REST cursor did not advance for {symbol}")
        cursor = next_cursor
        if len(payload) < 1000:
            break
    if not rows:
        raise RuntimeError(f"no funding REST rows for {symbol} in {start}..{end}")
    raw = pd.DataFrame(rows)
    if raw["symbol"].astype(str).ne(symbol).any():
        raise RuntimeError(f"funding REST symbol mismatch: expected {symbol}")
    return pd.DataFrame(
        {
            "symbol": symbol,
            "funding_time": pd.to_datetime(raw["fundingTime"], unit="ms", utc=True),
            "funding_interval_hours": 8.0,
            "funding_rate": pd.to_numeric(raw["fundingRate"], errors="coerce"),
            "source": "rest_funding_rate",
        }
    )


def _load_recent_end() -> pd.Timestamp:
    if not RECENT_MANIFEST.exists():
        raise FileNotFoundError(RECENT_MANIFEST)
    metadata = json.loads(RECENT_MANIFEST.read_text(encoding="utf-8"))
    return pd.Timestamp(metadata["end_time_utc"])


def _build_symbol(session: requests.Session, symbol: str, recent_end: pd.Timestamp) -> tuple[pd.DataFrame, dict]:
    archive_parts = [_archive_month(session, symbol, month) for month in ARCHIVE_MONTHS]
    rest = _rest_history(session, symbol, REST_START, recent_end)
    frame = pd.concat([*archive_parts, rest], ignore_index=True)
    if frame["symbol"].astype(str).ne(symbol).any():
        raise RuntimeError(f"funding symbol mismatch after merge: {symbol}")
    frame["funding_time"] = pd.to_datetime(frame["funding_time"], utc=True)
    frame = (
        frame.sort_values(["funding_time", "source"])
        .drop_duplicates(["symbol", "funding_time"], keep="last")
        .reset_index(drop=True)
    )
    frame = frame[frame["funding_time"].between(REST_START - pd.Timedelta(days=190), recent_end)]
    if frame.empty:
        raise RuntimeError(f"empty funding frame for {symbol}")
    gaps = frame["funding_time"].diff().dropna()
    if gaps.gt(pd.Timedelta(hours=12)).any():
        raise RuntimeError(f"funding history gap over 12h for {symbol}")
    output = DATA_DIR / f"{symbol}_funding_rate.csv"
    frame.to_csv(output, index=False, encoding="utf-8-sig")
    meta = {
        "symbol": symbol,
        "row_count": int(len(frame)),
        "coverage_start_utc": frame["funding_time"].min().isoformat(),
        "coverage_end_utc": frame["funding_time"].max().isoformat(),
        "archive_months": list(ARCHIVE_MONTHS),
        "rest_start_utc": REST_START.isoformat(),
        "rest_end_utc": recent_end.isoformat(),
        "file": str(output.relative_to(MODULE_DIR.parent)),
    }
    return frame, meta


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    recent_end = _load_recent_end()
    if recent_end <= REST_START:
        raise RuntimeError(f"recent funding end is not after REST start: {recent_end}")
    manifest = {
        "source": "Binance USD-M Futures monthly fundingRate archive + official REST fundingRate",
        "archive_root": ARCHIVE_ROOT,
        "rest_endpoint": f"{REST_ROOT}/fapi/v1/fundingRate",
        "symbols": list(SYMBOLS),
        "archive_months": list(ARCHIVE_MONTHS),
        "recent_manifest": str(RECENT_MANIFEST),
        "assets": {},
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    with requests.Session() as session:
        for symbol in SYMBOLS:
            _, metadata = _build_symbol(session, symbol, recent_end)
            manifest["assets"][symbol] = metadata
            print(json.dumps(metadata, ensure_ascii=False), flush=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "manifest": str(MANIFEST_PATH)}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
