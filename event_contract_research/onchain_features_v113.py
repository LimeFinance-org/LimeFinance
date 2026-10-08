#!/usr/bin/env python3
"""Build causal 10-minute features from the verified Binance Web3 assets.

This module is intentionally separate from the event-contract model.  It
does not use future labels and it never forward-fills on-chain volume or
trade counts.  A one-minute DEX candle is treated as closing one minute
after its timestamp, matching ``run_research.aggregate_bars``.  Sparse DEX
minutes are retained through coverage and last-observation-age columns so a
downstream policy can reject stale observations instead of mistaking them
for activity.

The asset manifest is strict: ETHUSDT means native Ether on Ethereum, while
BTCUSDT means Ethereum WBTC as a recorded proxy because the public Binance
Web3 kline service does not expose Bitcoin mainnet.  Symbol-only matching is
not used here.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import binance_web3_onchain as web3  # noqa: E402
import run_research as research  # noqa: E402


ASSETS = ("BTCUSDT", "ETHUSDT")
RESAMPLE_RULE = "10min"
MINUTES_PER_BAR = 10
FEATURE_DIR = MODULE_DIR / "data_onchain" / "10m"
FEATURE_MANIFEST = FEATURE_DIR / "manifest_v113.json"


def _manifest_asset(asset: str) -> tuple[dict, Path]:
    manifest = json.loads(web3.MANIFEST_PATH.read_text(encoding="utf-8"))
    item = manifest.get("assets", {}).get(asset)
    if not isinstance(item, dict):
        raise RuntimeError(f"missing verified on-chain asset manifest for {asset}")
    spec = web3.ASSET_MANIFEST[asset]
    checks = {
        "chain_id": str(item.get("chain_id")) == str(spec["chain_id"]),
        "contract_address": str(item.get("contract_address", "")).lower()
        == str(spec["contract_address"]).lower(),
        "name": str(item.get("name")) == str(spec["expected_name"]),
        "symbol": str(item.get("symbol")) == str(spec["expected_symbol"]),
        "native_address_flag": bool(item.get("native_address_flag"))
        == bool(spec["expected_native_address_flag"]),
        "proxy_type": str(item.get("proxy_type")) == str(spec["proxy_type"]),
    }
    if not all(checks.values()):
        raise RuntimeError(f"on-chain asset manifest mismatch for {asset}: {checks}")
    path = Path(str(item["file"]))
    if not path.is_absolute():
        path = MODULE_DIR.parent / path
    if not path.exists():
        raise FileNotFoundError(path)
    return item, path


def _load_one_minute(asset: str) -> tuple[pd.DataFrame, dict]:
    item, path = _manifest_asset(asset)
    frame = pd.read_csv(
        path,
        usecols=[
            "event_time",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "trade_count",
            "trade_count_available",
        ],
        parse_dates=["event_time"],
    )
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    frame = frame.sort_values("event_time").drop_duplicates("event_time")
    numeric = ["open", "high", "low", "close", "volume", "trade_count"]
    frame[numeric] = frame[numeric].apply(pd.to_numeric, errors="coerce")
    frame["trade_count_available"] = frame["trade_count_available"].astype(bool)
    frame = frame.dropna(subset=["open", "high", "low", "close", "volume"])
    if frame.empty:
        raise RuntimeError(f"no usable on-chain candles for {asset}")
    return frame, item


def _aggregate_one_minute(frame: pd.DataFrame) -> pd.DataFrame:
    """Aggregate one-minute open-time candles to bars ending at event_time."""

    indexed = frame.set_index("event_time").sort_index().copy()
    indexed["source_time"] = indexed.index
    # A candle timestamp is its open time; the candle closes one minute later.
    indexed.index = indexed.index + pd.Timedelta(minutes=1)
    bars = indexed.resample(
        RESAMPLE_RULE,
        origin="epoch",
        label="right",
        closed="right",
    ).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        trade_count=("trade_count", "sum"),
        observed_count=("close", "count"),
        trade_count_observed=("trade_count_available", "sum"),
        last_source_time=("source_time", "max"),
    )
    bars["coverage"] = bars["observed_count"] / float(MINUTES_PER_BAR)
    bars["trade_count_coverage"] = bars["trade_count_observed"] / bars["observed_count"].replace(0, np.nan)
    bars["last_observation_age_min"] = (
        bars.index.to_series() - bars["last_source_time"]
    ).dt.total_seconds() / 60.0
    bars.index.name = "event_time"
    return bars


def _rolling_z(series: pd.Series, window: int) -> pd.Series:
    mean = series.rolling(window, min_periods=window).mean()
    std = series.rolling(window, min_periods=window).std(ddof=0).replace(0.0, np.nan)
    return (series - mean) / std


def build_features(asset: str, binance_bars: pd.DataFrame | None = None) -> tuple[pd.DataFrame, dict]:
    """Return one asset's causal 10m feature table and provenance metadata."""

    minute, item = _load_one_minute(asset)
    bars = _aggregate_one_minute(minute)
    close = bars["close"]
    bars["oc_ret_1"] = close.pct_change(1)
    bars["oc_ret_3"] = close.pct_change(3)
    bars["oc_ret_6"] = close.pct_change(6)
    bars["oc_range_1"] = (bars["high"] - bars["low"]) / bars["open"]
    log_volume = np.log1p(bars["volume"])
    bars["oc_volume_rel_36"] = bars["volume"] / bars["volume"].rolling(
        36, min_periods=36
    ).mean() - 1.0
    bars["oc_volume_z_36"] = _rolling_z(log_volume, 36)
    bars["oc_trade_count_rel_36"] = bars["trade_count"] / bars["trade_count"].rolling(
        36, min_periods=36
    ).mean() - 1.0

    # The quality flags are features, not imputation instructions.  In
    # particular, volume and trade_count remain zero for an empty bar only
    # because the aggregate sum is mathematically zero; the flags expose that
    # no activity was observed.
    bars["oc_valid_5"] = (
        bars["observed_count"].ge(5)
        & bars["last_observation_age_min"].le(5.0)
        & close.notna()
    ).astype(int)
    bars["oc_valid_8"] = (
        bars["observed_count"].ge(8)
        & bars["last_observation_age_min"].le(3.0)
        & close.notna()
    ).astype(int)

    if binance_bars is None:
        binance_bars = research.aggregate_bars(research.load_raw(asset), 10)
    comparison = bars[["close", "coverage"]].join(
        binance_bars[["close"]].rename(columns={"close": "binance_close"}),
        how="left",
    )
    comparison["oc_spread"] = np.log(comparison["close"] / comparison["binance_close"])
    # WBTC can have stale/illiquid observations.  Keep the raw spread for
    # audit, but only derive robust spread features inside a broad 2% band.
    clean_spread = comparison["oc_spread"].where(
        comparison["coverage"].ge(0.5) & comparison["oc_spread"].abs().le(0.02)
    )
    bars["oc_spread"] = comparison["oc_spread"]
    bars["oc_spread_change_1"] = clean_spread.diff(1)
    bars["oc_spread_change_3"] = clean_spread.diff(3)
    bars["oc_spread_z_36"] = _rolling_z(clean_spread, 36)
    bars["asset"] = asset
    bars = bars.reset_index()
    numeric_features = [
        "oc_ret_1",
        "oc_ret_3",
        "oc_ret_6",
        "oc_range_1",
        "oc_volume_rel_36",
        "oc_volume_z_36",
        "oc_trade_count_rel_36",
        "oc_spread",
        "oc_spread_change_1",
        "oc_spread_change_3",
        "oc_spread_z_36",
    ]
    bars[numeric_features] = bars[numeric_features].replace([np.inf, -np.inf], np.nan)
    metadata = {
        "asset": asset,
        "chain_id": item["chain_id"],
        "contract_address": item["contract_address"],
        "name": item["name"],
        "symbol": item["symbol"],
        "native_address_flag": item["native_address_flag"],
        "proxy_asset": item["proxy_asset"],
        "proxy_type": item["proxy_type"],
        "source_file": str(Path(item["file"])),
        "one_minute_rows": int(len(minute)),
        "ten_minute_rows": int(len(bars)),
        "ten_minute_start": bars["event_time"].min().isoformat(),
        "ten_minute_end": bars["event_time"].max().isoformat(),
        "valid_5_fraction": float(bars["oc_valid_5"].mean()),
        "valid_8_fraction": float(bars["oc_valid_8"].mean()),
        "trade_count_available_fraction": float(minute["trade_count_available"].mean()),
    }
    return bars, metadata


def build_all() -> tuple[pd.DataFrame, dict]:
    """Build and merge BTC/ETH features with explicit asset prefixes."""

    binance_bars = {asset: research.aggregate_bars(research.load_raw(asset), 10) for asset in ASSETS}
    pieces: list[pd.DataFrame] = []
    metadata: dict[str, dict] = {}
    for asset in ASSETS:
        frame, item = build_features(asset, binance_bars[asset])
        metadata[asset] = item
        pieces.append(frame)

    # Each row is keyed by event_time and the event-contract symbol.  The
    # candidate model can consume the row belonging to its own asset, while
    # cross-asset columns are joined as-of on the same completed 10m bar.
    left = pieces[0].set_index("event_time").add_prefix("btc_")
    right = pieces[1].set_index("event_time").add_prefix("eth_")
    merged = left.join(right, how="outer").reset_index()
    merged = merged.sort_values("event_time").reset_index(drop=True)
    merged["oc_cross_ret_1"] = merged["btc_oc_ret_1"] - merged["eth_oc_ret_1"]
    merged["oc_cross_ret_3"] = merged["btc_oc_ret_3"] - merged["eth_oc_ret_3"]
    merged["oc_cross_spread_change_1"] = (
        merged["btc_oc_spread_change_1"] - merged["eth_oc_spread_change_1"]
    )
    metadata_all = {
        "source": "Binance Web3 public Skill kline service",
        "interval": "1min aggregated to 10min",
        "aggregation": "open-time candle shifted one minute; right-closed 10m bars",
        "no_forward_fill_volume_or_trade_count": True,
        "assets": metadata,
        "columns": list(merged.columns),
    }
    return merged, metadata_all


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="write the feature table to data_onchain/10m")
    args = parser.parse_args()
    frame, metadata = build_all()
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    print(
        json.dumps(
            {
                "rows": len(frame),
                "start": frame["event_time"].min().isoformat(),
                "end": frame["event_time"].max().isoformat(),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if args.write:
        FEATURE_DIR.mkdir(parents=True, exist_ok=True)
        frame.to_csv(FEATURE_DIR / "onchain_features_10m_v113.csv", index=False, encoding="utf-8-sig")
        FEATURE_MANIFEST.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps({"saved": str(FEATURE_DIR)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
