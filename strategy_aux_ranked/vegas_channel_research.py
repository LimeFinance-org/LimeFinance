#!/usr/bin/env python3
"""Causal Vegas Tunnel features and conditional diagnostics.

Two interpretations are kept separate:

* ``vegas15``: the public 12/144/169 EMA tunnel applied directly to 15m bars;
* ``vegas1h``: the same 12/144/169 tunnel applied to completed 1h bars built
  from four completed 15m bars, matching the commonly published 1-hour form.

The feature at a 3m event is merged only when the corresponding higher-TF bar
has closed.  This script is a research artifact; it does not authorize orders.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
DATA = ROOT / "kline_rolling_round5_day1"
EVENTS = HERE / "results_regime_filters" / "events_with_filters.csv"
OUT = HERE / "results_vegas"
LABELS = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
STEP_MS = 180_000


def ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy(float)


def aggregate_1h(frame: pd.DataFrame) -> pd.DataFrame:
    work = frame.copy().sort_values("open_time")
    work["hour_open"] = (work.open_time.to_numpy(np.int64) // 3_600_000) * 3_600_000
    grouped = work.groupby("hour_open", sort=True)
    result = grouped.agg(
        open=("open", "first"), high=("high", "max"), low=("low", "min"),
        close=("close", "last"), quote_vol=("quote_vol", "sum"), close_time=("close_time", "max"),
    ).reset_index(names="open_time")
    return result


def tunnel(frame: pd.DataFrame, prefix: str) -> pd.DataFrame:
    work = frame.sort_values("close_time").reset_index(drop=True)
    close = work.close.to_numpy(float)
    e12, e144, e169 = (ema(close, n) for n in (12, 144, 169))
    upper = np.maximum(e144, e169)
    lower = np.minimum(e144, e169)
    valid = np.arange(len(work)) >= 168
    long_clean = valid & (close > upper) & (e12 > upper) & (e144 > e169)
    short_clean = valid & (close < lower) & (e12 < lower) & (e144 < e169)
    state = np.where(long_clean, 1, np.where(short_clean, -1, 0)).astype(np.int8)
    width = np.abs(e144 - e169)
    close_safe = np.maximum(np.abs(close), 1e-12)
    prior_upper = np.roll(upper, 1)
    prior_lower = np.roll(lower, 1)
    prior_close = np.roll(close, 1)
    prior_upper[0] = prior_lower[0] = prior_close[0] = np.nan
    break_up = valid & (prior_close <= prior_upper) & (close > upper)
    break_down = valid & (prior_close >= prior_lower) & (close < lower)
    return pd.DataFrame(
        {
            f"{prefix}_close_time": work.close_time.to_numpy(np.int64),
            f"{prefix}_state": state,
            f"{prefix}_break": np.where(break_up, 1, np.where(break_down, -1, 0)).astype(np.int8),
            f"{prefix}_width_pct": width / close_safe,
            f"{prefix}_price_pos": (close - (upper + lower) / 2.0) / np.maximum(width, close_safe * 1e-5),
            f"{prefix}_ema12_gap": (close - e12) / close_safe,
            f"{prefix}_ema144_gap": (close - e144) / close_safe,
            f"{prefix}_ema169_gap": (close - e169) / close_safe,
            f"{prefix}_slope144": (e144 - np.roll(e144, 4)) / close_safe,
        }
    )


def attach(events: pd.DataFrame) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    for symbol, group in events.groupby("symbol", sort=False):
        group = group.copy()
        bars3 = pd.read_csv(DATA / "3m" / f"{symbol}_3m.csv", usecols=["close_time"])
        bars15 = pd.read_csv(
            DATA / "15m" / f"{symbol}_15m.csv",
            usecols=["open_time", "open", "high", "low", "close", "quote_vol", "close_time"],
        )
        idx = group.idx.to_numpy(np.int64)
        group["current_close_time"] = bars3.close_time.to_numpy(np.int64)[idx]
        f15 = tunnel(bars15, "vegas15")
        f1h = tunnel(aggregate_1h(bars15), "vegas1h")
        group = pd.merge_asof(
            group.sort_values("current_close_time"), f15.sort_values("vegas15_close_time"),
            left_on="current_close_time", right_on="vegas15_close_time", direction="backward",
        )
        group = pd.merge_asof(
            group.sort_values("current_close_time"), f1h.sort_values("vegas1h_close_time"),
            left_on="current_close_time", right_on="vegas1h_close_time", direction="backward",
        )
        side = group.side.to_numpy(np.int8)
        s15 = group.vegas15_state.fillna(0).to_numpy(np.int8)
        s1h = group.vegas1h_state.fillna(0).to_numpy(np.int8)
        group["vegas_agreement_state"] = np.where(s15 == s1h, s15, 0).astype(np.int8)
        group["pass_vegas15"] = side * s15 > 0
        group["pass_vegas1h"] = side * s1h > 0
        group["pass_vegas_agreement"] = side * group.vegas_agreement_state.to_numpy(np.int8) > 0
        group["pass_vegas_break15"] = side * group.vegas15_break.fillna(0).to_numpy(np.int8) > 0
        parts.append(group)
    return pd.concat(parts, ignore_index=True).sort_values("signal_time").reset_index(drop=True)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    events = attach(pd.read_csv(EVENTS))
    events.to_csv(OUT / "events_with_vegas.csv", index=False)
    cache = np.load(LABELS)
    labels = cache["labels"]
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    filters = [c for c in events.columns if c.startswith("pass_vegas")]
    events["pass_vegas_all"] = True
    rows: list[dict[str, object]] = []
    for split, left, right in (("development", start_ms, dev_end), ("frozen_oos", dev_end, study_end)):
        window = events[(events.signal_time >= left) & (events.signal_time < right)]
        for filter_name in ["pass_vegas_all"] + filters:
            selected = window[window[filter_name].astype(bool)]
            idx = selected.original_event_row.to_numpy(np.int64)
            if len(idx) == 0:
                continue
            days = pd.to_datetime(selected.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
            daily = selected.assign(_day=days).groupby("_day").size()
            for config_index in (6, 7, 9, 10, 12, 13, 14):
                values = labels[idx, config_index]
                rows.append(
                    {
                        "split": split, "filter": filter_name, "config_index": config_index,
                        "events": len(idx), "pass_rate_pct": 100.0 * len(idx) / len(window),
                        "events_per_day_mean": float(daily.mean()), "events_per_day_min": int(daily.min()),
                        "win_rate_pct": 100.0 * float((values > 0).mean()),
                        "mean_net_return_pct": 100.0 * float(values.mean()),
                        "net_sum_pct": 100.0 * float(values.sum()),
                    }
                )
    pd.DataFrame(rows).to_csv(OUT / "vegas_diagnostic.csv", index=False)
    report = {
        "status": "DIAGNOSTIC_ONLY",
        "definitions": {
            "vegas15": "EMA 12/144/169 on completed 15m bars",
            "vegas1h": "EMA 12/144/169 on completed 1h bars aggregated from four 15m bars",
            "clean_state": "close and EMA12 above both tunnel EMAs with EMA144>EMA169, or the exact bearish inverse",
        },
        "filters": filters,
        "execution": "candidate features are known at current completed bar; labels use next 3m open and existing costs",
        "next_step": "Only a stable feature/gate lift across development and frozen OOS may be used in a strategy candidate.",
    }
    (OUT / "README.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"events": len(events), "output": str(OUT)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
