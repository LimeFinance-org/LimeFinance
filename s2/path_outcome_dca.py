#!/usr/bin/env python3
"""Path-aligned outcome model with conservative conditional DCA.

This is the next research iteration after ``dca_signal_research.py``.  The
earlier model classified a future close return, while the executor actually
traded a target/stop path.  That mismatch can produce a high hit rate on a
small target and still lose money.  This script trains on the event that the
specified target is reached before the specified stop, using the same
next-open, fee, slippage and stop-before-target assumptions as the simulator.

Protocol
--------
* execution timeframe is fixed at 5m; features still include completed 1m,
  3m, 5m and 15m EMA/RSI/ADX/ATR state;
* each symbol is chronological: first 20% is model fit only, 20%-50% is two
  development folds, and 50%-100% is frozen forward testing;
* path labels never look beyond the 20% model boundary;
* only a predeclared pair of path labels, three probability thresholds and a
  small DCA ladder are tested;
* an initial entry uses the model threshold; an add requires the same side at
  a stricter threshold and a completed candle touching the next level;
* an open through a stop is processed before a pending add, so a stop gap
  cannot incorrectly create an add immediately before liquidation;
* this script only writes research artifacts.  It never places orders.
"""

from __future__ import annotations

import json
import math
import pickle
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import dca_signal_research as base

try:
    from lightgbm import LGBMClassifier
except Exception:  # pragma: no cover - handled by a clear runtime error
    LGBMClassifier = None  # type: ignore[assignment,misc]


ROOT = Path(__file__).resolve().parent.parent
OUT = Path(__file__).resolve().parent / "results_path_outcome"
OUT.mkdir(parents=True, exist_ok=True)

EXEC_TF = "5m"
MODEL_TRAIN_FRACTION = 0.20
DEVELOPMENT_FRACTION = 0.50
MODEL_RANDOM_STATE = 20260812
MODEL_MAX_SAMPLES = 180_000
MIN_TRADES_PER_FOLD = 20
ADD_THRESHOLD_DELTA = 0.05

# These are declared before any result is read.  The first model is useful for
# a high-probability small target; the second has a less asymmetric objective.
# No forward result is used to alter this list.
PATH_MODEL_SPECS: tuple[dict[str, Any], ...] = (
    {"name": "path_tp1_sl5_h48", "tp_pct": 0.01, "stop_pct": 0.05, "hold_hours": 48},
    {"name": "path_tp3_sl5_h48", "tp_pct": 0.03, "stop_pct": 0.05, "hold_hours": 48},
)
MODEL_THRESHOLDS = (0.55, 0.60, 0.65)

# A compact, predeclared ladder.  The stop is deliberately wide enough for
# the advertised levels to be reachable; the earlier 5% stop + 5% grid could
# not legitimately exercise five supplements under stop-first accounting.
DCA_CONFIGS: tuple[dict[str, Any], ...] = (
    {
        "name": "noadd_tp1_sl5",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 0,
        "tp_pct": 0.01,
        "stop_pct": 0.05,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a1_i3_m1.2_tp1_sl5",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 1,
        "tp_pct": 0.01,
        "stop_pct": 0.05,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a3_i3_m1.2_tp3_sl10",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 3,
        "tp_pct": 0.03,
        "stop_pct": 0.10,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a3_i4_m1.5_tp5_sl15",
        "interval_pct": 0.04,
        "multiplier": 1.5,
        "max_adds": 3,
        "tp_pct": 0.05,
        "stop_pct": 0.15,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a5_i3_m1.5_tp5_sl20",
        "interval_pct": 0.03,
        "multiplier": 1.5,
        "max_adds": 5,
        "tp_pct": 0.05,
        "stop_pct": 0.20,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
    {
        "name": "a5_i4_m1.5_tp5_sl20",
        "interval_pct": 0.04,
        "multiplier": 1.5,
        "max_adds": 5,
        "tp_pct": 0.05,
        "stop_pct": 0.20,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
)


def path_labels(
    market: dict[str, np.ndarray],
    model_spec: dict[str, Any],
    train_end: int,
    step: int = 3,
) -> tuple[np.ndarray, np.ndarray]:
    """Return sample indices and 3-class target/neutral/stop labels.

    A sample at bar ``t`` enters at the next bar's open.  For both long and
    short paths the first event in each future candle is evaluated as
    stop-before-target when both are touched in one candle.  Ambiguous paths
    where both sides would be successful are neutralized rather than guessed.
    """
    high = np.asarray(market["high"], dtype=float)
    low = np.asarray(market["low"], dtype=float)
    open_ = np.asarray(market["open"], dtype=float)
    n = len(close := np.asarray(market["close"], dtype=float))
    hold_bars = max(1, int(round(float(model_spec["hold_hours"]) * 60 / base.TF_MINUTES[EXEC_TF])))
    train_end = min(int(train_end), n)
    first = 200
    # The last usable sample has an entry bar plus hold_bars candles inside
    # the model-fit prefix.  The two-bar margin also prevents an accidental
    # boundary sample if a vendor adds a bar at the split.
    last = min(n - hold_bars - 2, train_end - hold_bars - 2)
    if last < first:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int8)
    samples = np.arange(first, last + 1, max(1, int(step)), dtype=np.int64)
    entry_index = samples + 1
    entry = open_[entry_index]
    tp_pct = float(model_spec["tp_pct"])
    stop_pct = float(model_spec["stop_pct"])
    long_entry = entry * (1.0 + base.SLIP_SIDE)
    short_entry = entry * (1.0 - base.SLIP_SIDE)

    # sliding_window_view keeps this operation in compiled NumPy code while
    # bounding temporary memory to roughly sample_count x hold_bars.
    high_windows = np.lib.stride_tricks.sliding_window_view(high, hold_bars)[entry_index]
    low_windows = np.lib.stride_tricks.sliding_window_view(low, hold_bars)[entry_index]

    long_target = long_entry * (1.0 + tp_pct)
    long_stop = long_entry * (1.0 - stop_pct)
    short_target = short_entry * (1.0 - tp_pct)
    short_stop = short_entry * (1.0 + stop_pct)

    long_target_hit = high_windows >= long_target[:, None]
    long_stop_hit = low_windows <= long_stop[:, None]
    short_target_hit = low_windows <= short_target[:, None]
    short_stop_hit = high_windows >= short_stop[:, None]

    def first_hit(mask: np.ndarray) -> np.ndarray:
        any_hit = mask.any(axis=1)
        first_hit_index = np.argmax(mask, axis=1).astype(np.int64)
        return np.where(any_hit, first_hit_index, hold_bars + 1)

    long_success = first_hit(long_target_hit) < first_hit(long_stop_hit)
    short_success = first_hit(short_target_hit) < first_hit(short_stop_hit)
    labels = np.ones(len(samples), dtype=np.int8)
    labels[long_success & ~short_success] = 2
    labels[short_success & ~long_success] = 0
    # Both sides reaching their target before their own stop is a path that is
    # not safely directional; leaving it neutral is less optimistic.
    labels[long_success & short_success] = 1
    valid = np.asarray(market["valid"], dtype=bool)[samples]
    finite = np.isfinite(entry) & valid
    return samples[finite], labels[finite]


def collect_training(
    symbols: list[str],
    model_spec: dict[str, Any],
    max_samples: int = MODEL_MAX_SAMPLES,
) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(MODEL_RANDOM_STATE + int(round(float(model_spec["tp_pct"]) * 1000)))
    x_parts: list[np.ndarray] = []
    y_parts: list[np.ndarray] = []
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        train_end = int(len(market["close"]) * MODEL_TRAIN_FRACTION)
        sample_index, labels = path_labels(market, model_spec, train_end)
        if len(sample_index):
            x = base.model_matrix(market)[sample_index]
            finite = np.isfinite(x).all(axis=1)
            x_parts.append(x[finite])
            y_parts.append(labels[finite])
        if count % 25 == 0 or count == len(symbols):
            print(f"path labels {model_spec['name']} {count}/{len(symbols)}", flush=True)
    if not x_parts:
        raise RuntimeError(f"no training samples for {model_spec['name']}")
    x_all = np.vstack(x_parts)
    y_all = np.concatenate(y_parts)
    if len(y_all) > max_samples:
        chosen = rng.choice(len(y_all), size=max_samples, replace=False)
        x_all = x_all[chosen]
        y_all = y_all[chosen]
    return x_all, y_all


def fit_path_models(symbols: list[str]) -> dict[str, Any]:
    if LGBMClassifier is None:
        raise RuntimeError("LightGBM is required for the path-outcome experiment")
    models: dict[str, Any] = {}
    metadata: dict[str, Any] = {
        "execution_tf": EXEC_TF,
        "model_train_fraction": MODEL_TRAIN_FRACTION,
        "development_fraction": DEVELOPMENT_FRACTION,
        "model_specs": list(PATH_MODEL_SPECS),
        "feature_names": list(base.MODEL_FEATURE_NAMES) + ["log_quote_vol"],
    }
    for spec in PATH_MODEL_SPECS:
        x_train, y_train = collect_training(symbols, spec)
        counts = np.bincount(y_train, minlength=3).astype(float)
        weights = len(y_train) / np.maximum(3.0 * counts, 1.0)
        sample_weight = weights[y_train]
        model = LGBMClassifier(
            objective="multiclass",
            num_class=3,
            n_estimators=220,
            learning_rate=0.035,
            num_leaves=15,
            max_depth=4,
            min_child_samples=120,
            subsample=0.85,
            colsample_bytree=0.85,
            reg_lambda=4.0,
            random_state=MODEL_RANDOM_STATE + int(round(float(spec["tp_pct"]) * 1000)),
            n_jobs=-1,
            verbosity=-1,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            model.fit(x_train, y_train, sample_weight=sample_weight)
        models[str(spec["name"])] = model
        metadata.setdefault("models", {})[str(spec["name"])] = {
            "samples": int(len(y_train)),
            "class_counts": counts.astype(int).tolist(),
            "class_weights": weights.tolist(),
        }
        print(f"fitted path model {spec['name']} samples={len(y_train)} classes={counts.astype(int).tolist()}", flush=True)
    (OUT / "model_metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    with (OUT / "path_models.pkl").open("wb") as handle:
        pickle.dump(models, handle, protocol=pickle.HIGHEST_PROTOCOL)
    return models


def path_signal(market: dict[str, np.ndarray], model: Any, threshold: float) -> np.ndarray:
    x = base.model_matrix(market)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        probabilities = model.predict_proba(x)
    class_to_column = {int(value): index for index, value in enumerate(model.classes_)}
    p_short = probabilities[:, class_to_column.get(0, 0)]
    p_long = probabilities[:, class_to_column.get(2, probabilities.shape[1] - 1)]
    signal = np.zeros(len(x), dtype=np.int8)
    valid = np.asarray(market["valid"], dtype=bool)
    signal[(p_long >= threshold) & (p_long > p_short) & valid] = 1
    signal[(p_short >= threshold) & (p_short > p_long) & valid] = -1
    return signal


def _entry_price(raw_price: float, side: int) -> float:
    return base.entry_exec_price(raw_price, side)


def _fill(
    pos: dict[str, Any],
    market: dict[str, np.ndarray],
    raw_price: float,
    index: int,
    level: int,
    side: int,
    multiplier: float,
) -> None:
    notional = base.INITIAL_NOTIONAL * (float(multiplier) ** max(int(level) - 1, 0))
    qty = notional / max(float(raw_price), 1e-12)
    exec_price = _entry_price(float(raw_price), side)
    fee = base.FEE_SIDE * abs(exec_price * qty)
    pos["qty"] += qty
    pos["cost_basis"] += exec_price * qty
    pos["entry_notional"] += abs(exec_price * qty)
    pos["entry_fees"] += fee
    horizon = base.horizon_bars(EXEC_TF)
    close = market["close"]
    pos["fills"].append(
        {
            "level": int(level),
            "index": int(index),
            "time": int(market["times"][index]),
            "raw_price": float(raw_price),
            "exec_price": float(exec_price),
            "qty": float(qty),
            "notional": float(abs(exec_price * qty)),
            "signal_correct_1h": bool(
                index + horizon < len(close)
                and side * (close[index + horizon] / close[index] - 1.0) > 0.0
            ),
        }
    )
    pos["add_count"] = int(level)
    pos["max_notional"] = max(float(pos["max_notional"]), float(pos["entry_notional"]))


def _levels(pos: dict[str, Any], config: dict[str, Any]) -> tuple[float, float]:
    average = float(pos["cost_basis"]) / max(float(pos["qty"]), 1e-12)
    side = int(pos["side"])
    target = average * (1.0 + float(config["tp_pct"]) * side)
    stop = average * (1.0 - float(config["stop_pct"]) * side)
    return target, stop


def _close(pos: dict[str, Any], market: dict[str, np.ndarray], raw_exit: float, index: int, reason: str) -> dict[str, Any]:
    # base.close_trade expects the same fields and applies the shared cost
    # constants, so all research iterations use identical accounting.
    return base.close_trade(pos, float(raw_exit), int(index), reason)


def simulate_conditional_dca(
    symbol: str,
    market: dict[str, np.ndarray],
    entry_signal: np.ndarray,
    add_signal: np.ndarray,
    config: dict[str, Any],
    start_index: int,
    end_index: int,
) -> list[dict[str, Any]]:
    """Run one symbol with an entry signal and a stricter add signal.

    At each bar open, a pending stop/target is resolved before a pending add.
    This is important when an adverse gap crosses both the next grid level and
    the stop: the position exits and does not get a spurious extra fill.
    """
    n = len(market["close"])
    start_index = max(0, int(start_index))
    end_index = min(int(end_index), n)
    if end_index - start_index < 10:
        return []
    interval = float(config["interval_pct"])
    multiplier = float(config["multiplier"])
    max_adds = int(config["max_adds"])
    opposite_bars = int(config["opposite_bars"])
    hold_bars = max(1, int(round(float(config["hold_hours"]) * 60 / base.TF_MINUTES[EXEC_TF])))
    open_ = market["open"]
    high = market["high"]
    low = market["low"]
    close = market["close"]
    times = market["times"]

    position: dict[str, Any] | None = None
    pending_entry_side = 0
    pending_exit_reason: str | None = None
    pending_add_level = 0
    cooldown_until = start_index
    trades: list[dict[str, Any]] = []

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
        _fill(pos, market, raw_price, index, 0, side, multiplier)
        return pos

    def update_adverse(pos: dict[str, Any], index: int) -> None:
        side = int(pos["side"])
        average = float(pos["cost_basis"]) / max(float(pos["qty"]), 1e-12)
        adverse_price = float(low[index] if side == 1 else high[index])
        adverse = side * (adverse_price / max(average, 1e-12) - 1.0) * 100.0
        pos["max_adverse_pct"] = min(float(pos["max_adverse_pct"]), adverse)

    def resolve_bar_exit(pos: dict[str, Any], index: int) -> tuple[float, str] | None:
        target, stop = _levels(pos, config)
        side = int(pos["side"])
        open_price = float(open_[index])
        stop_gap = (side == 1 and open_price <= stop) or (side == -1 and open_price >= stop)
        target_gap = (side == 1 and open_price >= target) or (side == -1 and open_price <= target)
        stop_hit = stop_gap or ((side == 1 and float(low[index]) <= stop) or (side == -1 and float(high[index]) >= stop))
        target_hit = target_gap or ((side == 1 and float(high[index]) >= target) or (side == -1 and float(low[index]) <= target))
        if stop_hit:
            return (open_price if stop_gap else stop, "stop")
        if target_hit:
            return (open_price if target_gap else target, "target")
        return None

    for index in range(start_index, end_index):
        just_closed = False

        if position is None and pending_entry_side != 0 and index > cooldown_until:
            position = open_position(pending_entry_side, float(open_[index]), index)
            pending_entry_side = 0

        if position is not None and pending_exit_reason is not None:
            trades.append(_close(position, market, float(open_[index]), index, pending_exit_reason))
            position = None
            pending_exit_reason = None
            pending_add_level = 0
            cooldown_until = index + 1
            just_closed = True

        # A pending add is an instruction created by the prior completed bar.
        # First resolve an adverse/beneficial gap at the current open using the
        # old position.  Only if it survives may the add execute at that open.
        if position is not None and not just_closed and pending_add_level:
            before_add_exit = _levels(position, config)
            side = int(position["side"])
            open_price = float(open_[index])
            target_before, stop_before = before_add_exit
            stop_gap = (side == 1 and open_price <= stop_before) or (side == -1 and open_price >= stop_before)
            target_gap = (side == 1 and open_price >= target_before) or (side == -1 and open_price <= target_before)
            if stop_gap or target_gap:
                reason = "stop" if stop_gap else "target"
                trades.append(_close(position, market, open_price, index, reason))
                position = None
                pending_add_level = 0
                cooldown_until = index + 1
                just_closed = True
            else:
                next_level = int(pending_add_level)
                level_price = float(position["initial_raw"] * (1.0 - interval * next_level * side))
                still_through = (open_price <= level_price) if side == 1 else (open_price >= level_price)
                if still_through:
                    _fill(position, market, open_price, index, next_level, side, multiplier)
                pending_add_level = 0

        if position is not None and not just_closed:
            update_adverse(position, index)
            bar_exit = resolve_bar_exit(position, index)
            if bar_exit is not None:
                raw_exit, reason = bar_exit
                trades.append(_close(position, market, raw_exit, index, reason))
                position = None
                cooldown_until = index + 1
                pending_add_level = 0
                just_closed = True

        if position is not None and not just_closed:
            held = index - int(position["entry_index"])
            if held >= hold_bars:
                trades.append(_close(position, market, float(close[index]), index, "timeout"))
                position = None
                cooldown_until = index + 1
                pending_add_level = 0
                just_closed = True

        if position is not None and not just_closed:
            side = int(position["side"])
            if opposite_bars > 0 and index >= opposite_bars - 1:
                recent = entry_signal[index - opposite_bars + 1 : index + 1]
                if len(recent) == opposite_bars and bool(np.all(recent == -side)):
                    pending_exit_reason = "opposite_signal"
            if (
                pending_exit_reason is None
                and int(position["add_count"]) < max_adds
                and int(add_signal[index]) == side
                and index + 1 < end_index
            ):
                next_level = int(position["add_count"]) + 1
                level_price = float(position["initial_raw"] * (1.0 - interval * next_level * side))
                touched = (float(low[index]) <= level_price) if side == 1 else (float(high[index]) >= level_price)
                if touched:
                    pending_add_level = next_level

        if (
            position is None
            and pending_entry_side == 0
            and pending_exit_reason is None
            and pending_add_level == 0
            and index >= cooldown_until
            and index + 1 < end_index
            and int(entry_signal[index]) != 0
        ):
            pending_entry_side = int(entry_signal[index])

    return trades


def annotate(trades: list[dict[str, Any]], n: int, candidate_name: str) -> list[dict[str, Any]]:
    output = base.add_trade_metadata(trades, EXEC_TF, candidate_name)
    for trade in output:
        trade["entry_phase"] = float(trade["entry_index"]) / max(n, 1)
        trade["exit_phase"] = float(trade["exit_index"]) / max(n, 1)
    return output


def candidate_name(model_name: str, threshold: float, dca_name: str) -> str:
    return f"{model_name}_q{threshold:.2f}_addq{min(threshold + ADD_THRESHOLD_DELTA, 0.90):.2f}_{dca_name}"


def candidates() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for model_spec in PATH_MODEL_SPECS:
        for threshold in MODEL_THRESHOLDS:
            for dca in DCA_CONFIGS:
                result.append(
                    {
                        "name": candidate_name(str(model_spec["name"]), threshold, str(dca["name"])),
                        "model_name": str(model_spec["name"]),
                        "threshold": float(threshold),
                        "add_threshold": float(min(threshold + ADD_THRESHOLD_DELTA, 0.90)),
                        "dca": dict(dca),
                    }
                )
    return result


def flatten_result(candidate: dict[str, Any], fold1: dict[str, Any], fold2: dict[str, Any]) -> dict[str, Any]:
    min_wr = min(fold1["win_rate_pct"], fold2["win_rate_pct"])
    mean_wr = (fold1["win_rate_pct"] + fold2["win_rate_pct"]) / 2.0
    min_net = min(fold1["net_pnl_usdt"], fold2["net_pnl_usdt"])
    mean_net = (fold1["net_pnl_usdt"] + fold2["net_pnl_usdt"]) / 2.0
    max_dd = max(fold1["max_drawdown_usdt"], fold2["max_drawdown_usdt"])
    min_trades = min(fold1["trades"], fold2["trades"])
    row: dict[str, Any] = {
        "candidate": candidate["name"],
        "model_name": candidate["model_name"],
        "entry_threshold": candidate["threshold"],
        "add_threshold": candidate["add_threshold"],
        **{f"dca_{key}": value for key, value in candidate["dca"].items()},
        "fold_count": 2,
        "mean_win_rate_pct": mean_wr,
        "min_win_rate_pct": min_wr,
        "mean_net_pnl_usdt": mean_net,
        "min_net_pnl_usdt": min_net,
        "mean_drawdown_usdt": (fold1["max_drawdown_usdt"] + fold2["max_drawdown_usdt"]) / 2.0,
        "max_drawdown_usdt": max_dd,
        "min_trades": min_trades,
        "mean_trades": (fold1["trades"] + fold2["trades"]) / 2.0,
        "mean_adds": (fold1["avg_adds"] + fold2["avg_adds"]) / 2.0,
        "max_adds_observed": max(fold1["max_adds"], fold2["max_adds"]),
        "min_level_accuracy_pct": min(fold1["level_signal_accuracy_pct"], fold2["level_signal_accuracy_pct"]),
        "max_loss_run": max(fold1["loss_run_max"], fold2["loss_run_max"]),
        "frequency_ok": min_trades >= MIN_TRADES_PER_FOLD,
        "accuracy_ok": min_wr >= 70.0,
        "positive_ok": min_net > 0.0,
    }
    # Penalize the worse fold, not only the aggregate.  This makes a lucky
    # first subperiod less likely to win selection.
    row["robust_score"] = float(min_net - 0.25 * max_dd + 0.02 * (min_wr - 70.0))
    row["fold1"] = fold1
    row["fold2"] = fold2
    return row


def evaluate_development(symbols: list[str], models: dict[str, Any]) -> tuple[pd.DataFrame, dict[str, Any]]:
    specs = candidates()
    trades_by_candidate: dict[str, list[dict[str, Any]]] = {str(item["name"]): [] for item in specs}
    threshold_by_name = {str(item["name"]): item for item in specs}
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        dev_end = int(n * DEVELOPMENT_FRACTION)
        signals_by_model_threshold: dict[tuple[str, float], tuple[np.ndarray, np.ndarray]] = {}
        for model_spec in PATH_MODEL_SPECS:
            model_name = str(model_spec["name"])
            model = models[model_name]
            for threshold in MODEL_THRESHOLDS:
                entry = path_signal(market, model, float(threshold))
                add = path_signal(market, model, float(min(threshold + ADD_THRESHOLD_DELTA, 0.90)))
                signals_by_model_threshold[(model_name, float(threshold))] = (entry, add)
        # One vectorized bar walk now evaluates every model/threshold/DCA
        # column.  Each column keeps its own entry and stricter add signal;
        # the simulator scans the market bars only once.
        entry_columns: list[np.ndarray] = []
        add_columns: list[np.ndarray] = []
        batch_configs: list[dict[str, Any]] = []
        for item in specs:
            pair = (str(item["model_name"]), float(item["threshold"]))
            entry, add = signals_by_model_threshold[pair]
            entry_columns.append(entry)
            add_columns.append(add)
            config = dict(item["dca"])
            config["name"] = str(item["name"])
            batch_configs.append(config)
        batch = base.simulate_symbol_batch(
            symbol,
            market,
            np.column_stack(entry_columns),
            batch_configs,
            0,
            dev_end,
            add_signal=np.column_stack(add_columns),
            strict_pending_add=True,
        )
        for item in specs:
            name = str(item["name"])
            trades_by_candidate[name].extend(annotate(batch[name], n, name))
        if count % 25 == 0 or count == len(symbols):
            print(f"path development {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    for item in specs:
        name = str(item["name"])
        trades = trades_by_candidate[name]
        fold1 = base.summarize_trades(trades, 0.20, 0.375)
        fold2 = base.summarize_trades(trades, 0.375, 0.50)
        rows.append(flatten_result(item, fold1, fold2))
    table_rows = [{key: value for key, value in row.items() if not isinstance(value, dict)} for row in rows]
    table = pd.DataFrame(table_rows)
    table.to_csv(OUT / "development_candidates.csv", index=False)

    eligible = table[table["frequency_ok"]]
    feasible = eligible[eligible["accuracy_ok"] & eligible["positive_ok"]]
    if feasible.empty:
        feasible = eligible[eligible["positive_ok"]]
    if feasible.empty:
        feasible = eligible
    if feasible.empty:
        feasible = table
    selected_row = feasible.sort_values(
        ["robust_score", "min_net_pnl_usdt", "min_win_rate_pct"], ascending=False, kind="stable"
    ).iloc[0]
    selected_name = str(selected_row["candidate"])
    table["selected_for_forward"] = table["candidate"] == selected_name
    table.to_csv(OUT / "development_candidates.csv", index=False)
    selection = threshold_by_name[selected_name]
    selection_meta = {
        "selected": selection,
        "candidate_count": len(specs),
        "eligible_count": int(len(eligible)),
        "feasible_count": int(len(table[table["frequency_ok"] & table["accuracy_ok"] & table["positive_ok"]])),
        "selection_reason": "development_only; robust_score uses the worse of two disjoint folds",
    }
    (OUT / "selection.json").write_text(json.dumps(selection_meta, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return table, selection


def run_forward(symbols: list[str], models: dict[str, Any], selected: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    model_name = str(selected["model_name"])
    threshold = float(selected["threshold"])
    add_threshold = float(selected["add_threshold"])
    dca = dict(selected["dca"])
    model = models[model_name]
    trades: list[dict[str, Any]] = []
    signal_total = {"signals": 0, "correct": 0}
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        start = int(n * DEVELOPMENT_FRACTION)
        entry = path_signal(market, model, threshold)
        add = path_signal(market, model, add_threshold)
        stats = base.signal_stats(entry, market["close"], start, n, base.horizon_bars(EXEC_TF))
        base.accumulate_signal_stats(signal_total, stats)
        batch = base.simulate_symbol_batch(
            symbol,
            market,
            entry,
            [dca],
            start,
            n,
            add_signal=add,
            strict_pending_add=True,
        )
        raw = batch[str(dca["name"])]
        trades.extend(annotate(raw, n, str(selected["name"])))
        if count % 25 == 0 or count == len(symbols):
            print(f"path forward {count}/{len(symbols)}", flush=True)
    summary = base.summarize_trades(trades, 0.50, 1.0)
    summary["raw_signal_accuracy_pct"] = 100.0 * signal_total["correct"] / max(signal_total["signals"], 1)
    summary["raw_signal_count"] = int(signal_total["signals"])
    return trades, summary


def make_report(symbols: list[str], table: pd.DataFrame, selected: dict[str, Any], forward: dict[str, Any]) -> str:
    selected_row = table[table["selected_for_forward"]].iloc[0]
    target_met = bool(
        selected_row["accuracy_ok"]
        and selected_row["positive_ok"]
        and forward["win_rate_pct"] >= 70.0
        and forward["net_pnl_usdt"] > 0.0
    )
    selected_json = json.dumps(selected, ensure_ascii=False, indent=2, default=str)
    return f"""# 路径结果模型 + 条件补仓实验报告

## 结论

本轮不是用后半段挑参数。模型只使用每个币前 20% 的样本训练，开发区间 20%-50% 被切成两个不重叠折，先在开发区间锁定唯一候选，再把候选原样放到 50%-100% 的冻结前向区间。

`target_met`：**{str(target_met).lower()}**。即使本轮达到目标，也不能直接等同于可实盘；至少还需要新月份滚动验证、实时成交回放和资金/杠杆压力测试。

## 锁定方案

```json
{selected_json}
```

## 冻结前向结果

| 指标 | 数值 |
|---|---:|
| 完成交易数 | {forward['trades']} |
| 胜率 | {forward['win_rate_pct']:.4f}% |
| 净利润（按 6U 初始名义） | {forward['net_pnl_usdt']:.6f} U |
| Profit Factor | {forward['profit_factor']:.6f} |
| 最大回撤 | {forward['max_drawdown_usdt']:.6f} U |
| 平均补仓次数 | {forward['avg_adds']:.4f} |
| 实际最大补仓层级 | {forward['max_adds']} |
| 最深单笔路径浮亏 | {forward['max_adverse_pct']:.4f}% |
| 最大连续亏损 | {forward['loss_run_max']} |
| 原始信号数 | {forward['raw_signal_count']} |
| 原始信号方向正确率（仅方向诊断） | {forward['raw_signal_accuracy_pct']:.4f}% |

## 防过拟合与执行一致性检查

- 训练标签是“下一根开盘成交后，目标是否先于止损触发”，不是未来收盘涨跌。
- 标签的未来窗口完全限制在前 20% 内；没有用开发或前向数据训练模型。
- 多周期特征只映射已经收盘的 1m/3m/5m/15m K 线。
- 初始单和补仓均在下一根 K 线开盘成交；手续费、滑点、同一币不重叠、止损先于止盈均纳入。
- 如果下一根开盘跳过补仓位并同时穿过止损，先止损，不会伪造补仓成交。
- 代码只输出研究结果，不下真实订单。

## 文件

- `development_candidates.csv`：全部预声明候选的开发折结果。
- `selection.json`：仅由开发折选出的候选。
- `forward_summary.json`：冻结前向结果。
- `forward_trades.csv`：冻结前向逐笔成交和补仓明细。
- `path_models.pkl`：训练模型，仅用于复现实验。

样本共同币种数：`{len(symbols)}`；执行周期：`{EXEC_TF}`；补仓追加门槛固定为初始门槛再提高 `5` 个百分点。
"""


def main() -> None:
    symbols = base.common_symbols()
    print(f"common_symbols={len(symbols)} data={base.DATA_ROOT}", flush=True)
    model_file = OUT / "path_models.pkl"
    expected_names = {str(spec["name"]) for spec in PATH_MODEL_SPECS}
    models: dict[str, Any] | None = None
    if model_file.exists():
        try:
            with model_file.open("rb") as handle:
                cached = pickle.load(handle)
            if isinstance(cached, dict) and set(cached) == expected_names:
                models = cached
                print("reused cached path models", flush=True)
        except Exception as exc:  # pragma: no cover - safe fallback for stale cache
            print(f"cached model unavailable: {exc}", flush=True)
    if models is None:
        models = fit_path_models(symbols)
    table, selected = evaluate_development(symbols, models)
    print("selected development", selected, flush=True)
    trades, forward = run_forward(symbols, models, selected)
    pd.DataFrame(trades).to_csv(OUT / "forward_trades.csv", index=False)
    (OUT / "forward_summary.json").write_text(json.dumps(forward, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    report = make_report(symbols, table, selected, forward)
    (OUT / "PATH_OUTCOME_REPORT.md").write_text(report, encoding="utf-8")
    print(json.dumps({"selected": selected, "forward": forward}, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
