#!/usr/bin/env python3
"""Download BTCUSDT and ETHUSDT 1m futures klines for the frozen kline_6mos window.

The existing six-month universe intentionally excludes the top market-cap
assets, including BTC and ETH.  This small companion downloader keeps the
same time window and the same official Binance archive/REST code path without
touching the original dataset.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import download_kline_6mos as source  # noqa: E402


DATA_DIR = Path(__file__).resolve().parent / "data"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
INTERVAL = "1m"


def iso_ms(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


def main() -> int:
    metadata_path = ROOT / "kline_6mos" / "metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    start_ms = iso_ms(metadata["start_time_utc"])
    end_ms = iso_ms(metadata["end_time_utc_by_interval"][INTERVAL])
    start_dt = datetime.fromtimestamp(start_ms / 1000, timezone.utc)
    end_dt = datetime.fromtimestamp(end_ms / 1000, timezone.utc)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    source.TARGET = DATA_DIR
    limiter = source.WeightLimiter()
    results: list[dict] = []
    for symbol in SYMBOLS:
        print(json.dumps({"symbol": symbol, "interval": INTERVAL}, ensure_ascii=False), flush=True)
        result = source.process_job(
            symbol,
            INTERVAL,
            start_ms,
            end_ms,
            start_dt,
            end_dt,
            limiter,
        )
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)

    manifest = {
        "source": "Binance USDⓈ-M Futures official archive and REST API",
        "reference_metadata": str(metadata_path),
        "start_time_utc": start_dt.isoformat(),
        "end_time_utc": end_dt.isoformat(),
        "symbols": list(SYMBOLS),
        "interval": INTERVAL,
        "results": results,
    }
    (DATA_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
