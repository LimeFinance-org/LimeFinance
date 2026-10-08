#!/usr/bin/env python3
"""Download a pre-training year for the BTC/ETH 10m robustness probe.

The existing ``data`` directory is the frozen six-month research sample and
``data_recent`` is its independent extension.  This script writes only the
365 days immediately before the frozen sample into ``data_long`` so that a
longer causal training window can be tested without changing either holdout.

The symbols are Binance USDⓈ-M perpetual futures symbols, not on-chain token
contract addresses: BTCUSDT is the native BTC price feed and ETHUSDT is the
native ETH price feed in this futures market.  WBTC is deliberately absent.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import download_kline_6mos as source  # noqa: E402


MODULE_DIR = Path(__file__).resolve().parent
DATA_DIR = MODULE_DIR / "data_long"
REFERENCE_MANIFEST = MODULE_DIR / "data" / "manifest.json"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
INTERVAL = "1m"
PRETRAIN_DAYS = 365


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def main() -> int:
    reference = json.loads(REFERENCE_MANIFEST.read_text(encoding="utf-8"))
    frozen_start = _parse_iso(reference["start_time_utc"])
    frozen_end = _parse_iso(reference["end_time_utc"])
    start_dt = frozen_start - timedelta(days=PRETRAIN_DAYS)
    end_dt = frozen_start
    start_ms = source.utc_ms(start_dt)
    end_ms = source.utc_ms(end_dt)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    source.TARGET = DATA_DIR
    limiter = source.WeightLimiter()
    results: list[dict] = []
    for symbol in SYMBOLS:
        print(
            json.dumps(
                {
                    "symbol": symbol,
                    "interval": INTERVAL,
                    "start_time_utc": start_dt.isoformat(),
                    "end_time_utc": end_dt.isoformat(),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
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
        "reference_manifest": str(REFERENCE_MANIFEST),
        "start_time_utc": start_dt.isoformat(),
        "end_time_utc": end_dt.isoformat(),
        "symbols": list(SYMBOLS),
        "interval": INTERVAL,
        "pretrain_days": PRETRAIN_DAYS,
        "asset_scope": {
            "market": "Binance USDⓈ-M perpetual futures",
            "symbols_only": list(SYMBOLS),
            "onchain_proxy_excluded": "WBTC",
        },
        "results": results,
    }
    (DATA_DIR / "manifest_long.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
