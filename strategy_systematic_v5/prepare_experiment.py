#!/usr/bin/env python3
"""Prepare the independent v2 universe, audit, and predeclared candidate grid."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from itertools import product
from pathlib import Path

import pandas as pd


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "kline_rolling_round5_day1"
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

TF_STEPS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
START_TF = "15m"
START_DAYS = 35
DEV_DAYS = 30
UNIVERSE_SIZE = 100
STUDY_START_MS = 1783257300000
DEVELOPMENT_END_MS = 1785849300000


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def symbols(tf: str) -> set[str]:
    return {
        path.name[: -len(f"_{tf}.csv")]
        for path in (DATA / tf).glob(f"*_{tf}.csv")
    }


def read_quality(symbol: str, tf: str, start_ms: int, end_ms: int) -> dict:
    path = DATA / tf / f"{symbol}_{tf}.csv"
    frame = pd.read_csv(path, usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
    frame = frame.sort_values("open_time")
    step = TF_STEPS[tf]
    open_time = frame["open_time"].to_numpy("int64")
    close_time = frame["close_time"].to_numpy("int64")
    development = frame[(frame.open_time >= start_ms) & (frame.open_time < end_ms)]
    expected = int((end_ms - start_ms) // step)
    missing = max(expected - len(development), 0)
    invalid = int(
        (
            (frame.open <= 0)
            | (frame.high <= 0)
            | (frame.low <= 0)
            | (frame.close <= 0)
            | (frame.high < frame[["open", "close"]].max(axis=1))
            | (frame.low > frame[["open", "close"]].min(axis=1))
            | (frame.high < frame.low)
        ).sum()
    )
    return {
        "rows": int(len(development)),
        "coverage": len(development) / expected if expected else 0.0,
        "missing": missing,
        "invalid": invalid,
        "duplicates": int(pd.Series(open_time).duplicated().sum()),
        "off_grid": int((open_time % step != 0).sum()),
        "bad_close_time": int((close_time != open_time + step - 1).sum()),
        "quote_volume": float(development["quote_vol"].sum()),
    }


def make_configs() -> pd.DataFrame:
    architectures = [
        ("15m", "1m"),
        ("15m", "3m"),
        ("5m", "1m"),
        ("5m", "3m"),
    ]
    trend_rules = ["RANGE_RSI20", "RANGE_RSI25", "RANGE_PRICE20"]
    families = [
        "FALSE_BREAKOUT_EXT",
    ]
    variants = list(range(8))
    filters = [(0.0000, 0.0000), (0.0010, 0.0005), (0.0020, 0.0010)]
    risks = [(0.01, 0.01), (0.03, 0.03), (0.05, 0.05), (0.10, 0.10), (0.15, 0.15)]
    exit_modes = ["BRACKET_ONLY"]
    holds = [30, 60, 180, 720]
    rows = []
    serial = 1
    for (trend_tf, entry_tf), trend_rule, family, variant, (atr_min, spread_min), (sl, tp), exit_mode, hold in product(
        architectures, trend_rules, families, variants, filters, risks, exit_modes, holds
    ):
        rows.append(
            {
                "config_id": f"V2_{serial:04d}",
                "trend_tf": trend_tf,
                "entry_tf": entry_tf,
                "trend_rule": trend_rule,
                "family": family,
                "variant": variant,
                "atr_min": atr_min,
                "spread_min": spread_min,
                "stop_pct": sl,
                "target_pct": tp,
                "exit_mode": exit_mode,
                "max_hold_minutes": hold,
            }
        )
        serial += 1
    return pd.DataFrame(rows)


def main() -> None:
    common = set.intersection(*(symbols(tf) for tf in TF_STEPS))
    end_frame = pd.read_csv(next((DATA / START_TF).glob("*_15m.csv")), usecols=["close_time"])
    end_ms = int(end_frame["close_time"].max()) + 1
    start_ms = STUDY_START_MS
    dev_end_ms = DEVELOPMENT_END_MS
    if end_ms <= dev_end_ms:
        raise RuntimeError(f"data end {end_ms} does not extend beyond development end {dev_end_ms}")

    rows = []
    for symbol in sorted(common):
        quality = {
            tf: read_quality(symbol, tf, start_ms, dev_end_ms) for tf in TF_STEPS
        }
        if all(quality[tf]["coverage"] >= 0.995 for tf in TF_STEPS) and all(
            quality[tf]["invalid"] == quality[tf]["duplicates"] == quality[tf]["off_grid"] == quality[tf]["bad_close_time"] == 0
            for tf in TF_STEPS
        ):
            rows.append(
                {
                    "symbol": symbol,
                    "development_quote_volume": quality["15m"]["quote_volume"],
                    **{f"{tf}_development_rows": quality[tf]["rows"] for tf in TF_STEPS},
                    **{f"{tf}_coverage": quality[tf]["coverage"] for tf in TF_STEPS},
                }
            )
    universe = pd.DataFrame(rows).sort_values(
        ["development_quote_volume", "symbol"], ascending=[False, True], kind="stable"
    ).head(UNIVERSE_SIZE).reset_index(drop=True)
    universe.insert(0, "universe_rank", range(1, len(universe) + 1))
    if len(universe) != UNIVERSE_SIZE:
        raise RuntimeError(f"quality-gated universe has {len(universe)} symbols")
    universe.to_csv(RESULTS / "universe.csv", index=False, encoding="utf-8")

    configs = make_configs()
    configs.to_csv(RESULTS / "configs.csv", index=False, encoding="utf-8")
    audit = {
        "version": "strategy_systematic_v2_data_audit_1",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "PASS",
        "common_symbols": len(common),
        "quality_gated_symbols": len(rows),
        "universe_size": len(universe),
        "study_start_ms": start_ms,
        "development_end_exclusive_ms": dev_end_ms,
        "oos_start_inclusive_ms": dev_end_ms,
        "study_end_exclusive_ms": end_ms,
        "study_start_utc": pd.to_datetime(start_ms, unit="ms", utc=True).isoformat(),
        "split_utc": pd.to_datetime(dev_end_ms, unit="ms", utc=True).isoformat(),
        "study_end_utc": pd.to_datetime(end_ms, unit="ms", utc=True).isoformat(),
        "universe_rule": "top 100 development 15m quote volume after all-timeframe development quality gate",
        "config_count": len(configs),
        "config_sha256": sha256(RESULTS / "configs.csv"),
        "universe_sha256": sha256(RESULTS / "universe.csv"),
        "protocol_sha256": sha256(HERE / "PROTOCOL.md"),
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "warmup_bars": 300,
        "real_orders_allowed": False,
    }
    write_json(RESULTS / "data_audit.json", audit)
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
