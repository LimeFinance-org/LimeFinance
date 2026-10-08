#!/usr/bin/env python3
"""Download one public Binance Futures kline month for the fixed universe.

The public data CDN is used instead of the rate-limited REST API.  The
download is read-only with respect to Binance and writes a separate local
research data folder.
"""

from __future__ import annotations

import argparse
import io
import time
import zipfile
from pathlib import Path

import pandas as pd
import requests


ROOT = Path(__file__).resolve().parent.parent
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
HEADERS = [
    "open_time", "open", "high", "low", "close", "volume", "close_time", "quote_vol",
    "trades", "taker_buy_base", "taker_buy_quote", "ignore",
]


def download_month(month: str, timeframes: list[str], output: Path) -> None:
    symbols = pd.read_csv(UNIVERSE).symbol.astype(str).tolist()
    session = requests.Session()
    session.headers.update({"User-Agent": "LimeFinance-research/1.0"})
    output.mkdir(parents=True, exist_ok=True)
    ok: dict[str, int] = {tf: 0 for tf in timeframes}
    missing: dict[str, list[str]] = {tf: [] for tf in timeframes}
    for tf in timeframes:
        tf_dir = output / tf
        tf_dir.mkdir(parents=True, exist_ok=True)
        for number, symbol in enumerate(symbols, start=1):
            target = tf_dir / f"{symbol}_{tf}.csv"
            if target.exists() and target.stat().st_size > 100:
                ok[tf] += 1
                continue
            url = f"https://data.binance.vision/data/futures/um/monthly/klines/{symbol}/{tf}/{symbol}-{tf}-{month}.zip"
            try:
                response = session.get(url, timeout=45)
                if response.status_code == 404:
                    missing[tf].append(symbol)
                    continue
                response.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                    names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
                    if not names:
                        raise RuntimeError("zip contains no csv")
                    with archive.open(names[0]) as stream:
                        frame = pd.read_csv(stream, header=0, names=HEADERS)
                frame = frame.drop(columns=["ignore"], errors="ignore")
                frame.to_csv(target, index=False)
                ok[tf] += 1
            except Exception as exc:
                missing[tf].append(f"{symbol} ({type(exc).__name__}: {exc})")
            if number % 10 == 0 or number == len(symbols):
                print(f"{tf}: {number}/{len(symbols)} ok={ok[tf]} missing={len(missing[tf])}", flush=True)
            time.sleep(0.08)
    print({"month": month, "output": str(output), "ok": ok, "missing": missing}, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", default="2026-06", help="YYYY-MM")
    parser.add_argument("--output", default="kline_pretest_2026_06")
    parser.add_argument("--timeframes", nargs="+", default=["3m", "15m"])
    args = parser.parse_args()
    download_month(args.month, args.timeframes, ROOT / args.output)


if __name__ == "__main__":
    main()
