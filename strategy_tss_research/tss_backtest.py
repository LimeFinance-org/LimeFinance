#!/usr/bin/env python3
"""Strict historical replay of the live EMA-TSS score, without reading OOS results.

The score is causal and is evaluated on a completed 1m bar.  An order is filled at
the next continuous 1m open, with the same linear fee/slippage conventions used by
the Go engine.  This is an independent replay used to decide whether the live TSS
idea is worth integrating into the larger portfolio engine.
"""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "kline_rolling_round5_day1"
UNIVERSE = ROOT / "strategy_systematic_v5" / "results" / "universe.csv"
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

STEP = 60_000
DEV_START = 1783257300000  # 2026-07-05 13:15 UTC
DEV_END = 1785849300000    # 2026-08-04 13:15 UTC
FEE_SIDE = 5.0 / 10_000.0
SLIP_SIDE = 1.0 / 10_000.0

THRESHOLDS = [55.0, 60.0, 65.0, 70.0, 75.0, 80.0, 85.0]
RISKS = [0.01, 0.03, 0.05, 0.10, 0.15]
HOLDS = [60, 180, 720]


@dataclass(frozen=True)
class Trade:
    side: int
    entry_time: int
    exit_time: int
    net: float
    reason: str


def ema(values: np.ndarray, length: int) -> np.ndarray:
    out = np.empty(len(values), dtype=float)
    if len(values) == 0:
        return out
    alpha = 2.0 / (length + 1)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def rma(values: np.ndarray, length: int) -> np.ndarray:
    out = np.full(len(values), np.nan, dtype=float)
    if len(values) < length:
        return out
    prev = float(np.mean(values[:length]))
    out[length - 1] = prev
    for i in range(length, len(values)):
        prev = (prev * (length - 1) + values[i]) / length
        out[i] = prev
    return out


def sma(values: np.ndarray, length: int) -> np.ndarray:
    out = np.full(len(values), np.nan, dtype=float)
    if len(values) >= length:
        out[length - 1:] = np.convolve(values, np.ones(length) / length, mode="valid")
    return out


def rsi(values: np.ndarray, length: int) -> np.ndarray:
    out = np.full(len(values), np.nan, dtype=float)
    if len(values) <= length:
        return out
    diff = np.diff(values)
    gain = np.where(diff > 0, diff, 0.0)
    loss = np.where(diff < 0, -diff, 0.0)
    avg_gain = float(np.mean(gain[:length]))
    avg_loss = float(np.mean(loss[:length]))
    out[length] = 100.0 if avg_loss == 0 and avg_gain > 0 else 50.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    for i in range(length + 1, len(values)):
        avg_gain = (avg_gain * (length - 1) + gain[i - 1]) / length
        avg_loss = (avg_loss * (length - 1) + loss[i - 1]) / length
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    previous = np.roll(close, 1)
    previous[0] = close[0]
    return np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))


def normalize_score(values: np.ndarray, deadzone: float, full: float) -> np.ndarray:
    magnitude = np.abs(values)
    out = np.zeros_like(values)
    middle = (magnitude > deadzone) & (magnitude < full)
    out[magnitude >= full] = np.sign(values[magnitude >= full])
    out[middle] = np.sign(values[middle]) * (magnitude[middle] - deadzone) / (full - deadzone)
    return out


def normalize_positive(values: np.ndarray, deadzone: float, full: float) -> np.ndarray:
    out = np.zeros_like(values)
    middle = (values > deadzone) & (values < full)
    out[values >= full] = 1.0
    out[middle] = (values[middle] - deadzone) / (full - deadzone)
    return out


def rolling_sum(values: np.ndarray, length: int) -> np.ndarray:
    cumulative = np.concatenate(([0.0], np.cumsum(values, dtype=float)))
    out = np.zeros(len(values), dtype=float)
    if len(values) >= length:
        out[length - 1:] = cumulative[length:] - cumulative[:-length]
    return out


def tss_features(open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray, volume: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return causal TSS score, bull-recent flag and bear-recent flag."""
    ema1, ema2, ema3, ema4 = (ema(close, n) for n in (34, 60, 80, 200))
    atr = rma(true_range(high, low, close), 14)
    vol_sma = sma(volume, 20)
    vol_ratio = np.divide(volume, vol_sma, out=np.ones(len(volume)), where=np.isfinite(vol_sma) & (vol_sma > 0))
    rsi_arr = rsi(close, 14)

    macd_line = ema(close, 12) - ema(close, 26)
    macd_signal = ema(macd_line, 9)
    macd_hist = macd_line - macd_signal
    atr_safe = np.where(np.isfinite(atr) & (atr != 0), atr, 1.0)
    macd_hist_norm = macd_hist / atr_safe
    atr_ratio_pct = np.divide(atr, close, out=np.zeros(len(close)), where=close != 0) * 100.0

    align12 = np.sign(ema1 - ema2)
    align23 = np.sign(ema2 - ema3)
    align34 = np.sign(ema3 - ema4)
    alignment_raw = align12 + align23 + align34
    alignment_score = alignment_raw / 3.0 * 20.0

    def slope_score(values: np.ndarray, lookback: int) -> np.ndarray:
        raw = np.zeros(len(values), dtype=float)
        raw[lookback:] = (values[lookback:] - values[:-lookback]) / atr_safe[lookback:]
        return normalize_score(raw, 0.05, 0.50)

    slope_weighted = (
        slope_score(ema1, 3) * 0.35
        + slope_score(ema2, 5) * 0.25
        + slope_score(ema3, 5) * 0.20
        + slope_score(ema4, 10) * 0.20
    )
    slope_component = slope_weighted * 20.0

    def distance_score(left: np.ndarray, right: np.ndarray) -> np.ndarray:
        return normalize_score((left - right) / atr_safe, 0.05, 0.30)

    distance_component = (
        distance_score(ema1, ema2) * 0.40
        + distance_score(ema2, ema3) * 0.30
        + distance_score(ema3, ema4) * 0.30
    ) * 20.0

    bull_align = (ema1 > ema2) & (ema2 > ema3) & (ema3 > ema4)
    bear_align = (ema1 < ema2) & (ema2 < ema3) & (ema3 < ema4)
    persistence_component = (rolling_sum(bull_align.astype(float), 10) - rolling_sum(bear_align.astype(float), 10)) / 10.0 * 15.0

    vol_score = normalize_positive(vol_ratio, 1.0, 1.5)
    candle_direction = np.sign(close - open_)
    trend_direction = np.sign(alignment_raw)
    volume_alignment = np.where(
        (trend_direction != 0) & (candle_direction == trend_direction),
        vol_score * trend_direction,
        np.where((trend_direction != 0) & (candle_direction == -trend_direction), -vol_score * 0.5 * trend_direction, 0.0),
    )
    volume_component = volume_alignment * 15.0

    rsi_signal = np.where(rsi_arr > 55, 1.0, np.where(rsi_arr < 45, -1.0, np.where(rsi_arr > 50, 0.3, np.where(rsi_arr < 50, -0.3, 0.0))))
    momentum_component = (rsi_signal * 0.6 + normalize_score(macd_hist_norm, 0.01, 0.15) * 0.4) * 5.0

    atr_environment = np.where(atr_ratio_pct >= 0.30, 1.0, np.where(atr_ratio_pct <= 0.10, -0.5, (atr_ratio_pct - 0.10) / 0.20))
    atr_component = np.where(trend_direction != 0, atr_environment * trend_direction, atr_environment * 0.3) * 5.0

    tss = np.clip(alignment_score + slope_component + distance_component + persistence_component + volume_component + momentum_component + atr_component, -100.0, 100.0)
    tss[~np.isfinite(tss)] = 0.0

    prior_bull_count = np.roll(rolling_sum(bull_align.astype(float), 9), 1)
    prior_bear_count = np.roll(rolling_sum(bear_align.astype(float), 9), 1)
    prior_bull_count[0] = prior_bear_count[0] = 0.0
    bull_recent = bull_align & (prior_bull_count < 9)
    bear_recent = bear_align & (prior_bear_count < 9)
    return tss, bull_recent, bear_recent


def simulate(ts: np.ndarray, open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray, long_signal: np.ndarray, short_signal: np.ndarray, sl: float, tp: float, hold_minutes: int, start_ms: int, end_ms: int) -> list[Trade]:
    first = int(np.searchsorted(ts, start_ms, side="left"))
    last_exclusive = int(np.searchsorted(ts, end_ms, side="left"))
    position = 0
    entry_time = 0
    entry_raw = entry_fill = stop = target = 0.0
    trades: list[Trade] = []

    def finish(exit_time: int, raw_exit: float, reason: str) -> None:
        nonlocal position, entry_time, entry_raw, entry_fill, stop, target
        exit_fill = raw_exit * (1.0 - SLIP_SIDE * position)
        execution = (exit_fill - entry_fill) / entry_fill * position
        fees = FEE_SIDE * (1.0 + exit_fill / entry_fill)
        net = execution - fees
        trades.append(Trade(position, entry_time, exit_time, net, reason))
        position = 0

    for i in range(first, last_exclusive):
        contiguous = i == 0 or ts[i] - ts[i - 1] == STEP
        closed_at_open = False
        if position and not contiguous:
            finish(int(ts[i - 1] + STEP - 1), float(close[i - 1]), "data_gap")
            continue
        if position:
            stop_at_open = (position == 1 and open_[i] <= stop) or (position == -1 and open_[i] >= stop)
            target_at_open = (position == 1 and open_[i] >= target) or (position == -1 and open_[i] <= target)
            if stop_at_open:
                finish(int(ts[i]), float(open_[i]), "stop")
                closed_at_open = True
            elif target_at_open:
                finish(int(ts[i]), float(target), "target")
                closed_at_open = True
        if position and ts[i] - entry_time >= hold_minutes * 60_000:
            finish(int(ts[i]), float(open_[i]), "timeout")
            closed_at_open = True
        if not position and not closed_at_open and contiguous and i > 0 and ts[i - 1] >= start_ms:
            long_entry = bool(long_signal[i - 1])
            short_entry = bool(short_signal[i - 1])
            if long_entry != short_entry:
                position = 1 if long_entry else -1
                entry_time = int(ts[i])
                entry_raw = float(open_[i])
                entry_fill = entry_raw * (1.0 + SLIP_SIDE * position)
                stop = entry_fill * (1.0 - sl * position)
                target = entry_fill * (1.0 + tp * position)
        if position:
            if position == 1:
                stop_hit, target_hit = low[i] <= stop, high[i] >= target
            else:
                stop_hit, target_hit = high[i] >= stop, low[i] <= target
            if stop_hit:
                raw_exit = stop
                if position == 1 and open_[i] < raw_exit:
                    raw_exit = float(open_[i])
                if position == -1 and open_[i] > raw_exit:
                    raw_exit = float(open_[i])
                finish(int(ts[i] + STEP - 1), raw_exit, "stop")
            elif target_hit:
                finish(int(ts[i] + STEP - 1), float(target), "target")
        if position and i == last_exclusive - 1:
            finish(int(ts[i] + STEP - 1), float(close[i]), "phase_end")
    return trades


def load_symbol(symbol: str) -> tuple[str, dict[str, np.ndarray]]:
    path = DATA / "1m" / f"{symbol}_1m.csv"
    frame = pd.read_csv(path, usecols=["open_time", "open", "high", "low", "close", "volume"])
    frame = frame.sort_values("open_time")
    ts = frame.open_time.to_numpy(dtype=np.int64)
    if len(ts) < 500 or np.any(np.diff(ts) != STEP):
        raise RuntimeError(f"{symbol}: invalid 1m continuity")
    arrays = {name: frame[name].to_numpy(dtype=float) for name in ("open", "high", "low", "close", "volume")}
    arrays["ts"] = ts
    return symbol, arrays


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> None:
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    if len(symbols) != 100:
        raise RuntimeError(f"expected 100 symbols, got {len(symbols)}")
    configs = [(threshold, sl, hold) for threshold in THRESHOLDS for sl in RISKS for hold in HOLDS]
    aggregate = {(threshold, sl, hold): [] for threshold, sl, hold in configs}

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(load_symbol, symbol): symbol for symbol in symbols}
        for index, future in enumerate(as_completed(futures), start=1):
            symbol, arrays = future.result()
            tss, bull_recent, bear_recent = tss_features(arrays["open"], arrays["high"], arrays["low"], arrays["close"], arrays["volume"])
            for threshold, sl, hold in configs:
                long_signal = (np.roll(tss, 1) < threshold) & (tss >= threshold) & bull_recent
                short_signal = (np.roll(tss, 1) > -threshold) & (tss <= -threshold) & bear_recent
                long_signal[0] = short_signal[0] = False
                trades = simulate(arrays["ts"], arrays["open"], arrays["high"], arrays["low"], arrays["close"], long_signal, short_signal, sl, sl, hold, DEV_START, DEV_END)
                aggregate[(threshold, sl, hold)].extend((symbol, trade) for trade in trades)
            if index % 10 == 0 or index == len(symbols):
                print(f"completed {index}/{len(symbols)}", flush=True)

    rows = []
    fold_ranges = [
        (DEV_START + 12 * 86_400_000, DEV_START + 18 * 86_400_000),
        (DEV_START + 18 * 86_400_000, DEV_START + 24 * 86_400_000),
        (DEV_START + 24 * 86_400_000, DEV_END),
    ]
    for (threshold, sl, hold), items in aggregate.items():
        trades = [trade for _, trade in items]
        wins = sum(trade.net > 0 for trade in trades)
        net = sum(trade.net for trade in trades) * 100.0
        row = {
            "threshold": threshold,
            "stop_target_pct": sl * 100.0,
            "hold_minutes": hold,
            "trades": len(trades),
            "wins": wins,
            "win_rate_pct": wins / len(trades) * 100.0 if trades else 0.0,
            "net_sum_pct": net,
            "signals_per_day": len(trades) / ((DEV_END - DEV_START) / 86_400_000),
            "fold1_trades": 0,
            "fold1_wins": 0,
            "fold1_net_pct": 0.0,
            "fold2_trades": 0,
            "fold2_wins": 0,
            "fold2_net_pct": 0.0,
            "fold3_trades": 0,
            "fold3_wins": 0,
            "fold3_net_pct": 0.0,
        }
        for fold_index, (fold_start, fold_end) in enumerate(fold_ranges, start=1):
            fold_trades = [trade for trade in trades if fold_start <= trade.entry_time < fold_end]
            row[f"fold{fold_index}_trades"] = len(fold_trades)
            row[f"fold{fold_index}_wins"] = sum(trade.net > 0 for trade in fold_trades)
            row[f"fold{fold_index}_net_pct"] = sum(trade.net for trade in fold_trades) * 100.0
        rows.append(row)
    summary = pd.DataFrame(rows).sort_values(["win_rate_pct", "net_sum_pct"], ascending=False)
    summary.to_csv(RESULTS / "tss_dev_summary.csv", index=False)
    report = {
        "status": "PASS",
        "symbols": len(symbols),
        "development_start_ms": DEV_START,
        "development_end_ms": DEV_END,
        "thresholds": THRESHOLDS,
        "risks": RISKS,
        "holds": HOLDS,
        "config_count": len(configs),
        "universe_sha256": sha256(UNIVERSE),
        "data_root": str(DATA),
        "result": str(RESULTS / "tss_dev_summary.csv"),
    }
    (RESULTS / "tss_protocol.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
