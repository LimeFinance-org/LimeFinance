#!/usr/bin/env python3
"""Audit kline_1mos and freeze the development-only EMA experiment inputs."""

from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
DATA = WORKSPACE / "kline_1mos"
RESULTS = HERE / "results"
TIMEFRAMES = ("1m", "3m", "5m", "15m")
STEP_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000}
EMA_LENGTHS = (34, 60, 80, 200)
STUDY_DAYS = 30
DEVELOPMENT_DAYS = 15
MIN_DEVELOPMENT_COVERAGE = 0.995
UNIVERSE_SIZE = 100
SEED = 20260811

TF_PAIRS = (
    ("1m", "1m"),
    ("3m", "3m"),
    ("5m", "5m"),
    ("15m", "15m"),
    ("3m", "1m"),
    ("5m", "1m"),
    ("15m", "1m"),
    ("5m", "3m"),
    ("15m", "3m"),
    ("15m", "5m"),
)
TREND_RULES = (
    "T1_34_60",
    "T2_34_80",
    "T3_34_200",
    "T4_34_60_80",
    "T5_full_stack",
)
ENTRY_RULES = (
    "E1_close_cross_34",
    "E2_ema34_cross_60",
    "E3_ema34_cross_80",
    "E4_stack_activation",
)
RISK_PCTS = (1, 3, 5, 10, 15)


@dataclass
class Coverage:
    symbol: str
    timeframe: str
    rows_total: int
    first_open_ms: int
    last_open_ms: int
    development_rows: int
    development_expected: int
    development_coverage: float
    development_missing: int
    development_duplicates: int
    development_off_grid: int
    development_invalid_ohlc: int
    oos_rows: int
    oos_expected: int
    oos_coverage: float
    oos_missing: int
    oos_duplicates: int
    oos_off_grid: int
    oos_invalid_ohlc: int


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.flush()
    temporary.replace(path)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def symbols_for(timeframe: str) -> set[str]:
    suffix = f"_{timeframe}.csv"
    return {
        path.name[: -len(suffix)]
        for path in (DATA / timeframe).glob(f"*{suffix}")
    }


def csv_path(symbol: str, timeframe: str) -> Path:
    return DATA / timeframe / f"{symbol}_{timeframe}.csv"


def read_frame(path: Path, volume: bool = False) -> pd.DataFrame:
    columns = ["open_time", "open", "high", "low", "close", "close_time"]
    if volume:
        columns.append("quote_vol")
    frame = pd.read_csv(path, usecols=columns)
    for column in columns:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def interval_quality(
    frame: pd.DataFrame,
    symbol: str,
    timeframe: str,
    start_ms: int,
    split_ms: int,
    end_ms: int,
) -> Coverage:
    step = STEP_MS[timeframe]
    times = frame["open_time"].to_numpy(dtype=np.int64, na_value=-1)
    invalid_ohlc = (
        frame[["open", "high", "low", "close"]].isna().any(axis=1)
        | (frame[["open", "high", "low", "close"]] <= 0).any(axis=1)
        | (frame["high"] < frame[["open", "close"]].max(axis=1))
        | (frame["low"] > frame[["open", "close"]].min(axis=1))
        | (frame["high"] < frame["low"])
    ).to_numpy(bool)

    def segment(left: int, right: int) -> tuple[int, int, float, int, int, int, int]:
        mask = (times >= left) & (times < right)
        selected = times[mask]
        expected = int((right - left) // step)
        unique = int(np.unique(selected).size)
        rows = int(selected.size)
        duplicates = rows - unique
        off_grid = int(np.count_nonzero(selected % step))
        missing = max(0, expected - unique)
        coverage = unique / expected if expected else 0.0
        invalid = int(np.count_nonzero(invalid_ohlc[mask]))
        return rows, expected, coverage, missing, duplicates, off_grid, invalid

    dev = segment(start_ms, split_ms)
    oos = segment(split_ms, end_ms)
    return Coverage(
        symbol=symbol,
        timeframe=timeframe,
        rows_total=int(len(frame)),
        first_open_ms=int(times[0]),
        last_open_ms=int(times[-1]),
        development_rows=dev[0],
        development_expected=dev[1],
        development_coverage=dev[2],
        development_missing=dev[3],
        development_duplicates=dev[4],
        development_off_grid=dev[5],
        development_invalid_ohlc=dev[6],
        oos_rows=oos[0],
        oos_expected=oos[1],
        oos_coverage=oos[2],
        oos_missing=oos[3],
        oos_duplicates=oos[4],
        oos_off_grid=oos[5],
        oos_invalid_ohlc=oos[6],
    )


def build_configs() -> list[dict]:
    configs = []
    number = 0
    for trend_tf, entry_tf in TF_PAIRS:
        for trend_rule in TREND_RULES:
            for entry_rule in ENTRY_RULES:
                for risk_pct in RISK_PCTS:
                    number += 1
                    configs.append(
                        {
                            "config_id": f"C{number:04d}",
                            "trend_tf": trend_tf,
                            "entry_tf": entry_tf,
                            "trend_rule": trend_rule,
                            "entry_rule": entry_rule,
                            "stop_pct": risk_pct,
                            "target_pct": risk_pct,
                        }
                    )
    if len(configs) != 1000:
        raise AssertionError(f"expected 1000 configs, got {len(configs)}")
    return configs


def main() -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    common = set.intersection(*(symbols_for(timeframe) for timeframe in TIMEFRAMES))
    if len(common) < UNIVERSE_SIZE:
        raise RuntimeError(f"only {len(common)} four-timeframe symbols")

    fifteen_meta = []
    end_candidates = []
    cached_15m: dict[str, pd.DataFrame] = {}
    for index, symbol in enumerate(sorted(common), start=1):
        frame = read_frame(csv_path(symbol, "15m"), volume=True)
        if frame.empty:
            continue
        frame = frame.sort_values("open_time", kind="stable").reset_index(drop=True)
        cached_15m[symbol] = frame
        end_exclusive = int(frame.iloc[-1]["open_time"]) + STEP_MS["15m"]
        end_candidates.append(end_exclusive)
        fifteen_meta.append(
            {
                "symbol": symbol,
                "first_open_ms": int(frame.iloc[0]["open_time"]),
                "end_exclusive_ms": end_exclusive,
                "rows": int(len(frame)),
            }
        )
        if index % 100 == 0:
            print(f"[audit] scanned 15m {index}/{len(common)}", flush=True)

    end_counts = Counter(end_candidates)
    study_end_ms = max(end_counts, key=lambda value: (end_counts[value], value))
    study_start_ms = study_end_ms - STUDY_DAYS * 86_400_000
    split_ms = study_start_ms + DEVELOPMENT_DAYS * 86_400_000

    ranked = []
    for symbol, frame in cached_15m.items():
        mask = (frame["open_time"] >= study_start_ms) & (frame["open_time"] < split_ms)
        dev = frame.loc[mask]
        expected = DEVELOPMENT_DAYS * 24 * 4
        unique = int(dev["open_time"].nunique())
        coverage = unique / expected
        quote_volume = float(dev["quote_vol"].fillna(0).sum())
        ranked.append(
            {
                "symbol": symbol,
                "development_15m_rows": int(len(dev)),
                "development_15m_coverage": coverage,
                "development_quote_volume": quote_volume,
            }
        )
    ranked.sort(key=lambda item: (-item["development_quote_volume"], item["symbol"]))

    selected = []
    all_coverage: list[Coverage] = []
    rejected = []
    for rank, item in enumerate(ranked, start=1):
        if len(selected) >= UNIVERSE_SIZE:
            break
        symbol = item["symbol"]
        symbol_coverage = []
        reasons = []
        for timeframe in TIMEFRAMES:
            frame = (
                cached_15m[symbol]
                if timeframe == "15m"
                else read_frame(csv_path(symbol, timeframe))
            )
            frame = frame.sort_values("open_time", kind="stable").reset_index(drop=True)
            quality = interval_quality(
                frame, symbol, timeframe, study_start_ms, split_ms, study_end_ms
            )
            symbol_coverage.append(quality)
            if quality.development_coverage < MIN_DEVELOPMENT_COVERAGE:
                reasons.append(
                    f"{timeframe}_development_coverage={quality.development_coverage:.6f}"
                )
            if quality.development_duplicates:
                reasons.append(f"{timeframe}_duplicates={quality.development_duplicates}")
            if quality.development_off_grid:
                reasons.append(f"{timeframe}_off_grid={quality.development_off_grid}")
            if quality.development_invalid_ohlc:
                reasons.append(f"{timeframe}_invalid_ohlc={quality.development_invalid_ohlc}")
        if reasons:
            rejected.append({**item, "volume_rank": rank, "reasons": reasons})
            continue
        all_coverage.extend(symbol_coverage)
        selected.append(
            {
                **item,
                "volume_rank": rank,
                "universe_rank": len(selected) + 1,
            }
        )
        print(
            f"[audit] selected {len(selected):03d}/100 rank={rank:03d} {symbol}",
            flush=True,
        )

    if len(selected) != UNIVERSE_SIZE:
        raise RuntimeError(f"only selected {len(selected)} qualifying symbols")

    coverage_path = RESULTS / "data_coverage.csv"
    pd.DataFrame(asdict(item) for item in all_coverage).to_csv(
        coverage_path, index=False, encoding="utf-8"
    )
    universe_path = RESULTS / "universe.csv"
    pd.DataFrame(selected).to_csv(universe_path, index=False, encoding="utf-8")
    rejected_path = RESULTS / "universe_rejections.json"
    atomic_json(rejected_path, rejected)

    configs = build_configs()
    config_path = RESULTS / "configs.csv"
    pd.DataFrame(configs).to_csv(config_path, index=False, encoding="utf-8")

    artifacts = []
    for symbol in (item["symbol"] for item in selected):
        for timeframe in TIMEFRAMES:
            path = csv_path(symbol, timeframe)
            stat = path.stat()
            artifacts.append(
                {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "path": str(path.resolve()),
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "sha256": sha256(path),
                }
            )
    artifact_path = RESULTS / "source_artifacts.csv"
    pd.DataFrame(artifacts).to_csv(artifact_path, index=False, encoding="utf-8")

    screening_indices = np.linspace(0, UNIVERSE_SIZE - 1, 20, dtype=int).tolist()
    screening_symbols = [selected[index]["symbol"] for index in screening_indices]
    audit = {
        "version": "ema_mtf_systematic_data_audit_1",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": "PASS",
        "common_symbols": len(common),
        "universe_size": len(selected),
        "study_start_ms": study_start_ms,
        "development_end_exclusive_ms": split_ms,
        "oos_start_inclusive_ms": split_ms,
        "study_end_exclusive_ms": study_end_ms,
        "study_start_utc": pd.to_datetime(study_start_ms, unit="ms", utc=True).isoformat(),
        "split_utc": pd.to_datetime(split_ms, unit="ms", utc=True).isoformat(),
        "study_end_utc": pd.to_datetime(study_end_ms, unit="ms", utc=True).isoformat(),
        "study_end_mode_count": end_counts[study_end_ms],
        "minimum_development_coverage": MIN_DEVELOPMENT_COVERAGE,
        "universe_selection": "top development-half 15m quote volume after four-timeframe development quality gate",
        "screening_symbols": screening_symbols,
        "source_artifacts_sha256": sha256(artifact_path),
        "universe_sha256": sha256(universe_path),
        "configs_sha256": sha256(config_path),
        "protocol_sha256": sha256(HERE / "PROTOCOL.md"),
        "data_quality": {
            "development_missing_rows": int(
                sum(item.development_missing for item in all_coverage)
            ),
            "oos_missing_rows_observed_but_not_used_for_selection": int(
                sum(item.oos_missing for item in all_coverage)
            ),
            "development_invalid_ohlc": int(
                sum(item.development_invalid_ohlc for item in all_coverage)
            ),
            "oos_invalid_ohlc_observed_but_not_used_for_selection": int(
                sum(item.oos_invalid_ohlc for item in all_coverage)
            ),
        },
        "costs": {
            "taker_fee_bps_per_side": 5.0,
            "slippage_bps_per_side": 1.0,
        },
        "execution": {
            "ema_warmup_bars_each_timeframe": 600,
            "maximum_holding_minutes": 1440,
            "same_bar_both_hit": "stop_first",
            "maximum_positions_per_symbol": 1,
        },
        "random_seed": SEED,
    }
    audit_path = RESULTS / "data_audit.json"
    atomic_json(audit_path, audit)
    print(json.dumps(audit, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
