#!/usr/bin/env python3
"""Robust direction-signal plus five-level DCA research.

This study is intentionally independent from the earlier top/bottom scripts.
It uses the user's `kline_1mos` data, keeps only symbols present on all four
timeframes, splits every symbol 50/50 by its own chronological rows, and
never uses the second half to choose a rule or parameter.

The research has two stages:

1. Screen predeclared EMA/RSI/ADX multi-timeframe rules and frozen LightGBM
   direction models with one representative DCA configuration.
2. Take only the best development candidates into a compact orthogonal DCA
   sweep.  The sweep covers the requested intervals, multipliers, maximum
   adds, take-profits and stops without doing an unbounded full-factorial
   search.

Execution assumptions are conservative and explicit:

* a direction signal is known only after a completed execution candle;
* initial entries and supplements execute at the following candle open;
* a supplement can be scheduled only when the closed candle touched its next
  grid level and the direction signal agrees;
* if price gaps through a stop/target, the open is used;
* stop is checked before target when both occur in one candle;
* one position per symbol, no overlapping re-entry, and a one-bar cooldown;
* fees and slippage are charged on every fill.

The script is research only.  It does not place live orders.
"""

from __future__ import annotations

import json
import math
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd

try:
    from lightgbm import LGBMClassifier
except Exception:  # pragma: no cover - the installed environment has LightGBM
    LGBMClassifier = None  # type: ignore[assignment,misc]


ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = ROOT / "kline_1mos"
OUT = Path(__file__).resolve().parent / "results_dca"
OUT.mkdir(parents=True, exist_ok=True)

TIMEFRAMES = ("1m", "3m", "5m", "15m")
TF_MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15}
EMA_LENGTHS = (34, 60, 80, 200)
FEE_SIDE = 5.0 / 10_000.0
SLIP_SIDE = 1.0 / 10_000.0
INITIAL_NOTIONAL = 6.0
MODEL_RANDOM_STATE = 20260812
# The first 20% is reserved for model fitting.  Development validation starts
# at 20%, so this boundary prevents model samples from overlapping any
# development score used for selection.
MODEL_TRAIN_FRACTION = 0.20
DEVELOPMENT_FRACTION = 0.50
SIGNAL_HORIZON_MINUTES = 60
MIN_TRADES_PER_FOLD = 20

# Direction families are declared before the development results are read.
RULE_SPECS: tuple[dict[str, Any], ...] = (
    {"name": "strict_stack_15m", "family": "strict_stack_15m"},
    {"name": "strict_stack_5m_15m", "family": "strict_stack_5m_15m"},
    {"name": "strict_stack_3m_5m_15m", "family": "strict_stack_3m_5m_15m"},
    {"name": "strict_majority_3of4", "family": "strict_majority_3of4"},
    {"name": "ema_vote_adx", "family": "ema_vote_adx", "adx_min": 20.0},
    {"name": "ema_rsi_adx", "family": "ema_rsi_adx", "adx_min": 20.0},
)

MODEL_THRESHOLDS = (0.55, 0.60, 0.65)

# The DCA screen uses this representative configuration.  It is not a live
# recommendation; it only prevents the signal screen from being dominated by
# an arbitrary combination of five independent DCA knobs.
BASE_DCA: dict[str, Any] = {
    "name": "base_i5_m15_a5_tp5_sl3_h48_opp2",
    "interval_pct": 0.05,
    "multiplier": 1.5,
    "max_adds": 5,
    "tp_pct": 0.05,
    "stop_pct": 0.03,
    "hold_hours": 48,
    "opposite_bars": 2,
}


def make_dca_grid() -> list[dict[str, Any]]:
    """Build a compact, predeclared orthogonal parameter grid."""
    result: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    def add(label: str, **changes: Any) -> None:
        config = dict(BASE_DCA)
        config.update(changes)
        config["name"] = label
        key = tuple(config[k] for k in ("interval_pct", "multiplier", "max_adds", "tp_pct", "stop_pct", "hold_hours", "opposite_bars"))
        if key not in seen:
            seen.add(key)
            result.append(config)

    # Test every requested interval and multiplier as one-dimensional sweeps.
    for value in (0.03, 0.04, 0.05, 0.06, 0.08):
        add(f"interval_{value:.0%}", interval_pct=value)
    for value in (1.2, 1.3, 1.4, 1.5, 1.6, 1.8, 2.0):
        add(f"multiplier_{value:.1f}", multiplier=value)
    for value in (3, 4, 5):
        add(f"max_adds_{value}", max_adds=value)
    for value in (0.01, 0.02, 0.03, 0.04, 0.05):
        add(f"tp_{value:.0%}", tp_pct=value)
    for value in (0.01, 0.02, 0.03, 0.04, 0.05):
        add(f"stop_{value:.0%}", stop_pct=value)

    # The requested TP/SL combinations are tested as a small 3x3 risk matrix.
    for tp in (0.01, 0.03, 0.05):
        for stop in (0.01, 0.03, 0.05):
            add(f"tp_{tp:.0%}_stop_{stop:.0%}", tp_pct=tp, stop_pct=stop)
    for hold in (24, 48):
        add(f"hold_{hold}h", hold_hours=hold)
    for opposite in (0, 2):
        add(f"opposite_{opposite}", opposite_bars=opposite)
    return result


DCA_GRID = make_dca_grid()


def ema(values: np.ndarray, length: int) -> np.ndarray:
    return pd.Series(values).ewm(span=length, adjust=False).mean().to_numpy(float)


def rsi(values: np.ndarray, length: int = 14) -> np.ndarray:
    diff = np.diff(values, prepend=values[0])
    gain = np.maximum(diff, 0.0)
    loss = np.maximum(-diff, 0.0)
    avg_gain = pd.Series(gain).ewm(span=length, adjust=False).mean().to_numpy(float)
    avg_loss = pd.Series(loss).ewm(span=length, adjust=False).mean().to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        value = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    value[(avg_loss == 0) & (avg_gain > 0)] = 100.0
    value[(avg_loss == 0) & (avg_gain == 0)] = 50.0
    value[~np.isfinite(value)] = 50.0
    return value


def atr14(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    previous = np.roll(close, 1)
    previous[0] = close[0]
    true_range = np.maximum(high - low, np.maximum(np.abs(high - previous), np.abs(low - previous)))
    return pd.Series(true_range).ewm(span=14, adjust=False).mean().to_numpy(float)


def adx14(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    previous_high = np.roll(high, 1)
    previous_low = np.roll(low, 1)
    previous_close = np.roll(close, 1)
    previous_high[0] = high[0]
    previous_low[0] = low[0]
    previous_close[0] = close[0]
    up = high - previous_high
    down = previous_low - low
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    true_range = np.maximum(high - low, np.maximum(np.abs(high - previous_close), np.abs(low - previous_close)))
    smooth_tr = pd.Series(true_range).ewm(span=14, adjust=False).mean().to_numpy(float)
    smooth_plus = pd.Series(plus_dm).ewm(span=14, adjust=False).mean().to_numpy(float)
    smooth_minus = pd.Series(minus_dm).ewm(span=14, adjust=False).mean().to_numpy(float)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = 100.0 * smooth_plus / smooth_tr
        minus_di = 100.0 * smooth_minus / smooth_tr
        dx = 100.0 * np.abs(plus_di - minus_di) / (plus_di + minus_di)
    dx[~np.isfinite(dx)] = 0.0
    return pd.Series(dx).ewm(span=14, adjust=False).mean().to_numpy(float)


def timeframe_ms(tf: str) -> int:
    return TF_MINUTES[tf] * 60_000


def read_frame(symbol: str, tf: str) -> pd.DataFrame:
    path = DATA_ROOT / tf / f"{symbol}_{tf}.csv"
    frame = pd.read_csv(path, usecols=["open_time", "close_time", "open", "high", "low", "close", "quote_vol"])
    frame = frame.sort_values("open_time", kind="stable").reset_index(drop=True)
    times = frame.open_time.to_numpy(np.int64)
    if len(frame) < 500 or (len(times) > 1 and np.any(np.diff(times) != timeframe_ms(tf))):
        raise RuntimeError(f"{symbol} {tf}: non-continuous or too short")
    return frame


def make_source_features(frame: pd.DataFrame) -> dict[str, np.ndarray]:
    close = frame.close.to_numpy(float)
    high = frame.high.to_numpy(float)
    low = frame.low.to_numpy(float)
    price_safe = np.maximum(np.abs(close), 1e-12)
    e34, e60, e80, e200 = (ema(close, n) for n in EMA_LENGTHS)
    atr = np.maximum(atr14(high, low, close), price_safe * 1e-8)
    rsi_value = rsi(close)
    adx_value = adx14(high, low, close)
    e34_slope = np.zeros(len(close), dtype=float)
    e200_slope = np.zeros(len(close), dtype=float)
    if len(close) > 4:
        e34_slope[4:] = (e34[4:] - e34[:-4]) / price_safe[4:]
        e200_slope[4:] = (e200[4:] - e200[:-4]) / price_safe[4:]
    volume = np.maximum(frame.quote_vol.to_numpy(float), 1e-12)
    volume_median = pd.Series(volume).rolling(96, min_periods=20).median().to_numpy(float)
    volume_ratio = np.log(volume / np.maximum(volume_median, 1e-12))
    volume_ratio[~np.isfinite(volume_ratio)] = 0.0
    return {
        "times": frame.close_time.to_numpy(np.int64),
        "open_time": frame.open_time.to_numpy(np.int64),
        "open": frame.open.to_numpy(float),
        "high": high,
        "low": low,
        "close": close,
        "quote_vol": volume,
        "e34": e34,
        "e60": e60,
        "e80": e80,
        "e200": e200,
        "spread": (e34 - e200) / price_safe,
        "slope34": e34_slope,
        "slope200": e200_slope,
        "rsi": rsi_value,
        "adx": adx_value,
        "atr_pct": atr / price_safe,
        "dist200": (close - e200) / price_safe,
        "strict_long": ((close > e34) & (e34 > e60) & (e60 > e80) & (e80 > e200)),
        "strict_short": ((close < e34) & (e34 < e60) & (e60 < e80) & (e80 < e200)),
        "relaxed_long": ((close > e200) & (e34 > e60)),
        "relaxed_short": ((close < e200) & (e34 < e60)),
    }


def map_completed(source_times: np.ndarray, values: np.ndarray, target_times: np.ndarray) -> np.ndarray:
    source_index = np.searchsorted(source_times, target_times, side="right") - 1
    output = np.full(len(target_times), np.nan, dtype=float)
    valid = source_index >= 0
    output[valid] = values[source_index[valid]]
    return output


def load_market(symbol: str, exec_tf: str) -> dict[str, np.ndarray]:
    frames = {tf: read_frame(symbol, tf) for tf in TIMEFRAMES}
    sources = {tf: make_source_features(frames[tf]) for tf in TIMEFRAMES}
    base = sources[exec_tf]
    target_times = base["times"]
    market: dict[str, np.ndarray] = {
        "open_time": base["open_time"],
        "times": target_times,
        "open": base["open"],
        "high": base["high"],
        "low": base["low"],
        "close": base["close"],
        "quote_vol": base["quote_vol"],
        "n": np.asarray([len(target_times)], dtype=np.int64),
    }
    for tf, source in sources.items():
        for name in ("spread", "slope34", "slope200", "rsi", "adx", "atr_pct", "dist200"):
            market[f"{tf}_{name}"] = map_completed(source["times"], source[name], target_times)
        for name in ("strict_long", "strict_short", "relaxed_long", "relaxed_short"):
            market[f"{tf}_{name}"] = map_completed(source["times"], source[name].astype(float), target_times) > 0.5
    warmup = int(math.ceil(200 * 15 / TF_MINUTES[exec_tf]))
    market["valid"] = np.arange(len(target_times)) >= warmup
    market["exec_tf"] = np.asarray([exec_tf])
    return market


def common_symbols() -> list[str]:
    sets: dict[str, set[str]] = {}
    for tf in TIMEFRAMES:
        sets[tf] = {path.name.rsplit("_", 1)[0] for path in (DATA_ROOT / tf).glob(f"*_{tf}.csv")}
    symbols = sorted(set.intersection(*sets.values()))
    if len(symbols) < 400:
        raise RuntimeError(f"unexpectedly small common universe: {len(symbols)}")
    return symbols


def rule_signal(market: dict[str, np.ndarray], spec: dict[str, Any]) -> np.ndarray:
    family = spec["family"]
    n = len(market["close"])
    signal = np.zeros(n, dtype=np.int8)
    if family == "strict_stack_15m":
        long_ok = market["15m_strict_long"]
        short_ok = market["15m_strict_short"]
    elif family == "strict_stack_5m_15m":
        long_ok = market["5m_strict_long"] & market["15m_strict_long"]
        short_ok = market["5m_strict_short"] & market["15m_strict_short"]
    elif family == "strict_stack_3m_5m_15m":
        long_ok = market["3m_strict_long"] & market["5m_strict_long"] & market["15m_strict_long"]
        short_ok = market["3m_strict_short"] & market["5m_strict_short"] & market["15m_strict_short"]
    elif family == "strict_majority_3of4":
        long_ok = sum(market[f"{tf}_strict_long"] for tf in TIMEFRAMES) >= 3
        short_ok = sum(market[f"{tf}_strict_short"] for tf in TIMEFRAMES) >= 3
    elif family == "ema_vote_adx":
        signed = np.zeros(n, dtype=np.int8)
        for tf in TIMEFRAMES:
            signed += np.where(market[f"{tf}_spread"] > 0, 1, np.where(market[f"{tf}_spread"] < 0, -1, 0)).astype(np.int8)
        long_ok = (signed >= 3) & (market["15m_adx"] >= float(spec.get("adx_min", 20.0)))
        short_ok = (signed <= -3) & (market["15m_adx"] >= float(spec.get("adx_min", 20.0)))
    elif family == "ema_rsi_adx":
        long_ok = (
            market["5m_relaxed_long"] & market["15m_relaxed_long"]
            & (market["5m_rsi"] >= 50.0) & (market["15m_rsi"] >= 52.0)
            & (market["15m_slope34"] > 0.0) & (market["15m_adx"] >= float(spec.get("adx_min", 20.0)))
        )
        short_ok = (
            market["5m_relaxed_short"] & market["15m_relaxed_short"]
            & (market["5m_rsi"] <= 50.0) & (market["15m_rsi"] <= 48.0)
            & (market["15m_slope34"] < 0.0) & (market["15m_adx"] >= float(spec.get("adx_min", 20.0)))
        )
    else:
        raise ValueError(family)
    valid = market["valid"]
    signal[valid & long_ok & ~short_ok] = 1
    signal[valid & short_ok & ~long_ok] = -1
    return signal


MODEL_FEATURE_NAMES = tuple(
    f"{tf}_{name}"
    for tf in TIMEFRAMES
    for name in ("spread", "slope34", "slope200", "rsi", "adx", "atr_pct", "dist200")
)


def model_matrix(market: dict[str, np.ndarray]) -> np.ndarray:
    columns: list[np.ndarray] = []
    for name in MODEL_FEATURE_NAMES:
        value = market[name].astype(float)
        if name.endswith("_rsi"):
            value = (value - 50.0) / 50.0
        elif name.endswith("_adx"):
            value = value / 50.0
        columns.append(value)
    columns.append(np.log(np.maximum(market["quote_vol"], 1e-12)))
    output = np.column_stack(columns)
    output[~np.isfinite(output)] = 0.0
    return output


def horizon_bars(exec_tf: str) -> int:
    return max(1, int(round(SIGNAL_HORIZON_MINUTES / TF_MINUTES[exec_tf])))


def collect_model_training(symbols: list[str], exec_tf: str, max_samples: int = 180_000) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(MODEL_RANDOM_STATE + TF_MINUTES[exec_tf])
    feature_parts: list[np.ndarray] = []
    label_parts: list[np.ndarray] = []
    horizon = horizon_bars(exec_tf)
    for count, symbol in enumerate(symbols, start=1):
        market = load_market(symbol, exec_tf)
        n = len(market["close"])
        train_end = int(n * MODEL_TRAIN_FRACTION)
        index = np.arange(200, max(200, train_end - horizon), 3, dtype=np.int64)
        if len(index) == 0:
            continue
        future_return = market["close"][index + horizon] / market["close"][index] - 1.0
        labels = np.where(future_return > 0.003, 2, np.where(future_return < -0.003, 0, 1)).astype(np.int8)
        x = model_matrix(market)[index]
        finite = np.isfinite(x).all(axis=1)
        feature_parts.append(x[finite])
        label_parts.append(labels[finite])
        if count % 50 == 0 or count == len(symbols):
            print(f"model samples {exec_tf} {count}/{len(symbols)}", flush=True)
    x_all = np.vstack(feature_parts)
    y_all = np.concatenate(label_parts)
    if len(y_all) > max_samples:
        chosen = rng.choice(len(y_all), size=max_samples, replace=False)
        x_all = x_all[chosen]
        y_all = y_all[chosen]
    return x_all, y_all


def fit_models(symbols: list[str]) -> dict[tuple[str, float], Any]:
    models: dict[tuple[str, float], Any] = {}
    if LGBMClassifier is None:
        warnings.warn("LightGBM is unavailable; model candidates will be skipped")
        return models
    for exec_tf in ("3m", "5m"):
        x_train, y_train = collect_model_training(symbols, exec_tf)
        model = LGBMClassifier(
            objective="multiclass",
            num_class=3,
            n_estimators=160,
            learning_rate=0.05,
            num_leaves=15,
            max_depth=4,
            min_child_samples=100,
            subsample=0.85,
            colsample_bytree=0.85,
            reg_lambda=2.0,
            random_state=MODEL_RANDOM_STATE + TF_MINUTES[exec_tf],
            n_jobs=-1,
            verbosity=-1,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model.fit(x_train, y_train)
        for threshold in MODEL_THRESHOLDS:
            models[(exec_tf, threshold)] = model
        print(f"fitted LightGBM {exec_tf} samples={len(y_train)} classes={np.bincount(y_train, minlength=3).tolist()}", flush=True)
    return models


def model_signal(market: dict[str, np.ndarray], model: Any, threshold: float) -> np.ndarray:
    x = model_matrix(market)
    probabilities = model.predict_proba(x)
    class_to_column = {int(value): index for index, value in enumerate(model.classes_)}
    p_short = probabilities[:, class_to_column.get(0, 0)]
    p_long = probabilities[:, class_to_column.get(2, probabilities.shape[1] - 1)]
    signal = np.zeros(len(x), dtype=np.int8)
    signal[(p_long >= threshold) & (p_long > p_short) & market["valid"]] = 1
    signal[(p_short >= threshold) & (p_short > p_long) & market["valid"]] = -1
    return signal


def entry_exec_price(raw_price: float, side: int) -> float:
    return raw_price * (1.0 + SLIP_SIDE * side)


def exit_exec_price(raw_price: float, side: int) -> float:
    return raw_price * (1.0 - SLIP_SIDE * side)


def close_trade(
    trade: dict[str, Any],
    raw_exit: float,
    exit_index: int,
    reason: str,
) -> dict[str, Any]:
    side = int(trade["side"])
    exit_price = exit_exec_price(float(raw_exit), side)
    gross = 0.0
    for fill in trade["fills"]:
        gross += side * (exit_price - float(fill["exec_price"])) * float(fill["qty"])
    exit_fee = FEE_SIDE * abs(exit_price * float(trade["qty"]))
    pnl = gross - float(trade["entry_fees"]) - exit_fee
    total_entry_notional = float(trade["entry_notional"])
    trade["exit_index"] = int(exit_index)
    trade["exit_time"] = int(trade["times"][exit_index])
    trade["exit_raw"] = float(raw_exit)
    trade["exit_exec"] = float(exit_price)
    trade["exit_reason"] = reason
    trade["pnl_usdt"] = float(pnl)
    trade["net_return_pct"] = float(100.0 * pnl / max(total_entry_notional, 1e-12))
    trade["complete"] = True
    trade.pop("times", None)
    return trade


def simulate_symbol(
    symbol: str,
    market: dict[str, np.ndarray],
    signal: np.ndarray,
    config: dict[str, Any],
    start_index: int,
    end_index: int,
) -> list[dict[str, Any]]:
    """Simulate one symbol with at most one active position."""
    n = len(market["close"])
    end_index = min(end_index, n)
    start_index = max(0, start_index)
    if end_index - start_index < 10:
        return []
    hold_bars = max(1, int(round(float(config["hold_hours"]) * 60 / TF_MINUTES[str(market["exec_tf"][0])])))
    interval = float(config["interval_pct"])
    multiplier = float(config["multiplier"])
    max_adds = int(config["max_adds"])
    tp_pct = float(config["tp_pct"])
    stop_pct = float(config["stop_pct"])
    opposite_bars = int(config["opposite_bars"])
    times = market["times"]
    open_ = market["open"]
    high = market["high"]
    low = market["low"]
    close = market["close"]
    trades: list[dict[str, Any]] = []
    position: dict[str, Any] | None = None
    pending_entry_side = 0
    pending_exit_reason: str | None = None
    pending_add = False
    pending_level = 0
    cooldown_until = start_index

    def current_levels(pos: dict[str, Any]) -> tuple[float, float]:
        average = float(pos["cost_basis"]) / max(float(pos["qty"]), 1e-12)
        side = int(pos["side"])
        target = average * (1.0 + tp_pct * side)
        stop = average * (1.0 - stop_pct * side)
        return target, stop

    def add_fill(pos: dict[str, Any], raw_price: float, index: int, level: int) -> None:
        side = int(pos["side"])
        # Match the user's table: the first supplement equals the initial
        # 6U, and the multiplier starts from supplement level 2:
        # 6 + 6 + 9 + 13.5 + ... .
        notional = INITIAL_NOTIONAL * (multiplier ** max(level - 1, 0))
        qty = notional / max(float(raw_price), 1e-12)
        exec_price = entry_exec_price(float(raw_price), side)
        fee = FEE_SIDE * abs(exec_price * qty)
        pos["qty"] += qty
        pos["cost_basis"] += exec_price * qty
        pos["entry_notional"] += abs(exec_price * qty)
        pos["entry_fees"] += fee
        pos["fills"].append({
            "level": int(level),
            "index": int(index),
            "time": int(times[index]),
            "raw_price": float(raw_price),
            "exec_price": float(exec_price),
            "qty": float(qty),
            "notional": float(abs(exec_price * qty)),
            "signal_correct_1h": bool(
                index + horizon_bars(str(market["exec_tf"][0])) < n
                and side * (close[index + horizon_bars(str(market["exec_tf"][0]))] / close[index] - 1.0) > 0.0
            ),
        })
        pos["add_count"] = level
        pos["max_notional"] = max(float(pos["max_notional"]), float(pos["entry_notional"]))

    def open_position(side: int, raw_price: float, index: int) -> dict[str, Any]:
        pos: dict[str, Any] = {
            "symbol": symbol,
            "side": int(side),
            "signal_index": int(max(start_index, index - 1)),
            "entry_index": int(index),
            "entry_time": int(times[index]),
            "initial_raw": float(raw_price),
            "times": times,
            "qty": 0.0,
            "cost_basis": 0.0,
            "entry_notional": 0.0,
            "entry_fees": 0.0,
            "fills": [],
            "add_count": 0,
            "max_notional": 0.0,
            "max_adverse_pct": 0.0,
            "cooldown": 0,
        }
        add_fill(pos, raw_price, index, 0)
        return pos

    def update_adverse(pos: dict[str, Any], index: int) -> None:
        side = int(pos["side"])
        average = float(pos["cost_basis"]) / max(float(pos["qty"]), 1e-12)
        adverse_price = float(low[index] if side == 1 else high[index])
        adverse = side * (adverse_price / max(average, 1e-12) - 1.0) * 100.0
        pos["max_adverse_pct"] = min(float(pos["max_adverse_pct"]), adverse)

    for index in range(start_index, end_index):
        just_closed = False
        if position is None and pending_entry_side != 0 and index > cooldown_until:
            position = open_position(pending_entry_side, float(open_[index]), index)
            pending_entry_side = 0
        elif position is not None and pending_exit_reason is not None:
            trade = close_trade(position, float(open_[index]), index, pending_exit_reason)
            trades.append(trade)
            position = None
            pending_exit_reason = None
            pending_add = False
            cooldown_until = index + 1
            just_closed = True
        elif position is not None and pending_add:
            side = int(position["side"])
            level_price = float(position["initial_raw"] * (1.0 - interval * pending_level * side))
            still_at_level = (float(open_[index]) <= level_price) if side == 1 else (float(open_[index]) >= level_price)
            if still_at_level:
                add_fill(position, float(open_[index]), index, pending_level)
            pending_add = False

        if position is not None and not just_closed:
            update_adverse(position, index)
            target, stop = current_levels(position)
            side = int(position["side"])
            open_price = float(open_[index])
            stop_gap = (side == 1 and open_price <= stop) or (side == -1 and open_price >= stop)
            target_gap = (side == 1 and open_price >= target) or (side == -1 and open_price <= target)
            stop_hit = stop_gap or ((side == 1 and float(low[index]) <= stop) or (side == -1 and float(high[index]) >= stop))
            target_hit = target_gap or ((side == 1 and float(high[index]) >= target) or (side == -1 and float(low[index]) <= target))
            if stop_hit:
                raw_exit = open_price if stop_gap else stop
                trades.append(close_trade(position, raw_exit, index, "stop"))
                position = None
                cooldown_until = index + 1
                just_closed = True
            elif target_hit:
                raw_exit = open_price if target_gap else target
                trades.append(close_trade(position, raw_exit, index, "target"))
                position = None
                cooldown_until = index + 1
                just_closed = True

        if position is not None and not just_closed:
            side = int(position["side"])
            held = index - int(position["entry_index"])
            if held >= hold_bars:
                trades.append(close_trade(position, float(close[index]), index, "timeout"))
                position = None
                cooldown_until = index + 1
                just_closed = True

        if position is not None and not just_closed:
            side = int(position["side"])
            if opposite_bars > 0 and index >= opposite_bars - 1:
                recent = signal[index - opposite_bars + 1 : index + 1]
                opposite = len(recent) == opposite_bars and bool(np.all(recent == -side))
                if opposite:
                    pending_exit_reason = "opposite_signal"
            if pending_exit_reason is None and int(position["add_count"]) < max_adds and signal[index] == side and index + 1 < end_index:
                next_level = int(position["add_count"]) + 1
                level_price = float(position["initial_raw"] * (1.0 - interval * next_level * side))
                touched = (float(low[index]) <= level_price) if side == 1 else (float(high[index]) >= level_price)
                if touched:
                    pending_add = True
                    pending_level = next_level

        if position is None and pending_exit_reason is None and not pending_add and index >= cooldown_until and index + 1 < end_index:
            if signal[index] != 0:
                pending_entry_side = int(signal[index])

    # Do not turn an open boundary position into a profitable trade.  It is
    # deliberately excluded from completed statistics; the next run starts
    # flat at the train/forward boundary.
    return trades


def simulate_symbol_batch(
    symbol: str,
    market: dict[str, np.ndarray],
    signal: np.ndarray,
    configs: list[dict[str, Any]],
    start_index: int,
    end_index: int,
    add_signal: np.ndarray | None = None,
    exit_signal: np.ndarray | None = None,
    strict_pending_add: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Simulate all fixed-stop DCA configs in one vectorized bar walk.

    Running one Python bar loop per parameter combination made the DCA sweep
    unnecessarily slow.  The position state is a vector whose columns are
    configurations; fills and completed trades are still recorded separately
    so the accounting and same-symbol overlap rules remain identical.
    """
    n = len(market["close"])
    end_index = min(end_index, n)
    start_index = max(0, start_index)
    count = len(configs)
    if count == 0 or end_index - start_index < 10:
        return {config["name"]: [] for config in configs}
    # A 1-D signal is broadcast for backwards compatibility.  A 2-D signal
    # has shape (bars, configs) and lets one bar walk evaluate many model/
    # threshold candidates without rescanning the same candles.
    signal_values = np.asarray(signal)
    if signal_values.ndim == 1:
        signal_matrix = np.broadcast_to(signal_values[:, None], (n, count))
    elif signal_values.ndim == 2 and signal_values.shape == (n, count):
        signal_matrix = signal_values
    else:
        raise ValueError(f"signal must have shape ({n},) or ({n}, {count})")
    add_values = signal_values if add_signal is None else np.asarray(add_signal)
    if add_values.ndim == 1:
        add_signal_matrix = np.broadcast_to(add_values[:, None], (n, count))
    elif add_values.ndim == 2 and add_values.shape == (n, count):
        add_signal_matrix = add_values
    else:
        raise ValueError(f"add_signal must have shape ({n},) or ({n}, {count})")
    exit_values = signal_values if exit_signal is None else np.asarray(exit_signal)
    if exit_values.ndim == 1:
        exit_signal_matrix = np.broadcast_to(exit_values[:, None], (n, count))
    elif exit_values.ndim == 2 and exit_values.shape == (n, count):
        exit_signal_matrix = exit_values
    else:
        raise ValueError(f"exit_signal must have shape ({n},) or ({n}, {count})")
    exec_tf = str(market["exec_tf"][0])
    hold_bars = np.asarray([max(1, int(round(float(config["hold_hours"]) * 60 / TF_MINUTES[exec_tf]))) for config in configs], dtype=np.int64)
    intervals = np.asarray([float(config["interval_pct"]) for config in configs], dtype=float)
    multipliers = np.asarray([float(config["multiplier"]) for config in configs], dtype=float)
    max_adds = np.asarray([int(config["max_adds"]) for config in configs], dtype=np.int64)
    tp_pcts = np.asarray([float(config["tp_pct"]) for config in configs], dtype=float)
    stop_pcts = np.asarray([float(config["stop_pct"]) for config in configs], dtype=float)
    opposite_bars = np.asarray([int(config["opposite_bars"]) for config in configs], dtype=np.int64)
    times = market["times"]
    open_ = market["open"]
    high = market["high"]
    low = market["low"]
    close = market["close"]
    horizon = horizon_bars(exec_tf)

    active = np.zeros(count, dtype=bool)
    side = np.zeros(count, dtype=np.int8)
    pending_entry = np.zeros(count, dtype=np.int8)
    pending_exit = np.zeros(count, dtype=np.int8)
    pending_add = np.zeros(count, dtype=bool)
    pending_level = np.zeros(count, dtype=np.int64)
    cooldown_until = np.full(count, start_index, dtype=np.int64)
    entry_index = np.full(count, -1, dtype=np.int64)
    signal_index = np.full(count, -1, dtype=np.int64)
    qty = np.zeros(count, dtype=float)
    cost_basis = np.zeros(count, dtype=float)
    entry_notional = np.zeros(count, dtype=float)
    entry_fees = np.zeros(count, dtype=float)
    initial_raw = np.zeros(count, dtype=float)
    add_count = np.zeros(count, dtype=np.int64)
    max_notional = np.zeros(count, dtype=float)
    max_adverse = np.zeros(count, dtype=float)
    fills: list[list[dict[str, Any]]] = [[] for _ in range(count)]
    trades: list[list[dict[str, Any]]] = [[] for _ in range(count)]

    def add_fill(indices: np.ndarray, raw_prices: np.ndarray, index: int, levels: np.ndarray) -> None:
        for column in indices.tolist():
            level = int(levels[column])
            raw_price = float(raw_prices[column])
            current_side = int(side[column])
            # Level 1 is the same 6U as the initial entry; growth starts at
            # level 2, matching the supplied position table.
            notional = INITIAL_NOTIONAL * (float(multipliers[column]) ** max(level - 1, 0))
            fill_qty = notional / max(raw_price, 1e-12)
            exec_price = entry_exec_price(raw_price, current_side)
            fee = FEE_SIDE * abs(exec_price * fill_qty)
            qty[column] += fill_qty
            cost_basis[column] += exec_price * fill_qty
            entry_notional[column] += abs(exec_price * fill_qty)
            entry_fees[column] += fee
            add_count[column] = level
            max_notional[column] = max(max_notional[column], entry_notional[column])
            correct = bool(index + horizon < n and current_side * (close[index + horizon] / close[index] - 1.0) > 0.0)
            fills[column].append({
                "level": level,
                "index": int(index),
                "time": int(times[index]),
                "raw_price": raw_price,
                "exec_price": float(exec_price),
                "qty": float(fill_qty),
                "notional": float(abs(exec_price * fill_qty)),
                "signal_correct_1h": correct,
            })

    def open_positions(mask: np.ndarray, index: int) -> None:
        indices = np.flatnonzero(mask)
        if len(indices) == 0:
            return
        raw_prices = np.full(count, float(open_[index]), dtype=float)
        side[indices] = pending_entry[indices]
        entry_index[indices] = index
        signal_index[indices] = np.maximum(start_index, index - 1)
        initial_raw[indices] = float(open_[index])
        qty[indices] = 0.0
        cost_basis[indices] = 0.0
        entry_notional[indices] = 0.0
        entry_fees[indices] = 0.0
        add_count[indices] = 0
        max_notional[indices] = 0.0
        max_adverse[indices] = 0.0
        for column in indices.tolist():
            fills[column] = []
        active[indices] = True
        pending_entry[indices] = 0
        levels = np.zeros(count, dtype=np.int64)
        add_fill(indices, raw_prices, index, levels)

    def close_positions(mask: np.ndarray, raw_prices: np.ndarray, index: int, reason: str) -> None:
        indices = np.flatnonzero(mask)
        if len(indices) == 0:
            return
        for column in indices.tolist():
            current_side = int(side[column])
            raw_exit = float(raw_prices[column])
            exit_price = exit_exec_price(raw_exit, current_side)
            gross = sum(current_side * (exit_price - float(fill["exec_price"])) * float(fill["qty"]) for fill in fills[column])
            pnl = gross - float(entry_fees[column]) - FEE_SIDE * abs(exit_price * qty[column])
            trades[column].append({
                "symbol": symbol,
                "side": current_side,
                "signal_index": int(signal_index[column]),
                "entry_index": int(entry_index[column]),
                "entry_time": int(times[entry_index[column]]),
                "exit_index": int(index),
                "exit_time": int(times[index]),
                "exit_raw": raw_exit,
                "exit_exec": float(exit_price),
                "exit_reason": reason,
                "pnl_usdt": float(pnl),
                "net_return_pct": float(100.0 * pnl / max(entry_notional[column], 1e-12)),
                "complete": True,
                "qty": float(qty[column]),
                "entry_notional": float(entry_notional[column]),
                "entry_fees": float(entry_fees[column]),
                "add_count": int(add_count[column]),
                "max_notional": float(max_notional[column]),
                "max_adverse_pct": float(max_adverse[column]),
                "fills": list(fills[column]),
            })
        active[indices] = False
        pending_entry[indices] = 0
        pending_exit[indices] = 0
        pending_add[indices] = False
        cooldown_until[indices] = index + 1

    for index in range(start_index, end_index):
        open_positions((~active) & (pending_entry != 0) & (index > cooldown_until), index)
        # An opposite-signal exit is actionable at the next candle open.  It
        # must be processed before the current candle's range checks, and a
        # newly created pending_exit below must wait for the next iteration.
        close_positions(active & (pending_exit != 0), np.full(count, float(open_[index])), index, "opposite_signal")

        # In the strict path model, a pending adverse add must not be filled
        # when the next open has already crossed the old position's stop (or
        # target).  The legacy DCA screen keeps its original behavior unless
        # this opt-in flag is requested, so existing result folders remain
        # reproducible.
        if strict_pending_add:
            pending_indices = np.flatnonzero(active & pending_add)
            if len(pending_indices):
                averages = cost_basis / np.maximum(qty, 1e-12)
                stops = averages * (1.0 - stop_pcts * side)
                targets = averages * (1.0 + tp_pcts * side)
                open_price = float(open_[index])
                stop_gap = np.where(side == 1, open_price <= stops, open_price >= stops)
                target_gap = np.where(side == 1, open_price >= targets, open_price <= targets)
                strict_stop = active & pending_add & stop_gap
                strict_target = active & pending_add & ~strict_stop & target_gap
                close_positions(strict_stop, np.full(count, open_price), index, "stop")
                close_positions(strict_target, np.full(count, open_price), index, "target")

        pending_indices = np.flatnonzero(active & pending_add)
        if len(pending_indices):
            levels = pending_level.copy()
            level_prices = initial_raw * (1.0 - intervals * levels * side)
            still_through = np.where(side == 1, float(open_[index]) <= level_prices, float(open_[index]) >= level_prices)
            add_fill(pending_indices[still_through[pending_indices]], np.full(count, float(open_[index])), index, levels)
            pending_add[pending_indices] = False

        active_indices = np.flatnonzero(active)
        if len(active_indices):
            averages = cost_basis / np.maximum(qty, 1e-12)
            adverse_price = np.where(side == 1, float(low[index]), float(high[index]))
            adverse = side * (adverse_price / np.maximum(averages, 1e-12) - 1.0) * 100.0
            max_adverse[active_indices] = np.minimum(max_adverse[active_indices], adverse[active_indices])
            targets = averages * (1.0 + tp_pcts * side)
            stops = averages * (1.0 - stop_pcts * side)
            open_price = float(open_[index])
            stop_gap = np.where(side == 1, open_price <= stops, open_price >= stops)
            target_gap = np.where(side == 1, open_price >= targets, open_price <= targets)
            stop_hit = stop_gap | np.where(side == 1, float(low[index]) <= stops, float(high[index]) >= stops)
            target_hit = target_gap | np.where(side == 1, float(high[index]) >= targets, float(low[index]) <= targets)
            stop_mask = active & stop_hit
            stop_prices = np.where(stop_gap, open_price, stops)
            close_positions(stop_mask, stop_prices, index, "stop")
            target_mask = active & ~stop_mask & target_hit
            target_prices = np.where(target_gap, open_price, targets)
            close_positions(target_mask, target_prices, index, "target")

            timeout_mask = active & ~stop_mask & ~target_mask & ((index - entry_index) >= hold_bars)
            close_positions(timeout_mask, np.full(count, float(close[index])), index, "timeout")

            still_active = np.flatnonzero(active)
            if len(still_active):
                # The grid uses opposite_bars 0 or 2.  Keep the general
                # branch for reproducibility if another value is added later.
                for column in still_active.tolist():
                    opposite_n = int(opposite_bars[column])
                    if opposite_n > 0 and index >= opposite_n - 1:
                        recent = exit_signal_matrix[index - opposite_n + 1 : index + 1, column]
                        if len(recent) == opposite_n and bool(np.all(recent == -int(side[column]))):
                            pending_exit[column] = 1
                    if pending_exit[column] == 0 and int(add_count[column]) < int(max_adds[column]) and int(add_signal_matrix[index, column]) == int(side[column]) and index + 1 < end_index:
                        next_level = int(add_count[column]) + 1
                        level_price = initial_raw[column] * (1.0 - intervals[column] * next_level * int(side[column]))
                        touched = float(low[index]) <= level_price if int(side[column]) == 1 else float(high[index]) >= level_price
                        if touched:
                            pending_add[column] = True
                            pending_level[column] = next_level

        if index + 1 < end_index:
            new_entries = (~active) & (pending_exit == 0) & ~pending_add & (index >= cooldown_until) & (signal_matrix[index] != 0)
            pending_entry[new_entries] = signal_matrix[index, new_entries]

    return {config["name"]: trades[index] for index, config in enumerate(configs)}


def signal_stats(signal: np.ndarray, close: np.ndarray, start: int, end: int, horizon: int) -> dict[str, Any]:
    index = np.flatnonzero((np.arange(len(signal)) >= start) & (np.arange(len(signal)) < end) & (signal != 0) & (np.arange(len(signal)) + horizon < len(close)))
    if len(index) == 0:
        return {"signals": 0, "correct": 0, "accuracy_pct": 0.0}
    future = signal[index] * (close[index + horizon] / close[index] - 1.0)
    correct = int((future > 0.0).sum())
    return {"signals": int(len(index)), "correct": correct, "accuracy_pct": float(100.0 * correct / len(index))}


def add_trade_metadata(trades: Iterable[dict[str, Any]], exec_tf: str, signal_name: str) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for trade in trades:
        item = dict(trade)
        item["exec_tf"] = exec_tf
        item["signal_name"] = signal_name
        item["fills_json"] = json.dumps(item.pop("fills"), separators=(",", ":"))
        output.append(item)
    return output


def parse_fills(trade: dict[str, Any]) -> list[dict[str, Any]]:
    value = trade.get("fills_json", "[]")
    return json.loads(value) if isinstance(value, str) else value


def run_lengths(errors: list[bool]) -> dict[str, Any]:
    lengths: list[int] = []
    current = 0
    for error in errors:
        if error:
            current += 1
        elif current:
            lengths.append(current)
            current = 0
    if current:
        lengths.append(current)
    total = max(len(lengths), 1)
    return {
        "max_run": int(max(lengths) if lengths else 0),
        "run_count": int(len(lengths)),
        "p_ge_2_pct": float(100.0 * sum(x >= 2 for x in lengths) / total) if lengths else 0.0,
        "p_ge_3_pct": float(100.0 * sum(x >= 3 for x in lengths) / total) if lengths else 0.0,
        "p_ge_4_pct": float(100.0 * sum(x >= 4 for x in lengths) / total) if lengths else 0.0,
        "p_ge_5_pct": float(100.0 * sum(x >= 5 for x in lengths) / total) if lengths else 0.0,
        "p_ge_6_pct": float(100.0 * sum(x >= 6 for x in lengths) / total) if lengths else 0.0,
    }


def summarize_trades(trades: list[dict[str, Any]], phase_start: float, phase_end: float) -> dict[str, Any]:
    selected = [
        trade for trade in trades
        if trade.get("complete", False)
        and phase_start <= float(trade["entry_phase"]) < phase_end
        and float(trade["exit_phase"]) <= phase_end
    ]
    if not selected:
        return {
            "trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_pnl_usdt": 0.0,
            "mean_pnl_usdt": 0.0, "profit_factor": 0.0, "max_drawdown_usdt": 0.0,
            "avg_adds": 0.0, "max_adds": 0, "full_max_add_pct": 0.0,
            "target_exit_pct": 0.0, "stop_exit_pct": 0.0, "timeout_exit_pct": 0.0,
            "opposite_exit_pct": 0.0, "avg_entry_notional": 0.0, "max_entry_notional": 0.0,
            "worst_return_pct": 0.0, "p05_return_pct": 0.0, "max_adverse_pct": 0.0,
            "level_signal_accuracy_pct": 0.0, "raw_fill_signals": 0,
            "loss_run_max": 0, "loss_p_ge_2_pct": 0.0, "loss_p_ge_3_pct": 0.0,
            "loss_p_ge_4_pct": 0.0, "loss_p_ge_5_pct": 0.0, "loss_p_ge_6_pct": 0.0,
            "fill_error_run_max": 0, "fill_error_p_ge_2_pct": 0.0, "fill_error_p_ge_3_pct": 0.0,
            "fill_error_p_ge_4_pct": 0.0, "fill_error_p_ge_5_pct": 0.0, "fill_error_p_ge_6_pct": 0.0,
            "max_active_notional": 0.0,
        }
    selected.sort(key=lambda item: int(item["exit_time"]))
    pnl = np.asarray([float(trade["pnl_usdt"]) for trade in selected], dtype=float)
    returns = np.asarray([float(trade["net_return_pct"]) for trade in selected], dtype=float)
    positive = pnl > 0
    gains = float(pnl[positive].sum()) if positive.any() else 0.0
    losses = float(pnl[~positive].sum()) if (~positive).any() else 0.0
    equity = np.r_[0.0, np.cumsum(pnl)]
    drawdown = float(np.max(np.maximum.accumulate(equity) - equity))
    loss_runs = run_lengths([not bool(value) for value in positive])

    fill_errors: list[bool] = []
    level_total: defaultdict[int, int] = defaultdict(int)
    level_correct: defaultdict[int, int] = defaultdict(int)
    for trade in selected:
        for fill in parse_fills(trade):
            level = int(fill["level"])
            level_total[level] += 1
            if bool(fill.get("signal_correct_1h", False)):
                level_correct[level] += 1
                fill_errors.append(False)
            else:
                fill_errors.append(True)
    fill_runs = run_lengths(fill_errors)
    level_accuracy = 100.0 * sum(level_correct.values()) / max(sum(level_total.values()), 1)

    # Approximate active capital from completed trades' peak notional.  This is
    # intentionally a required-capital metric, not a claim that every trade
    # can use the same account balance simultaneously.
    active_events: list[tuple[int, int, float]] = []
    for trade in selected:
        notional = float(trade["max_notional"])
        active_events.append((int(trade["entry_time"]), 1, notional))
        active_events.append((int(trade["exit_time"]), -1, notional))
    active_events.sort(key=lambda item: (item[0], item[1]))
    active = 0.0
    max_active = 0.0
    for _, sign, notional in active_events:
        active += sign * notional
        max_active = max(max_active, active)

    result = {
        "trades": int(len(selected)),
        "wins": int(positive.sum()),
        "win_rate_pct": float(100.0 * positive.mean()),
        "net_pnl_usdt": float(pnl.sum()),
        "mean_pnl_usdt": float(pnl.mean()),
        "profit_factor": float(gains / abs(losses)) if losses < 0 else float("inf"),
        "max_drawdown_usdt": drawdown,
        "avg_adds": float(np.mean([int(trade["add_count"]) for trade in selected])),
        "max_adds": int(max(int(trade["add_count"]) for trade in selected)),
        "full_max_add_pct": float(100.0 * sum(int(trade["add_count"]) >= 5 for trade in selected) / len(selected)),
        "target_exit_pct": float(100.0 * sum(trade["exit_reason"] == "target" for trade in selected) / len(selected)),
        "stop_exit_pct": float(100.0 * sum(trade["exit_reason"] == "stop" for trade in selected) / len(selected)),
        "timeout_exit_pct": float(100.0 * sum(trade["exit_reason"] == "timeout" for trade in selected) / len(selected)),
        "opposite_exit_pct": float(100.0 * sum(trade["exit_reason"] == "opposite_signal" for trade in selected) / len(selected)),
        "avg_entry_notional": float(np.mean([float(trade["entry_notional"]) for trade in selected])),
        "max_entry_notional": float(max(float(trade["max_notional"]) for trade in selected)),
        "worst_return_pct": float(returns.min()),
        "p05_return_pct": float(np.quantile(returns, 0.05)),
        "max_adverse_pct": float(min(float(trade["max_adverse_pct"]) for trade in selected)),
        "level_signal_accuracy_pct": float(level_accuracy),
        "raw_fill_signals": int(sum(level_total.values())),
        "loss_run_max": loss_runs["max_run"],
        "loss_p_ge_2_pct": loss_runs["p_ge_2_pct"],
        "loss_p_ge_3_pct": loss_runs["p_ge_3_pct"],
        "loss_p_ge_4_pct": loss_runs["p_ge_4_pct"],
        "loss_p_ge_5_pct": loss_runs["p_ge_5_pct"],
        "loss_p_ge_6_pct": loss_runs["p_ge_6_pct"],
        "fill_error_run_max": fill_runs["max_run"],
        "fill_error_p_ge_2_pct": fill_runs["p_ge_2_pct"],
        "fill_error_p_ge_3_pct": fill_runs["p_ge_3_pct"],
        "fill_error_p_ge_4_pct": fill_runs["p_ge_4_pct"],
        "fill_error_p_ge_5_pct": fill_runs["p_ge_5_pct"],
        "fill_error_p_ge_6_pct": fill_runs["p_ge_6_pct"],
        "max_active_notional": float(max_active),
    }
    for level in range(6):
        result[f"level{level}_fills"] = int(level_total[level])
        result[f"level{level}_accuracy_pct"] = float(100.0 * level_correct[level] / max(level_total[level], 1))
    return result


def empty_signal_stats() -> dict[str, int]:
    return {"signals": 0, "correct": 0}


def accumulate_signal_stats(total: dict[str, int], part: dict[str, Any]) -> None:
    total["signals"] += int(part["signals"])
    total["correct"] += int(part["correct"])


def annotate_trades(trades: list[dict[str, Any]], n: int, exec_tf: str, signal_name: str) -> list[dict[str, Any]]:
    output = add_trade_metadata(trades, exec_tf, signal_name)
    for trade in output:
        trade["entry_phase"] = float(trade["entry_index"]) / max(n, 1)
        trade["exit_phase"] = float(trade["exit_index"]) / max(n, 1)
    return output


def evaluate_signal_screen(symbols: list[str], models: dict[tuple[str, float], Any]) -> tuple[pd.DataFrame, dict[tuple[str, str], list[dict[str, Any]]]]:
    specs: list[tuple[str, str, dict[str, Any]]] = []
    for exec_tf in ("3m", "5m"):
        for rule in RULE_SPECS:
            specs.append((exec_tf, rule["name"], rule))
        for threshold in MODEL_THRESHOLDS:
            if (exec_tf, threshold) in models:
                specs.append((exec_tf, f"lgbm_q{threshold:.2f}", {"family": "lgbm", "threshold": threshold}))
    trades_by_spec: dict[tuple[str, str], list[dict[str, Any]]] = { (tf, name): [] for tf, name, _ in specs }
    signal_counts: dict[tuple[str, str], dict[str, int]] = {key: empty_signal_stats() for key in trades_by_spec}
    for exec_tf in ("3m", "5m"):
        tf_specs = [(name, spec) for tf, name, spec in specs if tf == exec_tf]
        for count, symbol in enumerate(symbols, start=1):
            market = load_market(symbol, exec_tf)
            n = len(market["close"])
            dev_end = int(n * DEVELOPMENT_FRACTION)
            for signal_name, spec in tf_specs:
                if spec["family"] == "lgbm":
                    signal = model_signal(market, models[(exec_tf, float(spec["threshold"]))], float(spec["threshold"]))
                else:
                    signal = rule_signal(market, spec)
                part_stats = signal_stats(signal, market["close"], int(n * 0.20), dev_end, horizon_bars(exec_tf))
                accumulate_signal_stats(signal_counts[(exec_tf, signal_name)], part_stats)
                raw_trades = simulate_symbol(symbol, market, signal, BASE_DCA, 0, dev_end)
                trades_by_spec[(exec_tf, signal_name)].extend(annotate_trades(raw_trades, n, exec_tf, signal_name))
            if count % 25 == 0 or count == len(symbols):
                print(f"screened {exec_tf} {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    for (exec_tf, signal_name), trades in trades_by_spec.items():
        fold1 = summarize_trades(trades, 0.20, 0.375)
        fold2 = summarize_trades(trades, 0.375, 0.50)
        stats = signal_counts[(exec_tf, signal_name)]
        row: dict[str, Any] = {
            "exec_tf": exec_tf,
            "signal_name": signal_name,
            "dca_screen": BASE_DCA["name"],
            "fold_count": 2,
            "mean_win_rate_pct": (fold1["win_rate_pct"] + fold2["win_rate_pct"]) / 2.0,
            "min_win_rate_pct": min(fold1["win_rate_pct"], fold2["win_rate_pct"]),
            "mean_net_pnl_usdt": (fold1["net_pnl_usdt"] + fold2["net_pnl_usdt"]) / 2.0,
            "min_net_pnl_usdt": min(fold1["net_pnl_usdt"], fold2["net_pnl_usdt"]),
            "mean_drawdown_usdt": (fold1["max_drawdown_usdt"] + fold2["max_drawdown_usdt"]) / 2.0,
            "max_drawdown_usdt": max(fold1["max_drawdown_usdt"], fold2["max_drawdown_usdt"]),
            "min_trades": min(fold1["trades"], fold2["trades"]),
            "mean_trades": (fold1["trades"] + fold2["trades"]) / 2.0,
            "signal_accuracy_pct": 100.0 * stats["correct"] / max(stats["signals"], 1),
            "signal_count": stats["signals"],
        }
        row["frequency_ok"] = row["min_trades"] >= MIN_TRADES_PER_FOLD
        row["accuracy_ok"] = row["min_win_rate_pct"] >= 70.0
        row["positive_ok"] = row["min_net_pnl_usdt"] > 0.0
        row["risk_score"] = row["min_net_pnl_usdt"] - 0.25 * row["max_drawdown_usdt"]
        rows.append({**row, "fold1": fold1, "fold2": fold2})
    table_rows = []
    for row in rows:
        flat = {key: value for key, value in row.items() if not isinstance(value, dict)}
        table_rows.append(flat)
    table = pd.DataFrame(table_rows)
    table.to_csv(OUT / "signal_screen_development.csv", index=False)
    feasible = table[table.frequency_ok & table.accuracy_ok]
    if feasible.empty:
        feasible = table[table.frequency_ok] if not table[table.frequency_ok].empty else table
    # Keep a small, predeclared shortlist for the more expensive DCA sweep.
    # Two risk-ranked and two accuracy-ranked candidates are enough to compare
    # rule, timeframe and model families without turning the second search
    # into a large multiple-testing exercise.
    top = pd.concat(
        [feasible.sort_values(["risk_score", "min_net_pnl_usdt"], ascending=False).head(2), feasible.sort_values(["min_win_rate_pct", "signal_accuracy_pct"], ascending=False).head(2)],
        ignore_index=True,
    ).drop_duplicates(["exec_tf", "signal_name"])
    top_keys = [(str(row.exec_tf), str(row.signal_name)) for row in top.itertuples()]
    selected_trades = {key: trades_by_spec[key] for key in top_keys}
    top.to_csv(OUT / "selected_signal_candidates.csv", index=False)
    return top, selected_trades


def evaluate_dca_grid(
    symbols: list[str],
    signal_candidates: pd.DataFrame,
    models: dict[tuple[str, float], Any],
) -> tuple[pd.DataFrame, dict[tuple[str, str, str], list[dict[str, Any]]]]:
    candidate_keys = [(str(row.exec_tf), str(row.signal_name)) for row in signal_candidates.itertuples()]
    candidate_specs: dict[tuple[str, str], dict[str, Any]] = {}
    for exec_tf, signal_name in candidate_keys:
        if signal_name.startswith("lgbm_q"):
            threshold = float(signal_name.replace("lgbm_q", ""))
            candidate_specs[(exec_tf, signal_name)] = {"family": "lgbm", "threshold": threshold}
        else:
            candidate_specs[(exec_tf, signal_name)] = next(spec for spec in RULE_SPECS if spec["name"] == signal_name)
    trades_by_config: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for exec_tf, signal_name in candidate_keys:
        for dca in DCA_GRID:
            trades_by_config[(exec_tf, signal_name, dca["name"])] = []

    for exec_tf, signal_name in candidate_keys:
        spec = candidate_specs[(exec_tf, signal_name)]
        for count, symbol in enumerate(symbols, start=1):
            market = load_market(symbol, exec_tf)
            n = len(market["close"])
            dev_end = int(n * DEVELOPMENT_FRACTION)
            if spec["family"] == "lgbm":
                signal = model_signal(market, models[(exec_tf, float(spec["threshold"]))], float(spec["threshold"]))
            else:
                signal = rule_signal(market, spec)
            batch = simulate_symbol_batch(symbol, market, signal, DCA_GRID, 0, dev_end)
            for dca in DCA_GRID:
                trades_by_config[(exec_tf, signal_name, dca["name"])].extend(annotate_trades(batch[dca["name"]], n, exec_tf, signal_name))
            if count % 25 == 0 or count == len(symbols):
                print(f"DCA grid {exec_tf}/{signal_name} {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    for (exec_tf, signal_name, dca_name), trades in trades_by_config.items():
        dca = next(config for config in DCA_GRID if config["name"] == dca_name)
        fold1 = summarize_trades(trades, 0.20, 0.375)
        fold2 = summarize_trades(trades, 0.375, 0.50)
        row: dict[str, Any] = {
            "exec_tf": exec_tf,
            "signal_name": signal_name,
            "dca_name": dca_name,
            **{f"param_{key}": value for key, value in dca.items() if key != "name"},
            "mean_win_rate_pct": (fold1["win_rate_pct"] + fold2["win_rate_pct"]) / 2.0,
            "min_win_rate_pct": min(fold1["win_rate_pct"], fold2["win_rate_pct"]),
            "mean_net_pnl_usdt": (fold1["net_pnl_usdt"] + fold2["net_pnl_usdt"]) / 2.0,
            "min_net_pnl_usdt": min(fold1["net_pnl_usdt"], fold2["net_pnl_usdt"]),
            "mean_drawdown_usdt": (fold1["max_drawdown_usdt"] + fold2["max_drawdown_usdt"]) / 2.0,
            "max_drawdown_usdt": max(fold1["max_drawdown_usdt"], fold2["max_drawdown_usdt"]),
            "min_trades": min(fold1["trades"], fold2["trades"]),
            "mean_trades": (fold1["trades"] + fold2["trades"]) / 2.0,
            "mean_adds": (fold1["avg_adds"] + fold2["avg_adds"]) / 2.0,
            "min_level_accuracy_pct": min(fold1["level_signal_accuracy_pct"], fold2["level_signal_accuracy_pct"]),
            "max_loss_run": max(fold1["loss_run_max"], fold2["loss_run_max"]),
        }
        row["frequency_ok"] = row["min_trades"] >= MIN_TRADES_PER_FOLD
        row["accuracy_ok"] = row["min_win_rate_pct"] >= 70.0
        row["positive_ok"] = row["min_net_pnl_usdt"] > 0.0
        row["risk_score"] = row["min_net_pnl_usdt"] - 0.25 * row["max_drawdown_usdt"]
        rows.append(row)
    table = pd.DataFrame(rows)
    table.to_csv(OUT / "dca_grid_development.csv", index=False)
    feasible = table[table.frequency_ok & table.accuracy_ok & table.positive_ok]
    if feasible.empty:
        feasible = table[table.frequency_ok & table.accuracy_ok]
    if feasible.empty:
        feasible = table[table.frequency_ok] if not table[table.frequency_ok].empty else table
    selected = feasible.sort_values(["min_net_pnl_usdt", "risk_score", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    table["selected_for_forward"] = (
        (table.exec_tf == selected.exec_tf) & (table.signal_name == selected.signal_name) & (table.dca_name == selected.dca_name)
    )
    table.to_csv(OUT / "dca_grid_development.csv", index=False)
    return table, trades_by_config


def run_forward_selected(
    symbols: list[str],
    selected: pd.Series,
    models: dict[tuple[str, float], Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    exec_tf = str(selected.exec_tf)
    signal_name = str(selected.signal_name)
    dca_name = str(selected.dca_name)
    dca = next(config for config in DCA_GRID if config["name"] == dca_name)
    if signal_name.startswith("lgbm_q"):
        threshold = float(signal_name.replace("lgbm_q", ""))
        spec = {"family": "lgbm", "threshold": threshold}
    else:
        spec = next(config for config in RULE_SPECS if config["name"] == signal_name)
    trades: list[dict[str, Any]] = []
    signal_total = {"signals": 0, "correct": 0}
    for count, symbol in enumerate(symbols, start=1):
        market = load_market(symbol, exec_tf)
        n = len(market["close"])
        start = int(n * DEVELOPMENT_FRACTION)
        if spec["family"] == "lgbm":
            signal = model_signal(market, models[(exec_tf, float(spec["threshold"]))], float(spec["threshold"]))
        else:
            signal = rule_signal(market, spec)
        stats = signal_stats(signal, market["close"], start, n, horizon_bars(exec_tf))
        accumulate_signal_stats(signal_total, stats)
        raw_trades = simulate_symbol(symbol, market, signal, dca, start, n)
        trades.extend(annotate_trades(raw_trades, n, exec_tf, signal_name))
        if count % 25 == 0 or count == len(symbols):
            print(f"forward {exec_tf}/{signal_name} {count}/{len(symbols)}", flush=True)
    summary = summarize_trades(trades, 0.50, 1.0)
    summary["raw_signal_accuracy_pct"] = 100.0 * signal_total["correct"] / max(signal_total["signals"], 1)
    summary["raw_signal_count"] = signal_total["signals"]
    return trades, summary


def main() -> None:
    symbols = common_symbols()
    print(f"common_symbols={len(symbols)} data={DATA_ROOT}", flush=True)
    models = fit_models(symbols)
    screen, _ = evaluate_signal_screen(symbols, models)
    grid, _ = evaluate_dca_grid(symbols, screen, models)
    selected = grid[grid.selected_for_forward].iloc[0]
    print("selected development", selected.to_dict(), flush=True)
    forward_trades, forward_summary = run_forward_selected(symbols, selected, models)
    pd.DataFrame(forward_trades).drop(columns=["fills_json"], errors="ignore").to_csv(OUT / "selected_forward_trades.csv", index=False)
    result = {
        "status": "PASS",
        "study": "dca_direction_signal_research",
        "data_root": str(DATA_ROOT),
        "timeframes": list(TIMEFRAMES),
        "common_symbols": len(symbols),
        "split": {
            "development_first_half": DEVELOPMENT_FRACTION,
            "model_train_fraction": MODEL_TRAIN_FRACTION,
            "forward_second_half": 1.0 - DEVELOPMENT_FRACTION,
            "signal_horizon_minutes": SIGNAL_HORIZON_MINUTES,
        },
        "rules": list(RULE_SPECS),
        "model_thresholds": list(MODEL_THRESHOLDS),
        "dca_grid_count": len(DCA_GRID),
        "base_dca": BASE_DCA,
        "development_selected": selected.to_dict(),
        "forward_selected": forward_summary,
        "target_met": bool(forward_summary["win_rate_pct"] >= 70.0 and forward_summary["net_pnl_usdt"] > 0.0),
        "real_orders_allowed": False,
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0, "initial_notional_usdt": INITIAL_NOTIONAL},
        "notes": [
            "The second half is evaluated only after the signal family and DCA parameters are frozen on the first half.",
            "Forward statistics exclude positions that are still open at the data boundary.",
            "A DCA fill requires a closed candle to touch the next adverse grid level and the direction signal to agree; the fill is at the following open only if price is still through that level.",
            "The reported high accuracy is not liquidation safety: max active notional, max adds, adverse excursion and loss runs must also be checked.",
            "This study does not authorize real orders; a paper-trading period with exchange fills is required even if the forward test is positive.",
        ],
    }
    (OUT / "selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# 方向信号 + 五次以内分级补仓研究报告", "",
        f"共同币种：{len(symbols)}；周期：1m/3m/5m/15m；前半段用于训练与选择，后半段冻结前向。",
        f"开发期选择：`{selected.signal_name}` / `{selected.exec_tf}` / `{selected.dca_name}`。",
        f"冻结前向：交易 {forward_summary['trades']} 笔，胜率 {forward_summary['win_rate_pct']:.2f}%，净利润 {forward_summary['net_pnl_usdt']:.4f} USDT，Profit Factor {forward_summary['profit_factor']:.3f}，最大回撤 {forward_summary['max_drawdown_usdt']:.4f} USDT。",
        f"补仓：平均 {forward_summary['avg_adds']:.2f} 次，最多 {forward_summary['max_adds']} 次，最大补仓层级方向准确率 {forward_summary['level_signal_accuracy_pct']:.2f}%，最大连续亏损交易 {forward_summary['loss_run_max']} 笔。",
        f"风险：最大单笔投入名义 {forward_summary['max_entry_notional']:.4f} USDT，估计组合同时占用名义 {forward_summary['max_active_notional']:.4f} USDT，最深单笔浮亏 {forward_summary['max_adverse_pct']:.2f}%。",
        "",
        "胜率必须和净利润、最大回撤、最大补仓层级及连续错误一起判断；任何一项失控都不应直接接入实盘。",
    ]
    (OUT / "DCA_RESEARCH_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
