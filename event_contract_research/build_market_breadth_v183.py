#!/usr/bin/env python3
"""Build causal cross-sectional market-state features from ``kline_6mos``.

The source universe deliberately excludes BTCUSDT and ETHUSDT.  At each
10-minute decision timestamp this script uses only the latest completed source
bar (5m or 15m, selected at runtime) and older completed bars for every
available USDT perpetual, then aggregates robust cross-sectional
breadth/return/dispersion statistics.

This is a data-preparation step for V183.  It never reads BTC/ETH future
labels and never forward-fills a missing altcoin bar.  A row is marked with
the actual number of available symbols so downstream model code can require
explicit coverage.
"""

from __future__ import annotations

import argparse
import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = MODULE_DIR.parent
SOURCE_DIR = WORKSPACE_DIR / "kline_6mos"
RESULTS_DIR = MODULE_DIR / "results_v183"
INTERVAL_MINUTES = 15
LOOKBACK_BARS = (1, 2, 4)
OUTPUT_PATH = RESULTS_DIR / "market_features_10m_v183.csv"


def _event_times() -> pd.DatetimeIndex:
    """Build the full 10m clock covered by the source, including training."""
    metadata = json.loads((SOURCE_DIR / "metadata.json").read_text(encoding="utf-8"))
    source_start = pd.Timestamp(metadata["start_time_utc"])
    source_end = pd.Timestamp(metadata["end_time_utc_by_interval"]["1m"])
    first_event = source_start.ceil("10min")
    # A 10m target ending after the last 1m bar is not a completed label.
    last_event = source_end.floor("10min") - pd.Timedelta(minutes=10)
    return pd.date_range(first_event, last_event, freq="10min", tz="UTC")


def _symbols() -> list[str]:
    universe = pd.read_csv(SOURCE_DIR / "universe.csv", usecols=["symbol"])
    symbols = universe["symbol"].astype(str).drop_duplicates().sort_values().tolist()
    if not symbols:
        raise RuntimeError("kline_6mos universe is empty")
    return symbols


def _floor_open_ms(values: np.ndarray) -> np.ndarray:
    interval_ms = INTERVAL_MINUTES * 60 * 1000
    return values - np.mod(values, interval_ms)


def _read_returns(
    path: Path,
    event_ms: np.ndarray,
) -> dict[int, np.ndarray]:
    """Return completed-bar returns for one symbol, with gaps left missing."""
    columns = pd.read_csv(path, usecols=["open_time", "close"])
    columns = columns.drop_duplicates("open_time", keep="last").sort_values("open_time")
    open_ms = columns["open_time"].to_numpy(dtype=np.int64)
    close = columns["close"].to_numpy(dtype=np.float64)
    if len(open_ms) == 0:
        return {lookback: np.full(len(event_ms), np.nan, dtype=np.float32) for lookback in LOOKBACK_BARS}

    # At decision time t, the latest usable bar must be the last bar whose
    # open is <= t - one source interval.  Exact schedule checks prevent stale forward use
    # when a symbol has a gap or was listed later.
    latest_target = event_ms - INTERVAL_MINUTES * 60 * 1000
    latest_expected = _floor_open_ms(latest_target)
    latest_pos = np.searchsorted(open_ms, latest_expected, side="left")
    latest_ok = (
        (latest_pos < len(open_ms))
        & (open_ms[np.minimum(latest_pos, len(open_ms) - 1)] == latest_expected)
    )

    output: dict[int, np.ndarray] = {}
    for lookback in LOOKBACK_BARS:
        previous_expected = latest_expected - lookback * INTERVAL_MINUTES * 60 * 1000
        previous_pos = np.searchsorted(open_ms, previous_expected, side="left")
        previous_ok = (
            (previous_pos < len(open_ms))
            & (open_ms[np.minimum(previous_pos, len(open_ms) - 1)] == previous_expected)
        )
        valid = latest_ok & previous_ok
        values = np.full(len(event_ms), np.nan, dtype=np.float32)
        if valid.any():
            current_close = close[latest_pos[valid]]
            previous_close = close[previous_pos[valid]]
            finite = np.isfinite(current_close) & np.isfinite(previous_close) & (previous_close != 0.0)
            valid_positions = np.flatnonzero(valid)
            values[valid_positions[finite]] = (
                current_close[finite] / previous_close[finite] - 1.0
            ).astype(np.float32)
        output[lookback] = values
    return output


def _aggregate(matrix: np.ndarray, prefix: str) -> pd.DataFrame:
    finite = np.isfinite(matrix)
    count = finite.sum(axis=1).astype(np.int32)
    positive = ((matrix > 0.0) & finite).sum(axis=1)
    breadth = np.divide(
        positive,
        count,
        out=np.full(len(count), np.nan, dtype=np.float64),
        where=count > 0,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        median = np.nanmedian(matrix, axis=1)
        mean = np.nanmean(matrix, axis=1)
        dispersion = np.nanpercentile(matrix, 75, axis=1) - np.nanpercentile(
            matrix, 25, axis=1
        )
    return pd.DataFrame(
        {
            f"market_count_{prefix}": count,
            f"market_breadth_{prefix}": breadth,
            f"market_median_return_{prefix}": median,
            f"market_mean_return_{prefix}": mean,
            f"market_dispersion_{prefix}": dispersion,
        }
    )


def main() -> int:
    global INTERVAL_MINUTES, LOOKBACK_BARS, OUTPUT_PATH
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--bar-minutes",
        type=int,
        choices=(5, 15),
        default=15,
        help="completed source-bar interval; the decision clock remains 10 minutes",
    )
    parser.add_argument(
        "--lookback-bars",
        type=int,
        nargs="+",
        default=None,
        help="bar lookbacks; defaults to [1, 2, 4] for 15m and [1, 3, 6, 12] for 5m",
    )
    args = parser.parse_args()
    INTERVAL_MINUTES = args.bar_minutes
    LOOKBACK_BARS = tuple(
        args.lookback_bars
        if args.lookback_bars is not None
        else ((1, 3, 6, 12) if INTERVAL_MINUTES == 5 else (1, 2, 4))
    )
    if any(lookback <= 0 for lookback in LOOKBACK_BARS):
        raise ValueError("lookback bars must be positive")
    OUTPUT_PATH = RESULTS_DIR / f"market_features_{INTERVAL_MINUTES}m_v183.csv"
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    times = _event_times()
    symbols = _symbols()
    # pandas may retain a millisecond-resolution datetime64 after parsing
    # UTC CSV timestamps; normalize explicitly instead of assuming ns.
    event_ms = (
        times.tz_convert("UTC")
        .tz_localize(None)
        .to_numpy(dtype="datetime64[ms]")
        .astype(np.int64)
    )
    matrices = {
        lookback: np.full((len(times), len(symbols)), np.nan, dtype=np.float32)
        for lookback in LOOKBACK_BARS
    }

    processed = 0
    missing = 0
    for index, symbol in enumerate(symbols):
        path = SOURCE_DIR / f"{INTERVAL_MINUTES}m" / f"{symbol}_{INTERVAL_MINUTES}m.csv"
        if not path.exists():
            missing += 1
            continue
        returns = _read_returns(path, event_ms)
        for lookback in LOOKBACK_BARS:
            matrices[lookback][:, index] = returns[lookback]
        processed += 1
        if processed % 50 == 0 or processed == len(symbols):
            print(
                json.dumps(
                    {
                        "status": "processed",
                        "processed": processed,
                        "total": len(symbols),
                        "missing_files": missing,
                    }
                ),
                flush=True,
            )

    pieces = [pd.DataFrame({"event_time": times})]
    for lookback in LOOKBACK_BARS:
        pieces.append(_aggregate(matrices[lookback], str(lookback)))
    output = pd.concat(pieces, axis=1)
    first_lookback = LOOKBACK_BARS[0]
    last_lookback = LOOKBACK_BARS[-1]
    output[f"market_coverage_{first_lookback}"] = (
        output[f"market_count_{first_lookback}"] / max(processed, 1)
    )
    output[f"market_breadth_delta_{first_lookback}_{last_lookback}"] = (
        output[f"market_breadth_{first_lookback}"]
        - output[f"market_breadth_{last_lookback}"]
    )
    output[f"market_median_return_delta_{first_lookback}_{last_lookback}"] = (
        output[f"market_median_return_{first_lookback}"]
        - output[f"market_median_return_{last_lookback}"]
    )
    output.to_csv(OUTPUT_PATH, index=False, encoding="utf-8-sig")
    metadata = {
        "source": str(SOURCE_DIR),
        "interval_minutes": INTERVAL_MINUTES,
        "lookback_bars": list(LOOKBACK_BARS),
        "symbols_in_universe": len(symbols),
        "symbols_processed": processed,
        "missing_files": missing,
        "event_rows": len(output),
        "event_start": times.min().isoformat() if len(times) else None,
        "event_end": times.max().isoformat() if len(times) else None,
        "output": str(OUTPUT_PATH),
        "no_forward_fill": True,
        "uses_only_completed_bar": True,
    }
    (RESULTS_DIR / f"market_features_{INTERVAL_MINUTES}m_metadata_v183.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"status": "PASS", **metadata}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
