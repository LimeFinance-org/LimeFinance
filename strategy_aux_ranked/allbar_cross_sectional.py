#!/usr/bin/env python3
"""Causal cross-sectional rotation from every completed 15m decision point."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
DATA = ROOT / "kline_rolling_round5_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
RESULTS = HERE / "results_allbar"
RESULTS.mkdir(parents=True, exist_ok=True)
EVENT_CACHE = RESULTS / "events.csv"
LABEL_CACHE = RESULTS / "labels.npz"
STEP = 180_000
CONFIGS_TO_TEST = (0, 1, 3, 4, 6, 7, 9, 10, 12, 13)
MAX_AT_TIMES = (4, 8, 16, 32)
RAW_PER_DAYS = (500, 1000, 2000, 4000, 8000)

FORMULAS = {
    "trend": (1.0, 0.35, 0.25, 0.20),
    "momentum": (0.55, 1.0, 0.65, 0.20),
    "balanced": (0.85, 0.75, 0.50, 0.25),
    "fast_entry": (0.65, 0.35, 0.85, 0.35),
}


def ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy()


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev = np.roll(close, 1)
    prev[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    return pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy()


def build_events(symbols: list[str], start_ms: int, end_ms: int) -> tuple[pd.DataFrame, dict[str, base.SymbolData]]:
    records: list[pd.DataFrame] = []
    data: dict[str, base.SymbolData] = {}
    for n, symbol in enumerate(symbols, start=1):
        entry = pd.read_csv(DATA / "3m" / f"{symbol}_3m.csv", usecols=["open_time", "close_time", "open", "high", "low", "close"])
        trend = pd.read_csv(DATA / "15m" / f"{symbol}_15m.csv", usecols=["close_time", "open", "high", "low", "close"])
        entry = entry.sort_values("open_time").reset_index(drop=True)
        trend = trend.sort_values("close_time").reset_index(drop=True)
        close = entry.close.to_numpy(float)
        high = entry.high.to_numpy(float)
        low = entry.low.to_numpy(float)
        e34, e60, e80, e200 = (ema(close, n) for n in (34, 60, 80, 200))
        atr3 = atr(high, low, close)
        safe = np.where(atr3 > 0, atr3, np.maximum(close * 1e-6, 1e-12))
        stack3 = (np.sign(e34 - e60) + np.sign(e60 - e80) + np.sign(e80 - e200)) / 3.0
        slope3 = np.zeros(len(close))
        slope3[5:] = (e34[5:] - e34[:-5]) / safe[5:]
        ret20 = np.zeros(len(close)); ret80 = np.zeros(len(close))
        ret20[20:] = np.log(close[20:] / close[:-20])
        ret80[80:] = np.log(close[80:] / close[:-80])
        # Higher-timeframe trend is calculated from only completed 15m bars.
        tc = trend.close.to_numpy(float)
        th = trend.high.to_numpy(float)
        tl = trend.low.to_numpy(float)
        te34, te60, te80, te200 = (ema(tc, n) for n in (34, 60, 80, 200))
        tatr = atr(th, tl, tc)
        tsafe = np.where(tatr > 0, tatr, np.maximum(tc * 1e-6, 1e-12))
        tstack = np.where((tc > te34) & (te34 > te60) & (te60 > te80) & (te80 > te200), 1.0, 0.0)
        tstack = np.where((tc < te34) & (te34 < te60) & (te60 < te80) & (te80 < te200), -1.0, tstack)
        tslope = np.zeros(len(tc)); tslope[5:] = (te34[5:] - te34[:-5]) / tsafe[5:]
        slope80 = np.zeros(len(tc)); slope80[5:] = (te80[5:] - te80[:-5]) / tsafe[5:]
        trend_score = tstack + 0.5 * np.sign(tslope) + 0.5 * np.sign(slope80)
        trend_map = dict(zip(trend.close_time.astype("int64"), trend_score.astype(float)))
        current_trend = entry.close_time.astype("int64").map(trend_map).to_numpy(float)
        # Decision points are the 3m bars whose completed close equals a
        # completed 15m close.  They are available at the close timestamp.
        decision = np.isfinite(current_trend) & (entry.open_time.to_numpy("int64") + STEP - 1 >= start_ms)
        decision &= entry.open_time.to_numpy("int64") + STEP - 1 < end_ms
        decision &= np.arange(len(entry)) >= 300
        decision &= np.arange(len(entry)) + 1 < len(entry)
        rows: list[dict[str, object]] = []
        for i in np.flatnonzero(decision):
            for side in (-1, 1):
                align = side * current_trend[i]
                # Only trade in the completed higher-timeframe direction.
                if align < 0.5:
                    continue
                rows.append({
                    "symbol": symbol, "idx": int(i), "entry_idx": int(i + 1),
                    "signal_time": int(entry.open_time.iloc[i]), "side": side,
                    "trend_score": float(align), "stack3": float(side * stack3[i]),
                    "slope3": float(side * slope3[i]), "ret20": float(side * ret20[i]),
                    "ret80": float(side * ret80[i]), "atr_pct": float(atr3[i] / close[i]) if close[i] else 0.0,
                })
        if rows:
            records.append(pd.DataFrame(rows))
        data[symbol] = base.SymbolData(
            ts=entry.open_time.to_numpy("int64"), open=entry.open.to_numpy(float),
            high=entry.high.to_numpy(float), low=entry.low.to_numpy(float), close=close,
        )
        if n % 10 == 0 or n == len(symbols):
            print(f"built allbar {n}/{len(symbols)}", flush=True)
    return pd.concat(records, ignore_index=True), data


def score_events(frame: pd.DataFrame, formula: tuple[float, float, float, float]) -> np.ndarray:
    wtrend, wret20, wret80, wfast = formula
    return (
        wtrend * frame.trend_score.to_numpy(float)
        + wret20 * frame.ret20.to_numpy(float) / np.maximum(frame.atr_pct.to_numpy(float), 1e-6)
        + wret80 * frame.ret80.to_numpy(float) / np.maximum(frame.atr_pct.to_numpy(float), 1e-6)
        + wfast * frame.stack3.to_numpy(float)
    )


def select_time(frame: pd.DataFrame, scores: np.ndarray, labels: np.ndarray, exits: np.ndarray, start: int, end: int, threshold: float, max_at_time: int) -> dict[str, object]:
    signal_time = frame.signal_time.to_numpy("int64")
    entry_idx = frame.entry_idx.to_numpy("int64")
    symbol_code = frame.symbol_code.to_numpy("int64")
    candidate = np.flatnonzero((signal_time >= start) & (signal_time < end) & (scores >= threshold))
    if candidate.size == 0:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    # Numpy ordering preserves the live sequence while avoiding the very slow
    # pandas groupby/iterrows path.  Score ties are deterministic.
    order = np.lexsort((frame.side.to_numpy("int8")[candidate], symbol_code[candidate], -scores[candidate], signal_time[candidate]))
    accepted: list[int] = []
    next_free = np.full(int(symbol_code.max()) + 1, -1, dtype=np.int64)
    daily_count: dict[int, int] = {}
    day_ms = 86_400_000
    last_timestamp = -1
    timestamp_count = 0
    for position in order:
        idx = int(candidate[position])
        timestamp = int(signal_time[idx])
        if timestamp != last_timestamp:
            last_timestamp = timestamp
            timestamp_count = 0
        day = timestamp // day_ms
        if timestamp_count >= max_at_time or daily_count.get(day, 0) >= 50:
            continue
        symbol = int(symbol_code[idx])
        if entry_idx[idx] <= next_free[symbol]:
            continue
        accepted.append(idx)
        next_free[symbol] = int(exits[idx])
        daily_count[day] = daily_count.get(day, 0) + 1
        timestamp_count += 1
    picked = np.asarray(accepted, dtype=np.int64)
    first_day = start // day_ms
    last_day = (end - 1) // day_ms
    daily = np.fromiter((daily_count.get(day, 0) for day in range(first_day, last_day + 1)), dtype=float)
    wins = int((labels[picked] > 0).sum()) if picked.size else 0
    return {"trades": int(picked.size), "wins": wins, "win_rate_pct": float(100 * wins / picked.size) if picked.size else 0.0, "net_sum_pct": float(100 * labels[picked].sum()), "signals_per_day": float(daily.mean()), "signals_min_day": int(daily.min()), "signals_max_day": int(daily.max()), "daily_ge_50": int((daily >= 50).sum())}


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"]); dev_end = int(audit["development_end_exclusive_ms"]); end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    base.DATA = DATA
    if EVENT_CACHE.exists() and LABEL_CACHE.exists():
        events = pd.read_csv(EVENT_CACHE); data = None
        cache = np.load(LABEL_CACHE); labels, exits = cache["labels"], cache["exits"]
    else:
        events, data = build_events(symbols, start, end)
        events, labels, exits = base.label_all(events, data)
        events.to_csv(EVENT_CACHE, index=False); np.savez_compressed(LABEL_CACHE, labels=labels, exits=exits)
    events["symbol_code"] = pd.factorize(events.symbol, sort=True)[0]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    span = dev_end - start
    folds = [(start, start + span * 4 // 10, start + span * 5 // 10), (start, start + span * 5 // 10, start + span * 6 // 10), (start, start + span * 6 // 10, start + span * 7 // 10)]
    rows: list[dict[str, object]] = []
    for formula_name, formula in FORMULAS.items():
        scores = score_events(events, formula)
        for config_index in CONFIGS_TO_TEST:
            risk, hold = configs[config_index]
            purge = (hold + 1) * STEP
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge
                history = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)]
                h_scores = scores[history.index]
                days = max(1, pd.to_datetime(history.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d").nunique())
                for raw in RAW_PER_DAYS:
                    desired = min(len(h_scores), raw * days)
                    threshold = float(np.partition(h_scores, len(h_scores) - desired)[len(h_scores) - desired]) if desired else float("inf")
                    for max_at_time in MAX_AT_TIMES:
                        metric = select_time(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end, threshold, max_at_time)
                        rows.append({"formula": formula_name, "config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "raw_per_day": raw, "max_at_time": max_at_time, "fold": fold_index, **metric})
        print(f"finished allbar formula {formula_name}", flush=True)
    frame = pd.DataFrame(rows); frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["formula", "config_index", "risk_pct", "hold_3m_bars", "raw_per_day", "max_at_time"], as_index=False).agg(fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"), mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"))
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (summary.formula == selected.formula) & (summary.config_index == selected.config_index) & (summary.raw_per_day == selected.raw_per_day) & (summary.max_at_time == selected.max_at_time)
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    selected_formula = str(selected["formula"])
    selected_config = int(selected["config_index"])
    selected_risk, selected_hold = configs[selected_config]
    selected_scores = score_events(events, FORMULAS[selected_formula])
    selected_purge = (selected_hold + 1) * STEP
    history = events[(events.signal_time >= start) & (events.signal_time < dev_end - selected_purge)]
    history_days = max(1, pd.to_datetime(history.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d").nunique())
    selected_raw = int(selected["raw_per_day"])
    desired = min(len(history), selected_raw * history_days)
    threshold = float(np.partition(selected_scores[history.index], len(history) - desired)[len(history) - desired]) if desired else float("inf")
    frozen_oos = select_time(events, selected_scores, labels[:, selected_config], exits[:, selected_config], dev_end, end, threshold, int(selected["max_at_time"]))
    target_met = bool(frozen_oos.get("signals_min_day", 0) >= 50 and frozen_oos.get("win_rate_pct", 0.0) >= 70.0 and frozen_oos.get("net_sum_pct", 0.0) > 0.0)
    output = {"status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS", "target_met": target_met, "selected_formula": selected_formula, "selected_config_index": selected_config, "risk_pct": float(selected_risk * 100), "hold_3m_bars": int(selected_hold), "selected_raw_per_day": int(selected["raw_per_day"]), "max_at_time": int(selected["max_at_time"]), "candidate_events": int(len(events)), "selection_rule": "three purged chronological development folds only", "development_selected": selected.to_dict(), "frozen_oos": frozen_oos, "real_orders_allowed": False}
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
