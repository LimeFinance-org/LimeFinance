"""Download Binance Futures 5-minute metrics for the strict 10m probe.

The archive is keyed by the exact USD-M perpetual symbol, not by a coin
ticker search.  Each event later uses only the latest metric row at least
five minutes before the event timestamp; missing observations remain missing
and an age field is retained.
"""

from __future__ import annotations

import io
import json
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data_futures_metrics" / "5m"
MANIFEST_PATH = MODULE_DIR / "data_futures_metrics" / "manifest.json"
S3_ROOT = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
ARCHIVE_ROOT = "data/futures/um/daily/metrics"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
START_DATE = date(2026, 2, 12)
END_DATE = date(2026, 8, 17)
USER_AGENT = "LimeFinance-futures-metrics/1.0"
NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}


def _request(url: str) -> bytes:
    last_error: Exception | None = None
    for attempt in range(6):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except Exception as exc:  # network archives occasionally reset TLS
            last_error = exc
            if getattr(exc, "code", None) in {403, 404}:
                raise
            time.sleep(min(8.0, 1.5 ** attempt))
    raise RuntimeError(f"request failed after retries: {url}: {last_error}")


def _list_keys(symbol: str) -> list[str]:
    prefix = f"{ARCHIVE_ROOT}/{symbol}/"
    keys: list[str] = []
    token: str | None = None
    while True:
        params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        if token:
            params["continuation-token"] = token
        raw = _request(f"{S3_ROOT}?{urllib.parse.urlencode(params)}")
        root = ElementTree.fromstring(raw)
        keys.extend(
            item.text
            for item in root.findall("s:Contents/s:Key", NS)
            if item.text and item.text.endswith(".zip")
        )
        truncated = root.findtext("s:IsTruncated", default="false", namespaces=NS)
        if truncated.lower() != "true":
            break
        token = root.findtext("s:NextContinuationToken", namespaces=NS)
        if not token:
            raise RuntimeError(f"missing continuation token for {symbol}")
    return sorted(keys)


def _key_date(key: str) -> date:
    filename = key.rsplit("/", 1)[-1].removesuffix(".zip")
    return date.fromisoformat("-".join(filename.split("-")[-3:]))


def _download_symbol(symbol: str) -> tuple[pd.DataFrame, dict]:
    keys = [
        key
        for key in _list_keys(symbol)
        if START_DATE <= _key_date(key) <= END_DATE
    ]
    if not keys:
        raise RuntimeError(f"no archive keys for {symbol}")
    def read_key(key: str) -> pd.DataFrame:
        payload = _request(f"{S3_ROOT}/{urllib.parse.quote(key, safe='/')}")
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            csv_names = [name for name in archive.namelist() if name.endswith(".csv")]
            if len(csv_names) != 1:
                raise RuntimeError(f"unexpected CSV members for {key}: {csv_names}")
            with archive.open(csv_names[0]) as handle:
                return pd.read_csv(handle)

    parts: list[pd.DataFrame] = []
    completed = 0
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {executor.submit(read_key, key): key for key in keys}
        for future in as_completed(futures):
            parts.append(future.result())
            completed += 1
            if completed % 25 == 0 or completed == len(keys):
                print(json.dumps({"symbol": symbol, "archives": completed, "total": len(keys)}), flush=True)
    """Keep a tiny pause after the burst so repeated runs are polite."""
    time.sleep(0.1)
    frame = pd.concat(parts, ignore_index=True)
    frame["create_time"] = pd.to_datetime(frame["create_time"], utc=True)
    frame = (
        frame.sort_values("create_time")
        .drop_duplicates(["create_time", "symbol"], keep="last")
        .reset_index(drop=True)
    )
    output = DATA_DIR / f"{symbol}_metrics_5m.csv"
    frame.to_csv(output, index=False, encoding="utf-8-sig")
    missing_dates = [
        (START_DATE + timedelta(days=offset)).isoformat()
        for offset in range((END_DATE - START_DATE).days + 1)
        if not any(_key_date(key).isoformat() == (START_DATE + timedelta(days=offset)).isoformat() for key in keys)
    ]
    meta = {
        "symbol": symbol,
        "archive_count": len(keys),
        "row_count": int(len(frame)),
        "requested_start": START_DATE.isoformat(),
        "requested_end": END_DATE.isoformat(),
        "downloaded_start": frame["create_time"].min().isoformat(),
        "downloaded_end": frame["create_time"].max().isoformat(),
        "missing_archive_dates": missing_dates,
        "file": str(output.relative_to(MODULE_DIR.parent)),
    }
    return frame, meta


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {
        "source": "Binance public data archive, USD-M Futures daily metrics",
        "archive_root": f"{S3_ROOT}/{ARCHIVE_ROOT}",
        "interval": "5m",
        "requested_start": START_DATE.isoformat(),
        "requested_end": END_DATE.isoformat(),
        "symbols": list(SYMBOLS),
        "assets": {},
    }
    for symbol in SYMBOLS:
        _, meta = _download_symbol(symbol)
        manifest["assets"][symbol] = meta
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "manifest": str(MANIFEST_PATH)}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
