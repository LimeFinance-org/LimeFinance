#!/usr/bin/env python3
"""Prepare a predeclared EMA/MTF experiment with a strict half/half split."""

from __future__ import annotations

import hashlib
import json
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
UNIVERSE_SIZE = 100
WARMUP_BARS = 300


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def symbols(tf: str) -> set[str]:
    suffix = f"_{tf}.csv"
    return {path.name[: -len(suffix)] for path in (DATA / tf).glob(f"*{suffix}")}


def read_frame(symbol: str, tf: str) -> pd.DataFrame:
    path = DATA / tf / f"{symbol}_{tf}.csv"
    frame = pd.read_csv(path, usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
    return frame.sort_values("open_time").reset_index(drop=True)


def quality(frame: pd.DataFrame, tf: str, start_ms: int, end_ms: int) -> dict[str, object]:
    step = TF_STEPS[tf]
    part = frame[(frame.open_time >= start_ms) & (frame.open_time < end_ms)]
    expected = (end_ms - start_ms) // step
    timestamps = frame.open_time.to_numpy("int64")
    in_range = part.open_time.to_numpy("int64")
    invalid = (
        (frame.open <= 0)
        | (frame.high <= 0)
        | (frame.low <= 0)
        | (frame.close <= 0)
        | (frame.high < frame[["open", "close"]].max(axis=1))
        | (frame.low > frame[["open", "close"]].min(axis=1))
        | (frame.high < frame.low)
    ).sum()
    continuous = len(in_range) > 1 and bool((pd.Series(in_range).diff().dropna() == step).all())
    return {
        "rows": int(len(part)),
        "expected_rows": int(expected),
        "coverage": float(len(part) / expected) if expected else 0.0,
        "missing": int(expected - len(part)),
        "invalid_ohlc": int(invalid),
        "duplicates": int(pd.Series(timestamps).duplicated().sum()),
        "off_grid": int((timestamps % step != 0).sum()),
        "continuous_window": continuous,
        "quote_volume": float(part.quote_vol.sum()),
    }


def make_configs() -> pd.DataFrame:
    # Every architecture is either single-timeframe or uses a completed larger-TF
    # state aligned to the smaller-TF close.  All four EMA lengths are available
    # to the engine; family variants select explicit EMA pairs/references.
    architectures = [
        ("1m", "1m"), ("3m", "3m"), ("5m", "5m"), ("15m", "15m"),
        ("15m", "1m"), ("15m", "3m"), ("5m", "1m"), ("5m", "3m"),
    ]
    trend_rules = [
        "STACK_FULL", "STACK_PERSIST", "STACK_ADX20", "STACK_ADX25",
        "SLOPE_ADX20", "SLOPE_ADX25",
    ]
    # The engine's variants are explicit and reproducible:
    # CROSS 34/80 or 34/60; CROSS_LONG 80/200 or 60/80;
    # RECLAIM/TOUCH 34 or 60; pullback/slope-reclaim references 34/60;
    # RSI_TREND_PULLBACK uses the same EMA34/80 trend plus RSI thresholds.
    families = [
        ("CROSS", 0), ("CROSS", 1),
        ("CROSS_LONG", 0), ("CROSS_LONG", 1),
        ("CROSS_PERSIST", 0), ("CROSS_PERSIST", 1),
        ("RECLAIM", 0), ("RECLAIM", 1),
        ("EMA_TOUCH", 0), ("EMA_TOUCH", 1),
        ("PULLBACK_CONFIRM", 0), ("PULLBACK_CONFIRM", 1),
        ("PULLBACK_CONFIRM", 2), ("PULLBACK_CONFIRM", 3),
        ("SLOPE_RECLAIM", 0), ("SLOPE_RECLAIM", 1),
        ("SLOPE_RECLAIM", 2), ("SLOPE_RECLAIM", 3),
        ("RSI_TREND_PULLBACK", 0), ("RSI_TREND_PULLBACK", 1),
        ("RSI_TREND_PULLBACK", 2),
    ]
    risks = [0.01, 0.03, 0.05, 0.10, 0.15]
    holds = [60, 180, 720]
    rows: list[dict[str, object]] = []
    serial = 1
    for (trend_tf, entry_tf), trend_rule, (family, variant), risk, hold in product(
        architectures, trend_rules, families, risks, holds
    ):
        rows.append(
            {
                "config_id": f"E{serial:05d}",
                "trend_tf": trend_tf,
                "entry_tf": entry_tf,
                "trend_rule": trend_rule,
                "family": family,
                "variant": variant,
                "atr_min": 0.0,
                "spread_min": 0.0,
                "stop_pct": risk,
                "target_pct": risk,
                "exit_mode": "BRACKET_ONLY",
                "max_hold_minutes": hold,
            }
        )
        serial += 1
    return pd.DataFrame(rows)


def main() -> None:
    fifteen = read_frame(next(iter(symbols("15m"))), "15m")
    study_start = int(fifteen.open_time.min())
    study_end = int(fifteen.close_time.max()) + 1
    half = study_start + (study_end - study_start) // 2
    development_end = ((half + TF_STEPS["15m"] - 1) // TF_STEPS["15m"]) * TF_STEPS["15m"]
    if not (study_start < development_end < study_end):
        raise RuntimeError("invalid half/half split")

    common = set.intersection(*(symbols(tf) for tf in TF_STEPS))
    quality_rows: list[dict[str, object]] = []
    for symbol in sorted(common):
        frames = {tf: read_frame(symbol, tf) for tf in TF_STEPS}
        # Universe membership must be decidable at the development cutoff.  The
        # historical OOS rows are audited by the engine, but never used to rank
        # or exclude symbols from the universe.
        q = {tf: quality(frames[tf], tf, study_start, development_end) for tf in TF_STEPS}
        dev_quote_volume = float(
            frames["15m"].loc[
                (frames["15m"].open_time >= study_start)
                & (frames["15m"].open_time < development_end),
                "quote_vol",
            ].sum()
        )
        if all(
            q[tf]["coverage"] == 1.0
            and q[tf]["missing"] == 0
            and q[tf]["invalid_ohlc"] == 0
            and q[tf]["duplicates"] == 0
            and q[tf]["off_grid"] == 0
            and q[tf]["continuous_window"]
            for tf in TF_STEPS
        ):
            quality_rows.append(
                {
                    "symbol": symbol,
                    "development_quote_volume": dev_quote_volume,
                    **{f"{tf}_rows": q[tf]["rows"] for tf in TF_STEPS},
                    **{f"{tf}_coverage": q[tf]["coverage"] for tf in TF_STEPS},
                }
            )
    universe = pd.DataFrame(quality_rows).sort_values(
        ["development_quote_volume", "symbol"], ascending=[False, True], kind="stable"
    ).head(UNIVERSE_SIZE).reset_index(drop=True)
    if len(universe) != UNIVERSE_SIZE:
        raise RuntimeError(f"quality-gated universe has {len(universe)} symbols")
    universe.insert(0, "universe_rank", range(1, len(universe) + 1))
    universe.to_csv(RESULTS / "universe.csv", index=False, encoding="utf-8")

    configs = make_configs()
    configs.to_csv(RESULTS / "configs.csv", index=False, encoding="utf-8")
    audit = {
        "version": "strategy_ema_mtf_research_strict_1",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "PASS",
        "data_root": str(DATA),
        "common_symbols": len(common),
        "quality_gated_symbols": len(quality_rows),
        "universe_size": len(universe),
        "study_start_ms": study_start,
        "development_end_exclusive_ms": development_end,
        "oos_start_inclusive_ms": development_end,
        "study_end_exclusive_ms": study_end,
        "study_start_utc": pd.to_datetime(study_start, unit="ms", utc=True).isoformat(),
        "split_utc": pd.to_datetime(development_end, unit="ms", utc=True).isoformat(),
        "study_end_utc": pd.to_datetime(study_end, unit="ms", utc=True).isoformat(),
        "development_days": (development_end - study_start) / 86_400_000,
        "oos_days": (study_end - development_end) / 86_400_000,
        "split_rule": "chronological half, rounded upward to the next 15m boundary",
        "universe_rule": "top 100 by development-period 15m quote volume after development-window all-TF quality gate",
        "universe_quality_window": "development period only",
        "config_count": len(configs),
        "config_sha256": sha256(RESULTS / "configs.csv"),
        "universe_sha256": sha256(RESULTS / "universe.csv"),
        "protocol_sha256": sha256(HERE / "PROTOCOL.md"),
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "warmup_bars": WARMUP_BARS,
        "real_orders_allowed": False,
    }
    write_json(RESULTS / "data_audit.json", audit)
    print(json.dumps(audit, ensure_ascii=False))


if __name__ == "__main__":
    main()
