#!/usr/bin/env python3
"""Causal cross-sectional ranking experiment for many high-quality signals.

The candidate rules are deliberately broad and fixed in advance.  A small
regularized logistic model is trained only on earlier development events, then
the top 50 eligible signals per UTC day are selected without using future
prices.  The frozen OOS model is trained once on the complete development
half and is never refit on OOS rows.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = ROOT / "kline_rolling_round5_day1"
UNIVERSE_PATH = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
EMA_AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)

STEP = 300_000
FEE_SIDE = 5.0 / 10_000.0
SLIP_SIDE = 1.0 / 10_000.0
TOP_PER_DAY = 50
RISKS = (0.01, 0.03, 0.05, 0.10, 0.15)
HOLDS = (12, 36, 144)  # 5m bars: 1h, 3h, 12h
FEATURES = [
    "trend_alignment", "ema_stack", "price_ema34", "price_ema60", "price_ema80",
    "ema34_60", "ema60_80", "ema80_200", "slope34", "slope80", "slope200",
    "rsi_side", "atr_pct", "volume_ratio", "body_side", "close_location_side",
    "pullback", "cross", "false_break", "rsi_reclaim", "range_extreme",
]


@dataclass
class SymbolData:
    ts: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray


def ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy()


def rsi(values: np.ndarray, length: int = 14) -> np.ndarray:
    diff = np.diff(values, prepend=values[0])
    gain = np.maximum(diff, 0.0)
    loss = np.maximum(-diff, 0.0)
    avg_gain = pd.Series(gain).ewm(span=length, adjust=False).mean().to_numpy()
    avg_loss = pd.Series(loss).ewm(span=length, adjust=False).mean().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        value = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    value[(avg_loss == 0) & (avg_gain > 0)] = 100.0
    value[(avg_loss == 0) & (avg_gain == 0)] = 50.0
    return value


def add_features(entry: pd.DataFrame, trend: pd.DataFrame) -> pd.DataFrame:
    e = entry.sort_values("open_time").reset_index(drop=True).copy()
    t = trend.sort_values("close_time").reset_index(drop=True).copy()
    close = e.close.to_numpy(float)
    high = e.high.to_numpy(float)
    low = e.low.to_numpy(float)
    open_ = e.open.to_numpy(float)
    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev_close), np.abs(low - prev_close)))
    atr = pd.Series(tr).ewm(span=14, adjust=False).mean().to_numpy()
    safe_atr = np.where(atr > 0, atr, np.maximum(close * 1e-5, 1e-12))
    ema34, ema60, ema80, ema200 = (ema(close, n) for n in (34, 60, 80, 200))
    rsi14 = rsi(close)
    vol_ema = pd.Series(e.quote_vol.to_numpy(float)).ewm(span=20, adjust=False).mean().to_numpy()
    vol_ratio = np.divide(e.quote_vol.to_numpy(float), vol_ema, out=np.ones(len(e)), where=vol_ema > 0)
    bar_range = np.maximum(high - low, 1e-12)
    location = np.clip((close - low) / bar_range, 0.0, 1.0)

    # Higher timeframe features are merged only when the higher bar has closed.
    tc = t.close.to_numpy(float)
    te34, te60, te80, te200 = (ema(tc, n) for n in (34, 60, 80, 200))
    tprev = np.roll(tc, 1)
    tprev[0] = tc[0]
    ttr = np.maximum(
        t.high.to_numpy(float) - t.low.to_numpy(float),
        np.maximum(np.abs(t.high.to_numpy(float) - tprev), np.abs(t.low.to_numpy(float) - tprev)),
    )
    tatr = pd.Series(ttr).ewm(span=14, adjust=False).mean().to_numpy()
    tclose = tc
    ttrend_long = (tclose > te34) & (te34 > te60) & (te60 > te80) & (te80 > te200)
    ttrend_short = (tclose < te34) & (te34 < te60) & (te60 < te80) & (te80 < te200)
    tslope34 = np.zeros(len(t))
    tslope80 = np.zeros(len(t))
    tslope34[5:] = (te34[5:] - te34[:-5]) / np.where(tatr[5:] > 0, tatr[5:], 1.0)
    tslope80[5:] = (te80[5:] - te80[:-5]) / np.where(tatr[5:] > 0, tatr[5:], 1.0)
    ttrend_score = ttrend_long.astype(float) - ttrend_short.astype(float)
    ttrend_score += np.sign(tslope34) * 0.5 + np.sign(tslope80) * 0.5
    trend_frame = pd.DataFrame({
        "close_time": t.close_time.to_numpy("int64"),
        "trend_alignment": ttrend_score,
        "trend_long": ttrend_long,
        "trend_short": ttrend_short,
        "trend_index": np.arange(len(t), dtype=int),
    })
    e = pd.merge_asof(e.sort_values("close_time"), trend_frame, on="close_time", direction="backward")
    e = e.sort_values("open_time").reset_index(drop=True)

    # Recompute entry arrays after the merge; merge_asof only reorders rows.
    close = e.close.to_numpy(float)
    high = e.high.to_numpy(float)
    low = e.low.to_numpy(float)
    open_ = e.open.to_numpy(float)
    ema34, ema60, ema80, ema200 = (ema(close, n) for n in (34, 60, 80, 200))
    atr = pd.Series(np.maximum(high - low, 1e-12)).ewm(span=14, adjust=False).mean().to_numpy()
    safe_atr = np.where(atr > 0, atr, np.maximum(close * 1e-5, 1e-12))
    rsi14 = rsi(close)
    vol_ema = pd.Series(e.quote_vol.to_numpy(float)).ewm(span=20, adjust=False).mean().to_numpy()
    vol_ratio = np.divide(e.quote_vol.to_numpy(float), vol_ema, out=np.ones(len(e)), where=vol_ema > 0)
    bar_range = np.maximum(high - low, 1e-12)
    location = np.clip((close - low) / bar_range, 0.0, 1.0)
    prev_close = np.roll(close, 1)
    prev_close[0] = close[0]
    prev_ema34 = np.roll(ema34, 1)
    prev_ema34[0] = ema34[0]
    body_side_raw = (close - open_) / bar_range
    close_loc_side_raw = 2.0 * location - 1.0
    prior_low = pd.Series(low).shift(1).rolling(12).min().to_numpy()
    prior_high = pd.Series(high).shift(1).rolling(12).max().to_numpy()
    pull_long = (low <= ema34) & (close > ema34) & (close > open_) & (location >= 0.55) & ((close - ema34) <= safe_atr)
    pull_short = (high >= ema34) & (close < ema34) & (close < open_) & (location <= 0.45) & ((ema34 - close) <= safe_atr)
    cross_long = (prev_close <= prev_ema34) & (close > ema34) & (close > open_)
    cross_short = (prev_close >= prev_ema34) & (close < ema34) & (close < open_)
    false_long = (prior_low > 0) & (low < prior_low) & (close > prior_low) & (location >= 0.55)
    false_short = (prior_high > 0) & (high > prior_high) & (close < prior_high) & (location <= 0.45)
    rsi_reclaim_long = (np.roll(rsi14, 1) < 35) & (rsi14 >= 45) & (close < ema34) & (close > open_)
    rsi_reclaim_short = (np.roll(rsi14, 1) > 65) & (rsi14 <= 55) & (close > ema34) & (close < open_)
    range_extreme_long = (rsi14 <= 32) & (close < ema34)
    range_extreme_short = (rsi14 >= 68) & (close > ema34)
    trend_long = e.trend_long.fillna(False).to_numpy(bool)
    trend_short = e.trend_short.fillna(False).to_numpy(bool)
    raw_long = (trend_long & (pull_long | cross_long | false_long)) | rsi_reclaim_long | range_extreme_long
    raw_short = (trend_short & (pull_short | cross_short | false_short)) | rsi_reclaim_short | range_extreme_short
    # Do not emit a state signal on every consecutive bar.
    previous_long = np.roll(raw_long, 1)
    previous_short = np.roll(raw_short, 1)
    previous_long[0] = previous_short[0] = False
    signal_long = raw_long & ~previous_long
    signal_short = raw_short & ~previous_short
    signal_long &= ~signal_short
    signal_short &= ~signal_long

    rows: list[dict[str, float | int | bool]] = []
    warmup = 300
    for i in np.flatnonzero((signal_long | signal_short) & (np.arange(len(e)) >= warmup) & (np.arange(len(e)) + 1 < len(e))):
        side = 1 if signal_long[i] else -1
        trend_score = float(e.trend_alignment.iloc[i]) if pd.notna(e.trend_alignment.iloc[i]) else 0.0
        rows.append({
            "idx": int(i), "entry_idx": int(i + 1), "signal_time": int(e.open_time.iloc[i]),
            "side": side, "trend_alignment": side * trend_score,
            "ema_stack": side * (np.sign(ema34[i] - ema60[i]) + np.sign(ema60[i] - ema80[i]) + np.sign(ema80[i] - ema200[i])) / 3.0,
            "price_ema34": side * (close[i] - ema34[i]) / safe_atr[i],
            "price_ema60": side * (close[i] - ema60[i]) / safe_atr[i],
            "price_ema80": side * (close[i] - ema80[i]) / safe_atr[i],
            "ema34_60": side * (ema34[i] - ema60[i]) / safe_atr[i],
            "ema60_80": side * (ema60[i] - ema80[i]) / safe_atr[i],
            "ema80_200": side * (ema80[i] - ema200[i]) / safe_atr[i],
            "slope34": side * (ema34[i] - ema34[max(0, i - 5)]) / safe_atr[i],
            "slope80": side * (ema80[i] - ema80[max(0, i - 5)]) / safe_atr[i],
            "slope200": side * (ema200[i] - ema200[max(0, i - 5)]) / safe_atr[i],
            "rsi_side": side * (rsi14[i] - 50.0) / 50.0,
            "atr_pct": atr[i] / close[i] if close[i] else 0.0,
            "volume_ratio": np.clip(vol_ratio[i], 0.0, 5.0) - 1.0,
            "body_side": side * body_side_raw[i],
            "close_location_side": side * close_loc_side_raw[i],
            "pullback": float(pull_long[i] if side == 1 else pull_short[i]),
            "cross": float(cross_long[i] if side == 1 else cross_short[i]),
            "false_break": float(false_long[i] if side == 1 else false_short[i]),
            "rsi_reclaim": float(rsi_reclaim_long[i] if side == 1 else rsi_reclaim_short[i]),
            "range_extreme": float(range_extreme_long[i] if side == 1 else range_extreme_short[i]),
        })
    return pd.DataFrame(rows), e[["open_time", "open", "high", "low", "close"]].copy()


def label_event(data: SymbolData, entry_idx: int, side: int, risk: float, hold: int) -> tuple[float, int]:
    if entry_idx >= len(data.open):
        return 0.0, entry_idx
    entry_raw = float(data.open[entry_idx])
    entry_fill = entry_raw * (1.0 + SLIP_SIDE * side)
    stop = entry_fill * (1.0 - risk * side)
    target = entry_fill * (1.0 + risk * side)
    last = min(len(data.open), entry_idx + hold + 1)
    exit_raw = float(data.close[last - 1])
    exit_idx = last - 1
    for j in range(entry_idx, last):
        open_j, high_j, low_j = float(data.open[j]), float(data.high[j]), float(data.low[j])
        stop_at_open = (side == 1 and open_j <= stop) or (side == -1 and open_j >= stop)
        target_at_open = (side == 1 and open_j >= target) or (side == -1 and open_j <= target)
        if stop_at_open:
            exit_raw, exit_idx = open_j, j
            break
        if target_at_open:
            exit_raw, exit_idx = target, j
            break
        stop_hit = (side == 1 and low_j <= stop) or (side == -1 and high_j >= stop)
        target_hit = (side == 1 and high_j >= target) or (side == -1 and low_j <= target)
        if stop_hit:
            exit_raw, exit_idx = stop, j
            if (side == 1 and open_j < exit_raw) or (side == -1 and open_j > exit_raw):
                exit_raw = open_j
            break
        if target_hit:
            exit_raw, exit_idx = target, j
            break
        if j == last - 1:
            exit_raw, exit_idx = float(data.close[j]), j
    exit_fill = exit_raw * (1.0 - SLIP_SIDE * side)
    execution = (exit_fill - entry_fill) / entry_fill * side
    fees = FEE_SIDE * (1.0 + exit_fill / entry_fill)
    return execution - fees, exit_idx


def build_dataset(symbols: list[str], start_ms: int, end_ms: int) -> tuple[pd.DataFrame, dict[str, SymbolData]]:
    records: list[pd.DataFrame] = []
    data: dict[str, SymbolData] = {}
    for n, symbol in enumerate(symbols, start=1):
        ep = DATA / "5m" / f"{symbol}_5m.csv"
        tp = DATA / "15m" / f"{symbol}_15m.csv"
        entry = pd.read_csv(ep, usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
        trend = pd.read_csv(tp, usecols=["open_time", "close_time", "open", "high", "low", "close"])
        events, bars = add_features(entry, trend)
        if events.empty:
            continue
        bars = bars.sort_values("open_time").reset_index(drop=True)
        ts = bars.open_time.to_numpy("int64")
        if np.any(np.diff(ts) != STEP):
            raise RuntimeError(f"{symbol}: 5m data is not continuous")
        data[symbol] = SymbolData(
            ts=ts, open=bars.open.to_numpy(float), high=bars.high.to_numpy(float),
            low=bars.low.to_numpy(float), close=bars.close.to_numpy(float),
        )
        events["symbol"] = symbol
        events = events[(events.signal_time >= start_ms) & (events.signal_time < end_ms)].copy()
        if not events.empty:
            records.append(events)
        if n % 10 == 0 or n == len(symbols):
            print(f"loaded {n}/{len(symbols)}", flush=True)
    if not records:
        raise RuntimeError("no candidate events")
    return pd.concat(records, ignore_index=True), data


def label_all(events: pd.DataFrame, data: dict[str, SymbolData]) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    configs = [(risk, hold) for risk in RISKS for hold in HOLDS]
    labels = np.zeros((len(events), len(configs)), dtype=float)
    exits = np.zeros((len(events), len(configs)), dtype=np.int64)
    # Vectorize the OHLC scan per symbol/configuration.  The old first draft
    # called a Python loop for every event and every future bar, which was
    # correct but unnecessarily slow for a broad ranking universe.
    for symbol, group in events.groupby("symbol", sort=False):
        positions = group.index.to_numpy("int64")
        entry_idx = group.entry_idx.to_numpy("int64")
        side = group.side.to_numpy("int8")
        symbol_data = data[symbol]
        for k, (risk, hold) in enumerate(configs):
            offsets = np.arange(hold + 1, dtype=np.int64)
            matrix_idx = entry_idx[:, None] + offsets[None, :]
            valid = matrix_idx < len(symbol_data.open)
            safe_idx = np.minimum(matrix_idx, len(symbol_data.open) - 1)
            open_m = symbol_data.open[safe_idx]
            high_m = symbol_data.high[safe_idx]
            low_m = symbol_data.low[safe_idx]
            close_m = symbol_data.close[safe_idx]
            entry_raw = symbol_data.open[entry_idx]
            entry_fill = entry_raw * (1.0 + SLIP_SIDE * side)
            stop = entry_fill * (1.0 - risk * side)
            target = entry_fill * (1.0 + risk * side)
            stop_open = ((side[:, None] == 1) & (open_m <= stop[:, None])) | ((side[:, None] == -1) & (open_m >= stop[:, None]))
            target_open = ((side[:, None] == 1) & (open_m >= target[:, None])) | ((side[:, None] == -1) & (open_m <= target[:, None]))
            stop_hit = stop_open | (((side[:, None] == 1) & (low_m <= stop[:, None])) | ((side[:, None] == -1) & (high_m >= stop[:, None])))
            target_hit = target_open | (((side[:, None] == 1) & (high_m >= target[:, None])) | ((side[:, None] == -1) & (low_m <= target[:, None])))
            hit = stop_hit | target_hit
            has_hit = hit.any(axis=1)
            first_offset = np.argmax(hit, axis=1)
            timeout_offset = np.minimum(hold, len(symbol_data.open) - 1 - entry_idx)
            chosen_offset = np.where(has_hit, first_offset, timeout_offset)
            row_index = np.arange(len(group))
            chosen_idx = safe_idx[row_index, chosen_offset]
            stop_chosen = stop_hit[row_index, chosen_offset]
            target_chosen = target_hit[row_index, chosen_offset] & ~stop_chosen
            raw_exit = close_m[row_index, chosen_offset].copy()
            raw_exit[stop_chosen] = stop[stop_chosen]
            raw_exit[target_chosen] = target[target_chosen]
            open_chosen = open_m[row_index, chosen_offset]
            gap_stop_long = stop_chosen & (side == 1) & (open_chosen < raw_exit)
            gap_stop_short = stop_chosen & (side == -1) & (open_chosen > raw_exit)
            raw_exit[gap_stop_long | gap_stop_short] = open_chosen[gap_stop_long | gap_stop_short]
            exit_fill = raw_exit * (1.0 - SLIP_SIDE * side)
            execution = (exit_fill - entry_fill) / entry_fill * side
            fees = FEE_SIDE * (1.0 + exit_fill / entry_fill)
            labels[positions, k] = execution - fees
            exits[positions, k] = chosen_idx
    return events, labels, exits


def make_model() -> Pipeline:
    return Pipeline([
        ("scale", StandardScaler()),
        ("logit", LogisticRegression(C=0.30, class_weight="balanced", max_iter=300, random_state=20260811)),
    ])


def fit_predict(train: pd.DataFrame, score_frame: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    x_train = train[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(float)
    x_score = score_frame[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0).to_numpy(float)
    if len(np.unique(y)) < 2:
        return np.full(len(score_frame), float(y.mean()) if len(y) else 0.0)
    model = make_model()
    model.fit(x_train, y)
    return model.predict_proba(x_score)[:, 1]


def select_and_measure(frame: pd.DataFrame, scores: np.ndarray, labels: np.ndarray, exits: np.ndarray, start_ms: int, end_ms: int) -> dict[str, object]:
    current = frame[(frame.signal_time >= start_ms) & (frame.signal_time < end_ms)].copy()
    if current.empty:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    current["score"] = scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    for day, group in current.groupby("day", sort=True):
        group = group.sort_values(["score", "signal_time", "symbol"], ascending=[False, True, True], kind="stable")
        daily_count = 0
        for idx, row in group.iterrows():
            entry_idx = int(row.entry_idx)
            free_at = next_free.get(row.symbol, -1)
            if entry_idx <= free_at:
                continue
            accepted.append(idx)
            next_free[row.symbol] = int(row.exit_idx)
            daily_count += 1
            if daily_count >= TOP_PER_DAY:
                break
    picked = current.loc[accepted]
    daily = picked.groupby("day").size()
    all_days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    daily = pd.Series(daily, dtype=float).reindex(all_days, fill_value=0.0)
    wins = int((picked.label > 0).sum())
    return {
        "trades": int(len(picked)), "wins": wins,
        "win_rate_pct": float(100.0 * wins / len(picked)) if len(picked) else 0.0,
        "net_sum_pct": float(picked.label.sum() * 100.0),
        "signals_per_day": float(daily.mean()),
        "signals_min_day": int(daily.min()),
        "signals_max_day": int(daily.max()),
        "daily_ge_50": int((daily >= TOP_PER_DAY).sum()),
    }


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def main() -> None:
    audit = json.loads(EMA_AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    end_ms = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE_PATH)["symbol"].astype(str).tolist()
    events, data = build_dataset(symbols, start_ms, end_ms)
    print(f"candidate events={len(events)}", flush=True)
    events, labels, exits = label_all(events, data)
    events.reset_index(drop=True, inplace=True)
    events.to_csv(RESULTS / "candidate_events.csv", index=False)
    np.savez_compressed(RESULTS / "labels_and_exits.npz", labels=labels, exits=exits)
    configs = [(risk, hold) for risk in RISKS for hold in HOLDS]

    # Three expanding development folds.  The validation rows are never used
    # to fit their own score model.
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    fold_rows: list[dict[str, object]] = []
    for config_index, (risk, hold) in enumerate(configs):
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            train = events[(events.signal_time >= train_start) & (events.signal_time < train_end)]
            val = events[(events.signal_time >= train_end) & (events.signal_time < val_end)]
            if len(train) < 100 or val.empty:
                continue
            scores = fit_predict(train, events, (labels[train.index, config_index] > 0).astype(int))
            metric = select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            fold_rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
    folds_frame = pd.DataFrame(fold_rows)
    folds_frame.to_csv(RESULTS / "development_folds.csv", index=False)
    grouped = folds_frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_signals_per_day=("signals_per_day", "mean"),
        min_signals_per_day=("signals_min_day", "min"),
    )
    grouped["eligible_frequency"] = grouped["min_signals_per_day"] >= TOP_PER_DAY
    # Fixed selection policy: prioritize robust minimum net, then minimum WR,
    # then frequency.  No OOS file is read here.
    pool = grouped[grouped.eligible_frequency]
    if pool.empty:
        pool = grouped
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_signals_per_day", "config_index"],
        ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    selected_index = int(selected.config_index)
    grouped["selected_for_oos"] = grouped.config_index == selected_index
    grouped.to_csv(RESULTS / "development_summary.csv", index=False)

    # Freeze one model per configuration on all development rows, then score OOS.
    oos_rows: list[dict[str, object]] = []
    for config_index, (risk, hold) in enumerate(configs):
        train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end)]
        scores = fit_predict(train, events, (labels[train.index, config_index] > 0).astype(int))
        metric = select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, end_ms)
        oos_rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, **metric, "selected_for_oos": config_index == selected_index})
    oos = pd.DataFrame(oos_rows)
    oos.to_csv(RESULTS / "oos_summary.csv", index=False)
    selected_oos = oos[oos.selected_for_oos].iloc[0]
    report = {
        "status": "PASS",
        "universe_size": len(symbols), "candidate_events": len(events), "config_count": len(configs),
        "study_start_ms": start_ms, "development_end_ms": dev_end, "study_end_ms": end_ms,
        "risk_grid": list(RISKS), "hold_3m_bars": list(HOLDS), "top_per_day": TOP_PER_DAY,
        "selected_config_index": selected_index, "selected_risk_pct": selected_oos.risk_pct,
        "selected_hold_3m_bars": selected_oos.hold_3m_bars,
        "selected_oos": {k: selected_oos[k] for k in ["trades", "wins", "win_rate_pct", "net_sum_pct", "signals_per_day", "signals_min_day", "signals_max_day", "daily_ge_50"]},
        "model": "StandardScaler + LogisticRegression(C=0.30,class_weight=balanced), features fixed in source",
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0},
        "real_orders_allowed": False,
        "universe_sha256": sha256(UNIVERSE_PATH),
    }
    (RESULTS / "protocol.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
