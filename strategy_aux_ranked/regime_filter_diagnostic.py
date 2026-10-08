#!/usr/bin/env python3
"""Causal diagnostics for public sideways/noise filters.

The implementation follows the public three-line-break description supplied by
the user and compares it with common regime/noise measures: Choppiness Index,
Kaufman Efficiency Ratio, ADX/DMI direction, and a causal activity floor.

This file only measures conditional event quality first.  It does not select
trades, and it does not use any future label to build a filter.  A filter is
promoted to a strategy only after this screen and a separate timestamp-level
OOS backtest.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
DATA = ROOT / "kline_rolling_round5_day1"
EVENTS_PATH = ROOT / "strategy_ranked_research" / "results" / "candidate_events.csv"
LABELS_PATH = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
AUDIT_PATH = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
OUT = HERE / "results_regime_filters"
N_LINE_BREAK = 3
CHOP_LENGTH = 14
ER_LENGTH = 20
ADX_LENGTH = 14


def true_range(frame: pd.DataFrame) -> np.ndarray:
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    close = frame.close.to_numpy(float)
    previous = np.roll(close, 1)
    previous[0] = close[0]
    return np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))


def three_line_break(close: np.ndarray, n: int = 3) -> tuple[np.ndarray, np.ndarray]:
    """Return causal direction and reversal flag for every completed close."""
    direction = np.zeros(len(close), dtype=np.int8)
    reversal = np.zeros(len(close), dtype=np.int8)
    if len(close) < 2:
        return direction, reversal
    lines: list[tuple[float, float, int]] = []
    anchor = float(close[0])
    for i in range(1, len(close)):
        price = float(close[i])
        previous_direction = lines[-1][2] if lines else 0
        if not lines:
            if price == anchor:
                continue
            new_direction = 1 if price > anchor else -1
            lines.append((anchor, price, new_direction))
        else:
            last_start, last_end, last_direction = lines[-1]
            recent = lines[-n:]
            recent_high = max(max(start, end) for start, end, _ in recent)
            recent_low = min(min(start, end) for start, end, _ in recent)
            new_direction = 0
            if last_direction == 1:
                if price > last_end:
                    new_direction = 1
                elif price < recent_low:
                    new_direction = -1
            else:
                if price < last_end:
                    new_direction = -1
                elif price > recent_high:
                    new_direction = 1
            if new_direction:
                lines.append((last_end, price, new_direction))
        if lines:
            direction[i] = lines[-1][2]
            reversal[i] = int(previous_direction != 0 and direction[i] != previous_direction)
            if direction[i] != 0:
                anchor = price
    # A non-event close carries the last confirmed line direction forward.
    last = 0
    for i in range(len(direction)):
        if direction[i] == 0:
            direction[i] = last
        else:
            last = int(direction[i])
    return direction, reversal


def regime_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Compute all filters from the current and preceding higher-TF bars."""
    frame = frame.sort_values("close_time").reset_index(drop=True)
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    close = frame.close.to_numpy(float)
    tr = true_range(frame)
    tr_series = pd.Series(tr)
    alpha = 1.0 / ADX_LENGTH
    atr = tr_series.ewm(alpha=alpha, adjust=False, min_periods=ADX_LENGTH).mean().to_numpy()
    atr_pct = np.divide(atr, close, out=np.full(len(close), np.nan), where=close > 0)

    # Wilder-style directional movement and ADX/DMI.
    up = np.diff(high, prepend=high[0])
    down = -np.diff(low, prepend=low[0])
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr_smooth = tr_series.ewm(alpha=alpha, adjust=False, min_periods=ADX_LENGTH).mean()
    plus_smooth = pd.Series(plus_dm).ewm(alpha=alpha, adjust=False, min_periods=ADX_LENGTH).mean()
    minus_smooth = pd.Series(minus_dm).ewm(alpha=alpha, adjust=False, min_periods=ADX_LENGTH).mean()
    plus_di = 100.0 * plus_smooth / tr_smooth.replace(0.0, np.nan)
    minus_di = 100.0 * minus_smooth / tr_smooth.replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    adx = dx.ewm(alpha=alpha, adjust=False, min_periods=ADX_LENGTH).mean()

    # Choppiness: high values represent sideways/range-like motion.
    chop_tr = tr_series.rolling(CHOP_LENGTH, min_periods=CHOP_LENGTH).sum()
    range_high = pd.Series(high).rolling(CHOP_LENGTH, min_periods=CHOP_LENGTH).max()
    range_low = pd.Series(low).rolling(CHOP_LENGTH, min_periods=CHOP_LENGTH).min()
    range_width = (range_high - range_low).replace(0.0, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        chop = 100.0 * np.log10(chop_tr / range_width) / np.log10(CHOP_LENGTH)

    # Signed Kaufman ER: magnitude measures directional efficiency and sign
    # gives the direction.  The denominator is the total absolute path.
    close_series = pd.Series(close)
    path = close_series.diff().abs().rolling(ER_LENGTH, min_periods=ER_LENGTH).sum()
    er = (close_series - close_series.shift(ER_LENGTH)) / path.replace(0.0, np.nan)

    # Causal activity floor: thresholds use only earlier bars of this symbol.
    previous_atr_q20 = pd.Series(atr_pct).shift(1).rolling(96, min_periods=48).quantile(0.20)
    volume = frame.quote_vol.astype(float)
    previous_volume_median = volume.shift(1).rolling(96, min_periods=48).median()
    active = (pd.Series(atr_pct) >= previous_atr_q20) & (volume >= previous_volume_median)

    tlb_direction, tlb_reversal = three_line_break(close, N_LINE_BREAK)
    return pd.DataFrame(
        {
            "regime_close_time": frame.close_time.to_numpy(np.int64),
            "tlb3_direction": tlb_direction,
            "tlb3_reversal": tlb_reversal,
            "chop14": chop.to_numpy(float),
            "er20": er.to_numpy(float),
            "adx14": adx.to_numpy(float),
            "plus_di14": plus_di.to_numpy(float),
            "minus_di14": minus_di.to_numpy(float),
            "atr_pct15": np.asarray(atr_pct, dtype=float),
            "active15": active.to_numpy(bool),
        }
    )


def attach_filters(events: pd.DataFrame) -> pd.DataFrame:
    output_parts: list[pd.DataFrame] = []
    for symbol, group in events.groupby("symbol", sort=False):
        group = group.copy()
        entry = pd.read_csv(DATA / "3m" / f"{symbol}_3m.csv", usecols=["close_time"])
        trend = pd.read_csv(
            DATA / "15m" / f"{symbol}_15m.csv",
            usecols=["high", "low", "close", "quote_vol", "close_time"],
        )
        index = group.idx.to_numpy(np.int64)
        if (index < 0).any() or (index >= len(entry)).any():
            raise ValueError(f"{symbol}: candidate idx outside 3m bars")
        group["current_close_time"] = entry.close_time.to_numpy(np.int64)[index]
        regime = regime_frame(trend)
        group = pd.merge_asof(
            group.sort_values("current_close_time"),
            regime.sort_values("regime_close_time"),
            left_on="current_close_time",
            right_on="regime_close_time",
            direction="backward",
        )
        side = group.side.to_numpy(np.int8)
        group["pass_tlb3"] = side * group.tlb3_direction.to_numpy(np.int8) > 0
        group["pass_chop14"] = group.chop14.to_numpy(float) < 61.8
        group["pass_er20"] = side * group.er20.to_numpy(float) >= 0.20
        group["pass_adx14"] = (group.adx14.to_numpy(float) >= 25.0) & (
            side * (group.plus_di14.to_numpy(float) - group.minus_di14.to_numpy(float)) > 0
        )
        group["pass_active15"] = group.active15.fillna(False).to_numpy(bool)
        group["pass_tlb_chop"] = group.pass_tlb3 & group.pass_chop14
        group["pass_tlb_er"] = group.pass_tlb3 & group.pass_er20
        group["pass_tlb_chop_er"] = group.pass_tlb3 & group.pass_chop14 & group.pass_er20
        group["pass_tlb_chop_er_adx"] = group.pass_tlb_chop_er & group.pass_adx14
        group["pass_tlb_chop_er_active"] = group.pass_tlb_chop_er & group.pass_active15
        output_parts.append(group)
    return pd.concat(output_parts, ignore_index=True).sort_values("signal_time").reset_index(drop=True)


def summarize(events: pd.DataFrame, labels: np.ndarray, audit: dict[str, object]) -> pd.DataFrame:
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    end_ms = int(audit["study_end_exclusive_ms"])
    filter_columns = [
        "pass_all", "pass_tlb3", "pass_chop14", "pass_er20", "pass_adx14", "pass_active15",
        "pass_tlb_chop", "pass_tlb_er", "pass_tlb_chop_er", "pass_tlb_chop_er_adx", "pass_tlb_chop_er_active",
    ]
    events = events.copy()
    events["pass_all"] = True
    # Original label arrays are aligned with candidate_events order.  Keep that
    # row id through symbol-wise merges to prevent accidental label drift.
    rows: list[dict[str, object]] = []
    for split, left, right in (("development", start_ms, dev_end), ("frozen_oos", dev_end, end_ms)):
        window = events[(events.signal_time >= left) & (events.signal_time < right)]
        for name in filter_columns:
            selected = window[window[name].to_numpy(bool)]
            idx = selected.original_event_row.to_numpy(np.int64)
            if len(idx) == 0:
                continue
            days = pd.to_datetime(selected.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
            daily = selected.assign(_day=days).groupby("_day").size()
            for config_index in range(labels.shape[1]):
                values = labels[idx, config_index]
                rows.append(
                    {
                        "split": split,
                        "filter": name,
                        "config_index": config_index,
                        "events": len(idx),
                        "pass_rate_pct": 100.0 * len(idx) / len(window),
                        "events_per_day_mean": float(daily.mean()) if len(daily) else 0.0,
                        "events_per_day_min": int(daily.min()) if len(daily) else 0,
                        "win_rate_pct": 100.0 * float((values > 0).mean()),
                        "mean_net_return_pct": 100.0 * float(values.mean()),
                        "net_sum_pct": 100.0 * float(values.sum()),
                    }
                )
    return pd.DataFrame(rows)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    source = pd.read_csv(EVENTS_PATH)
    source["original_event_row"] = np.arange(len(source), dtype=np.int64)
    labels = np.load(LABELS_PATH)["labels"]
    events = attach_filters(source)
    events.to_csv(OUT / "events_with_filters.csv", index=False)
    metrics = summarize(events, labels, audit)
    metrics.to_csv(OUT / "filter_diagnostic.csv", index=False)
    report = {
        "status": "DIAGNOSTIC_ONLY",
        "filters": [c for c in events.columns if c.startswith("pass_")],
        "protocol": "higher-TF values are merged only after the higher bar close; all thresholds are fixed or trailing-causal",
        "three_line_break": "n=3, close-only, direction changes only after a close breaks the recent three-line extreme",
        "choppiness": "CHOP(14) < 61.8 means not classified as choppy",
        "efficiency_ratio": "signed ER(20) in the candidate direction >= 0.20",
        "adx": "ADX(14) >= 25 and DMI direction agrees with the candidate",
        "activity": "15m ATR percentage and quote volume are above trailing causal thresholds",
        "next_step": "Only filters with stable development and OOS conditional lift will enter timestamp-level strategy tests.",
    }
    (OUT / "README.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"events": len(events), "output": str(OUT)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
