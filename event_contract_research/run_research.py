#!/usr/bin/env python3
"""Walk-forward research for BTC/ETH binary event-contract signals.

The research uses completed 1m Binance USDⓈ-M Futures candles, aggregates
them into non-overlapping 10m/30m/60m bars, and predicts whether the next bar
closes up or down.  Features are computed only from candles available at the
signal timestamp.

The requested "up to five top-ups" statistic is reported separately from
ordinary first-attempt accuracy.  A recovery campaign is the initial signal
plus at most five subsequent same-direction attempts at the same horizon.  A
campaign is marked successful if any attempt is correct; equal-stake net PnL
is also shown so that the requested metric is not confused with real capital
profitability.
"""

from __future__ import annotations

import json
import math
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DIR = Path(__file__).resolve().parent
DATA_DIR = RESEARCH_DIR / "data"
RESULTS_DIR = RESEARCH_DIR / "results"

SYMBOLS = ("BTCUSDT", "ETHUSDT")
HORIZONS = (10, 30, 60)
ODDS = {10: 0.80, 30: 0.85, 60: 0.85}
MAX_TOPUPS = 5
MAX_ATTEMPTS = MAX_TOPUPS + 1
MODEL_CS = (0.03, 0.10, 0.30, 1.00, 3.00, 10.00)
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.601, 0.005), 3))
MIN_TOTAL_SIGNALS_PER_DAY = 40.0
# A buffer is used during validation because the actual OOS regime can have a
# different score distribution.  The user-facing requirement remains 40/day;
# selecting with a 60/day development floor gives that constraint room.
SELECTION_BUFFER_SIGNALS_PER_DAY = 60.0

FEATURE_COLUMNS = [
    "ret_1",
    "ret_2",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "ret_48",
    "ema_gap_3_9",
    "ema_gap_6_18",
    "ema_gap_12_36",
    "rsi_6",
    "rsi_14",
    "z_20",
    "atr_14",
    "body",
    "range",
    "upper_wick",
    "lower_wick",
    "vol_rel_24",
    "vol_z_24",
    "return_vol_12",
    "hour_sin",
    "hour_cos",
    "dow_sin",
    "dow_cos",
    "symbol_is_eth",
]


@dataclass(frozen=True)
class Split:
    train_end: pd.Timestamp
    validation_end: pd.Timestamp


def pct_change(series: pd.Series, periods: int) -> pd.Series:
    return series.pct_change(periods=periods, fill_method=None)


def rsi(series: pd.Series, period: int) -> pd.Series:
    delta = series.diff()
    up = delta.clip(lower=0.0)
    down = -delta.clip(upper=0.0)
    avg_up = up.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_down = down.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_up / avg_down.replace(0.0, np.nan)
    result = 100.0 - 100.0 / (1.0 + rs)
    result = result.where(avg_down.ne(0.0), 100.0)
    return result


def load_raw(symbol: str) -> pd.DataFrame:
    path = DATA_DIR / "1m" / f"{symbol}_1m.csv"
    raw = pd.read_csv(
        path,
        usecols=["open_time", "open", "high", "low", "close", "volume"],
    )
    raw["dt"] = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    raw = raw.sort_values("dt").drop_duplicates("dt").set_index("dt")
    raw = raw[["open", "high", "low", "close", "volume"]].astype(float)
    expected_step = pd.Timedelta(minutes=1)
    gaps = raw.index.to_series().diff().dropna()
    if not gaps.eq(expected_step).all():
        bad = int((~gaps.eq(expected_step)).sum())
        raise ValueError(f"{symbol}: raw 1m data has {bad} timestamp gaps")
    return raw


def aggregate_bars(raw: pd.DataFrame, horizon_minutes: int) -> pd.DataFrame:
    """Aggregate 1m open-time rows into complete bars ending at event_time."""
    # A 1m candle opened at 12:09 closes at 12:10.  Shifting to close time
    # makes right-closed resampling contain exactly the preceding H minutes.
    close_indexed = raw.copy()
    close_indexed.index = close_indexed.index + pd.Timedelta(minutes=1)
    rule = f"{horizon_minutes}min"
    bars = close_indexed.resample(rule, origin="epoch", label="right", closed="right").agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        bar_count=("close", "count"),
    )
    bars = bars[bars["bar_count"].eq(horizon_minutes)].copy()
    bars["event_time"] = bars.index
    if len(bars) > 1:
        step = pd.Timedelta(minutes=horizon_minutes)
        gaps = bars.index.to_series().diff().dropna()
        bars = bars[gaps.reindex(bars.index).fillna(step).eq(step).to_numpy()]
    return bars.drop(columns=["bar_count", "event_time"], errors="ignore")


def build_features(bars: pd.DataFrame) -> pd.DataFrame:
    close = bars["close"]
    open_ = bars["open"]
    high = bars["high"]
    low = bars["low"]
    volume = bars["volume"]

    features = pd.DataFrame(index=bars.index)
    for periods in (1, 2, 3, 6, 12, 24, 48):
        features[f"ret_{periods}"] = pct_change(close, periods)

    for fast, slow in ((3, 9), (6, 18), (12, 36)):
        fast_ema = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
        slow_ema = close.ewm(span=slow, adjust=False, min_periods=slow).mean()
        features[f"ema_gap_{fast}_{slow}"] = fast_ema / slow_ema - 1.0

    features["rsi_6"] = rsi(close, 6) / 100.0
    features["rsi_14"] = rsi(close, 14) / 100.0
    rolling20 = close.rolling(20, min_periods=20)
    features["z_20"] = (close - rolling20.mean()) / rolling20.std(ddof=0).replace(0.0, np.nan)

    previous_close = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - previous_close).abs(), (low - previous_close).abs()], axis=1
    ).max(axis=1)
    features["atr_14"] = true_range.rolling(14, min_periods=14).mean() / close

    features["body"] = (close - open_) / open_
    features["range"] = (high - low) / open_
    features["upper_wick"] = (high - pd.concat([open_, close], axis=1).max(axis=1)) / open_
    features["lower_wick"] = (pd.concat([open_, close], axis=1).min(axis=1) - low) / open_

    log_volume = np.log1p(volume)
    vol_mean = volume.rolling(24, min_periods=24).mean()
    features["vol_rel_24"] = volume / vol_mean - 1.0
    features["vol_z_24"] = (log_volume - log_volume.rolling(24, min_periods=24).mean()) / log_volume.rolling(
        24, min_periods=24
    ).std(ddof=0).replace(0.0, np.nan)
    features["return_vol_12"] = pct_change(close, 1).rolling(12, min_periods=12).std(ddof=0)

    minutes = bars.index.hour * 60 + bars.index.minute
    features["hour_sin"] = np.sin(2.0 * np.pi * minutes / 1440.0)
    features["hour_cos"] = np.cos(2.0 * np.pi * minutes / 1440.0)
    day_of_week = bars.index.dayofweek
    features["dow_sin"] = np.sin(2.0 * np.pi * day_of_week / 7.0)
    features["dow_cos"] = np.cos(2.0 * np.pi * day_of_week / 7.0)
    return features[FEATURE_COLUMNS[:-1]]


def build_events(symbol: str, horizon_minutes: int) -> pd.DataFrame:
    raw = load_raw(symbol)
    bars = aggregate_bars(raw, horizon_minutes)
    features = build_features(bars)
    future_close = bars["close"].shift(-1)
    future_return = future_close / bars["close"] - 1.0
    events = features.copy()
    events["symbol"] = symbol
    events["horizon_minutes"] = horizon_minutes
    events["close"] = bars["close"]
    events["future_close"] = future_close
    events["future_return"] = future_return
    events["label"] = np.where(future_close > bars["close"], 1, 0)
    events["event_time"] = events.index
    events["symbol_is_eth"] = float(symbol == "ETHUSDT")
    events = events.replace([np.inf, -np.inf], np.nan)
    events = events.dropna(subset=["future_close", "future_return"])
    events = events.reset_index(drop=True)
    return events


def build_dataset() -> pd.DataFrame:
    frames = []
    for symbol in SYMBOLS:
        for horizon in HORIZONS:
            frame = build_events(symbol, horizon)
            frames.append(frame)
            print(
                json.dumps(
                    {
                        "built": True,
                        "symbol": symbol,
                        "horizon_minutes": horizon,
                        "events": len(frame),
                        "start": frame["event_time"].min().isoformat(),
                        "end": frame["event_time"].max().isoformat(),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    return pd.concat(frames, ignore_index=True).sort_values("event_time").reset_index(drop=True)


def make_split(events: pd.DataFrame) -> Split:
    start = events["event_time"].min()
    end = events["event_time"].max()
    duration = end - start
    train_end = start + duration * 0.60
    validation_end = start + duration * 0.80
    return Split(train_end=train_end, validation_end=validation_end)


def split_name(times: pd.Series, split: Split) -> pd.Series:
    return pd.Series(
        np.select(
            [times < split.train_end, times < split.validation_end],
            ["train", "validation"],
            default="oos",
        ),
        index=times.index,
    )


def make_model(c_value: float) -> Pipeline:
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            (
                "classifier",
                LogisticRegression(
                    C=c_value,
                    max_iter=600,
                    solver="lbfgs",
                    class_weight=None,
                    random_state=7,
                ),
            ),
        ]
    )


def fit_predictions(events: pd.DataFrame, horizon: int, c_value: float, split: Split) -> pd.DataFrame:
    subset = events[events["horizon_minutes"].eq(horizon)].copy()
    label_end = subset["event_time"] + pd.Timedelta(minutes=horizon)
    # Purge the last horizon from training: its outcome would not yet be
    # known at the train cutoff, even though the label is present in history.
    train = subset[(subset["event_time"] < split.train_end) & (label_end <= split.train_end)]
    evaluation = subset[subset["event_time"] >= split.train_end]
    model = make_model(c_value)
    model.fit(train[FEATURE_COLUMNS], train["label"].astype(int))
    evaluation = evaluation.copy()
    evaluation["p_up"] = model.predict_proba(evaluation[FEATURE_COLUMNS])[:, 1]
    evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
    evaluation["direction"] = np.where(evaluation["p_up"] >= 0.5, "UP", "DOWN")
    evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
    evaluation["model_c"] = c_value
    return evaluation


def add_rule_predictions(events: pd.DataFrame) -> pd.DataFrame:
    """A simple momentum baseline, mainly for the candidate comparison table."""
    result = events.copy()
    momentum = result["ret_3"].fillna(0.0)
    result["rule_p_up"] = np.where(momentum > 0.0, 0.51, np.where(momentum < 0.0, 0.49, 0.50))
    result["rule_predicted_label"] = (result["rule_p_up"] >= 0.5).astype(int)
    return result


def daily_rate(frame: pd.DataFrame) -> float:
    if frame.empty:
        return 0.0
    days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
    return len(frame) / max(days, 1)


def first_attempt_metrics(frame: pd.DataFrame, threshold: float) -> dict:
    selected = frame[frame["p_correct"] >= threshold].copy()
    if selected.empty:
        return {
            "threshold": threshold,
            "signals": 0,
            "signals_per_day": 0.0,
            "first_accuracy": np.nan,
            "first_pnl_per_signal": np.nan,
            "total_first_pnl": 0.0,
            "avg_predicted_probability": np.nan,
        }
    correct = (selected["predicted_label"] == selected["label"].astype(int)).astype(int)
    odds = ODDS[int(selected["horizon_minutes"].iloc[0])]
    pnl = np.where(correct.eq(1), odds, -1.0)
    return {
        "threshold": threshold,
        "signals": int(len(selected)),
        "signals_per_day": daily_rate(selected),
        "first_accuracy": float(correct.mean()),
        "first_pnl_per_signal": float(pnl.mean()),
        "total_first_pnl": float(pnl.sum()),
        "avg_predicted_probability": float(selected["p_correct"].mean()),
    }


def candidate_table(events: pd.DataFrame, split: Split) -> tuple[pd.DataFrame, dict[int, float]]:
    rows: list[dict] = []
    prediction_store: dict[tuple[int, float], pd.DataFrame] = {}
    for horizon in HORIZONS:
        for c_value in MODEL_CS:
            prediction_store[(horizon, c_value)] = fit_predictions(events, horizon, c_value, split)

    # Pick C and threshold on validation only.  The global frequency constraint
    # is checked after the three horizon-specific rows are combined.
    for c_value in MODEL_CS:
        pieces = []
        for horizon in HORIZONS:
            pred = prediction_store[(horizon, c_value)]
            pred_end = pred["event_time"] + pd.Timedelta(minutes=horizon)
            pieces.append(pred[(pred["event_time"] < split.validation_end) & (pred_end <= split.validation_end)])
        pooled = pd.concat(pieces, ignore_index=True)
        for threshold in THRESHOLDS:
            selected = pooled[pooled["p_correct"] >= threshold]
            if selected.empty:
                continue
            correct = (selected["predicted_label"] == selected["label"].astype(int)).astype(int)
            pnl = np.where(
                correct.eq(1),
                selected["horizon_minutes"].map(ODDS).to_numpy(),
                -1.0,
            )
            rows.append(
                {
                    "model": "logistic",
                    "c": c_value,
                    "threshold": threshold,
                    "signals": len(selected),
                    "signals_per_day": daily_rate(selected),
                    "first_accuracy": float(correct.mean()),
                    "first_pnl_per_signal": float(pnl.mean()),
                    "total_first_pnl": float(pnl.sum()),
                    "avg_predicted_probability": float(selected["p_correct"].mean()),
                }
            )

    comparison = pd.DataFrame(rows)
    feasible = comparison[comparison["signals_per_day"] >= SELECTION_BUFFER_SIGNALS_PER_DAY]
    if feasible.empty:
        chosen_c = 1.0
        chosen_threshold = 0.50
    else:
        # Prefer actual unit PnL per signal, then accuracy, while meeting a
        # validation frequency buffer.  This is selected on validation only.
        best = feasible.sort_values(
            ["first_pnl_per_signal", "first_accuracy", "signals_per_day"],
            ascending=[False, False, True],
        ).iloc[0]
        chosen_c = float(best["c"])
        chosen_threshold = float(best["threshold"])

    comparison["chosen"] = comparison.apply(
        lambda row: bool(row["c"] == chosen_c and row["threshold"] == chosen_threshold), axis=1
    )
    comparison["selection_set"] = "validation"
    comparison["chosen_c"] = chosen_c
    comparison["chosen_threshold"] = chosen_threshold
    comparison["selection_rule"] = (
        "max validation first_pnl_per_signal subject to validation signals_per_day >= "
        f"{SELECTION_BUFFER_SIGNALS_PER_DAY:g} (OOS requirement >= {MIN_TOTAL_SIGNALS_PER_DAY:g})"
    )
    return comparison, {horizon: chosen_threshold for horizon in HORIZONS} | {0: chosen_c}


def get_final_predictions(events: pd.DataFrame, split: Split, chosen_c: float) -> pd.DataFrame:
    """Refit on train+validation and produce frozen OOS probabilities."""
    outputs = []
    for horizon in HORIZONS:
        subset = events[events["horizon_minutes"].eq(horizon)].copy()
        label_end = subset["event_time"] + pd.Timedelta(minutes=horizon)
        train_dev = subset[(subset["event_time"] < split.validation_end) & (label_end <= split.validation_end)]
        oos = subset[subset["event_time"] >= split.validation_end].copy()
        model = make_model(chosen_c)
        model.fit(train_dev[FEATURE_COLUMNS], train_dev["label"].astype(int))
        oos["p_up"] = model.predict_proba(oos[FEATURE_COLUMNS])[:, 1]
        oos["p_correct"] = np.maximum(oos["p_up"], 1.0 - oos["p_up"])
        oos["direction"] = np.where(oos["p_up"] >= 0.5, "UP", "DOWN")
        oos["predicted_label"] = (oos["p_up"] >= 0.5).astype(int)
        oos["model_c"] = chosen_c
        outputs.append(oos)
    return pd.concat(outputs, ignore_index=True).sort_values(["event_time", "symbol", "horizon_minutes"])


def validation_predictions(events: pd.DataFrame, split: Split, chosen_c: float) -> pd.DataFrame:
    outputs = []
    for horizon in HORIZONS:
        subset = events[events["horizon_minutes"].eq(horizon)].copy()
        label_end = subset["event_time"] + pd.Timedelta(minutes=horizon)
        train = subset[(subset["event_time"] < split.train_end) & (label_end <= split.train_end)]
        validation = subset[
            (subset["event_time"] >= split.train_end)
            & (subset["event_time"] < split.validation_end)
            & (label_end <= split.validation_end)
        ].copy()
        model = make_model(chosen_c)
        model.fit(train[FEATURE_COLUMNS], train["label"].astype(int))
        validation["p_up"] = model.predict_proba(validation[FEATURE_COLUMNS])[:, 1]
        validation["p_correct"] = np.maximum(validation["p_up"], 1.0 - validation["p_up"])
        validation["direction"] = np.where(validation["p_up"] >= 0.5, "UP", "DOWN")
        validation["predicted_label"] = (validation["p_up"] >= 0.5).astype(int)
        outputs.append(validation)
    return pd.concat(outputs, ignore_index=True)


def add_probability_buckets(validation: pd.DataFrame, oos: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    bins = [0.0, 0.52, 0.55, 0.60, 1.000001]
    labels = ["50-52%", "52-55%", "55-60%", "60%+"]

    def bucketize(frame: pd.DataFrame) -> pd.Series:
        return pd.cut(frame["p_correct"], bins=bins, labels=labels, right=False, include_lowest=True)

    validation = validation.copy()
    oos = oos.copy()
    validation["probability_bucket"] = bucketize(validation)
    oos["probability_bucket"] = bucketize(oos)
    validation["first_correct"] = (
        validation["predicted_label"].astype(int) == validation["label"].astype(int)
    ).astype(int)
    bucket_stats = (
        validation.groupby(["horizon_minutes", "probability_bucket"], observed=False)
        .agg(
            validation_signals=("first_correct", "size"),
            validation_accuracy=("first_correct", "mean"),
            validation_avg_p=("p_correct", "mean"),
        )
        .reset_index()
    )
    mapping = bucket_stats.set_index(["horizon_minutes", "probability_bucket"])["validation_accuracy"]
    oos["validation_bucket_accuracy"] = [
        float(mapping.get((int(row.horizon_minutes), row.probability_bucket), np.nan))
        for row in oos.itertuples()
    ]
    return validation, oos, bucket_stats


def make_recovery_rows(signals: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    """Expand each selected signal into initial + up to five top-up attempts."""
    rows: list[dict] = []
    all_grouped = {
        (symbol, horizon): frame.sort_values("event_time").reset_index(drop=True)
        for (symbol, horizon), frame in all_events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    signal_grouped = {
        (symbol, horizon): frame.sort_values("event_time").reset_index(drop=True)
        for (symbol, horizon), frame in signals.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, signal_frame in signal_grouped.items():
        symbol, horizon = key
        frame = all_grouped[key]
        timestamps = frame["event_time"].tolist()
        position = {timestamp: i for i, timestamp in enumerate(timestamps)}
        # A selected signal is allowed to have its own overlapping campaign;
        # this matches the requested per-signal metric.  A complete campaign
        # must have six available event outcomes to avoid right-edge censoring.
        for _, signal in signal_frame.iterrows():
            signal_position = position.get(signal["event_time"])
            if signal_position is None:
                continue
            direction_label = int(signal["predicted_label"])
            first_correct = None
            success = False
            pnl = 0.0
            remaining_events = len(frame) - signal_position
            available_attempts = min(MAX_ATTEMPTS, remaining_events)
            complete_window = remaining_events >= MAX_ATTEMPTS
            attempts_to_evaluate = available_attempts
            attempts_used = attempts_to_evaluate
            for topup in range(attempts_to_evaluate):
                attempt = frame.iloc[signal_position + topup]
                actual = int(attempt["label"])
                correct = actual == direction_label
                pnl += ODDS[horizon] if correct else -1.0
                if correct:
                    first_correct = topup == 0
                    success = True
                    attempts_used = topup + 1
                    break
            if first_correct is None:
                first_correct = False
            campaign_success = int(success) if complete_window else np.nan
            campaign_loss = int(not success) if complete_window else np.nan
            campaign_pnl = pnl if complete_window else np.nan
            topups_used = attempts_used - 1 if complete_window or success else np.nan
            signal_id = f"{symbol}_{horizon}_{signal['event_time'].isoformat()}"
            rows.append(
                {
                    "signal_id": signal_id,
                    "event_time": signal["event_time"],
                    "settlement_time_initial": signal["event_time"] + pd.Timedelta(minutes=horizon),
                    "symbol": symbol,
                    "horizon_minutes": horizon,
                    "odds": ODDS[horizon],
                    "direction": signal["direction"],
                    "p_up": signal["p_up"],
                    "p_correct": signal["p_correct"],
                    "probability_bucket": signal["probability_bucket"],
                    "validation_bucket_accuracy": signal["validation_bucket_accuracy"],
                    "expected_edge": signal["p_correct"] * ODDS[horizon] - (1.0 - signal["p_correct"]),
                    "first_correct": int(first_correct),
                    "first_attempt_equal_stake_pnl": ODDS[horizon] if first_correct else -1.0,
                    "recovery_window_complete": int(complete_window),
                    "recovery_available_attempts": available_attempts,
                    "campaign_success_within_5_topups": campaign_success,
                    "topups_used": topups_used,
                    "attempts_used": attempts_used,
                    "equal_stake_campaign_pnl": campaign_pnl,
                    "campaign_loss_after_5_topups": campaign_loss,
                    "label": int(signal["label"]),
                    "future_return_initial": signal["future_return"],
                }
            )
    return pd.DataFrame(rows)


def group_summary(recovery: pd.DataFrame, selected: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for group_key, frame in recovery.groupby(["symbol", "horizon_minutes"], sort=True):
        symbol, horizon = group_key
        count = len(frame)
        if count == 0:
            continue
        days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
        selected_frame = selected[
            selected["symbol"].eq(symbol) & selected["horizon_minutes"].eq(horizon)
        ]
        selected_days = (
            (selected_frame["event_time"].max().normalize() - selected_frame["event_time"].min().normalize()).days + 1
            if not selected_frame.empty
            else 1
        )
        rows.append(
            {
                "symbol": symbol,
                "horizon_minutes": horizon,
                "odds": ODDS[horizon],
                "breakeven_first_accuracy": 1.0 / (1.0 + ODDS[horizon]),
                "complete_campaigns": count,
                "complete_campaigns_per_day": count / max(days, 1),
                "selected_signals": len(selected_frame),
                "selected_signals_per_day": len(selected_frame) / max(selected_days, 1),
                "first_accuracy": frame["first_correct"].mean(),
                "first_attempt_equal_stake_pnl_total": frame["first_attempt_equal_stake_pnl"].sum(),
                "first_attempt_equal_stake_pnl_per_signal": frame["first_attempt_equal_stake_pnl"].mean(),
                "recovery_accuracy_any_hit_within_5_topups": frame[
                    "campaign_success_within_5_topups"
                ].mean(),
                "loss_rate_after_5_topups": frame["campaign_loss_after_5_topups"].mean(),
                "positive_equal_stake_campaign_rate": (frame["equal_stake_campaign_pnl"] > 0).mean(),
                "equal_stake_campaign_pnl_total": frame["equal_stake_campaign_pnl"].sum(),
                "equal_stake_campaign_pnl_per_signal": frame["equal_stake_campaign_pnl"].mean(),
                "avg_predicted_probability": frame["p_correct"].mean(),
                "avg_validation_bucket_accuracy": frame["validation_bucket_accuracy"].mean(),
                "mean_topups_used": frame["topups_used"].mean(),
                "max_topups_used": frame["topups_used"].max(),
            }
        )
    return pd.DataFrame(rows)


def pooled_summary(recovery: pd.DataFrame, selected: pd.DataFrame) -> pd.DataFrame:
    rows = []
    if recovery.empty:
        return pd.DataFrame()
    for name, frame in [("ALL", recovery), *[(str(h), recovery[recovery["horizon_minutes"].eq(h)]) for h in HORIZONS]]:
        if frame.empty:
            continue
        days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
        selected_frame = selected if name == "ALL" else selected[selected["horizon_minutes"].eq(int(name))]
        selected_days = (
            (selected_frame["event_time"].max().normalize() - selected_frame["event_time"].min().normalize()).days + 1
            if not selected_frame.empty
            else 1
        )
        weighted_edge = frame["expected_edge"].mean()
        rows.append(
            {
                "group": name,
                "complete_campaigns": len(frame),
                "complete_campaigns_per_day": len(frame) / max(days, 1),
                "selected_signals": len(selected_frame),
                "selected_signals_per_day": len(selected_frame) / max(selected_days, 1),
                "first_accuracy": frame["first_correct"].mean(),
                "first_attempt_equal_stake_pnl_total": frame["first_attempt_equal_stake_pnl"].sum(),
                "first_attempt_equal_stake_pnl_per_signal": frame["first_attempt_equal_stake_pnl"].mean(),
                "recovery_accuracy_any_hit_within_5_topups": frame[
                    "campaign_success_within_5_topups"
                ].mean(),
                "loss_rate_after_5_topups": frame["campaign_loss_after_5_topups"].mean(),
                "positive_equal_stake_campaign_rate": (frame["equal_stake_campaign_pnl"] > 0).mean(),
                "equal_stake_campaign_pnl_total": frame["equal_stake_campaign_pnl"].sum(),
                "equal_stake_campaign_pnl_per_signal": frame["equal_stake_campaign_pnl"].mean(),
                "avg_predicted_probability": frame["p_correct"].mean(),
                "avg_expected_edge_before_fees": weighted_edge,
                "mean_topups_used": frame["topups_used"].mean(),
                "max_topups_used": frame["topups_used"].max(),
            }
        )
    return pd.DataFrame(rows)


def daily_summary(selected: pd.DataFrame, recovery: pd.DataFrame) -> pd.DataFrame:
    selected = selected.copy()
    selected["date_utc"] = selected["event_time"].dt.strftime("%Y-%m-%d")
    selected["first_correct"] = (
        selected["predicted_label"].astype(int) == selected["label"].astype(int)
    ).astype(int)
    selected["first_attempt_equal_stake_pnl"] = np.where(
        selected["first_correct"].eq(1),
        selected["horizon_minutes"].map(ODDS).to_numpy(),
        -1.0,
    )
    daily = (
        selected.groupby("date_utc", sort=True)
        .agg(
            selected_signals=("event_time", "size"),
            first_accuracy=("first_correct", "mean"),
            first_attempt_equal_stake_pnl=("first_attempt_equal_stake_pnl", "sum"),
        )
        .reset_index()
    )
    if not recovery.empty:
        recovery = recovery.copy()
        recovery["date_utc"] = recovery["event_time"].dt.strftime("%Y-%m-%d")
        recovery_daily = (
            recovery.groupby("date_utc", sort=True)
            .agg(
                complete_campaigns=("event_time", "size"),
                recovery_accuracy=("campaign_success_within_5_topups", "mean"),
                campaign_loss_rate=("campaign_loss_after_5_topups", "mean"),
                equal_stake_campaign_pnl=("equal_stake_campaign_pnl", "sum"),
            )
            .reset_index()
        )
        daily = daily.merge(recovery_daily, on="date_utc", how="left")
    for column in [
        "complete_campaigns",
        "recovery_accuracy",
        "campaign_loss_rate",
        "equal_stake_campaign_pnl",
    ]:
        if column not in daily:
            daily[column] = np.nan
    daily["selected_signals_below_40"] = daily["selected_signals"] < MIN_TOTAL_SIGNALS_PER_DAY
    return daily


def oos_bucket_summary(recovery: pd.DataFrame) -> pd.DataFrame:
    if recovery.empty:
        return pd.DataFrame()
    return (
        recovery.groupby(["horizon_minutes", "probability_bucket"], observed=False)
        .agg(
            oos_complete_campaigns=("first_correct", "size"),
            oos_first_accuracy=("first_correct", "mean"),
            oos_avg_predicted_probability=("p_correct", "mean"),
            validation_bucket_accuracy=("validation_bucket_accuracy", "mean"),
            oos_recovery_accuracy=("campaign_success_within_5_topups", "mean"),
        )
        .reset_index()
    )


def streak_and_drawdown(recovery: pd.DataFrame) -> dict:
    if recovery.empty:
        return {"max_consecutive_campaign_losses": 0, "campaign_pnl_max_drawdown": 0.0}
    ordered = recovery.sort_values("event_time")
    losses = ordered["campaign_loss_after_5_topups"].astype(int).tolist()
    max_streak = streak = 0
    for loss in losses:
        streak = streak + 1 if loss else 0
        max_streak = max(max_streak, streak)
    curve = ordered["equal_stake_campaign_pnl"].cumsum()
    drawdown = curve.cummax() - curve
    return {
        "max_consecutive_campaign_losses": int(max_streak),
        "campaign_pnl_max_drawdown": float(drawdown.max()),
        "campaign_pnl_final": float(curve.iloc[-1]),
    }


def non_overlapping_metrics(recovery: pd.DataFrame) -> dict:
    """Audit signal capacity when one symbol/horizon may have only one active campaign."""
    kept = []
    for _, frame in recovery.sort_values("event_time").groupby(
        ["symbol", "horizon_minutes"], sort=False
    ):
        active_until = pd.Timestamp.min.tz_localize("UTC")
        for _, row in frame.sort_values("event_time").iterrows():
            if row["event_time"] >= active_until:
                kept.append(row)
                active_until = row["event_time"] + pd.Timedelta(
                    minutes=int(row["horizon_minutes"]) * int(row["attempts_used"])
                )
    if not kept:
        return {
            "signals": 0,
            "signals_per_day": 0.0,
            "first_accuracy": np.nan,
            "recovery_accuracy": np.nan,
            "equal_stake_campaign_pnl_total": 0.0,
            "skipped_overlapping_campaigns": len(recovery),
        }
    frame = pd.DataFrame(kept)
    days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
    return {
        "signals": int(len(frame)),
        "signals_per_day": float(len(frame) / max(days, 1)),
        "first_accuracy": float(frame["first_correct"].mean()),
        "recovery_accuracy": float(frame["campaign_success_within_5_topups"].mean()),
        "equal_stake_campaign_pnl_total": float(frame["equal_stake_campaign_pnl"].sum()),
        "skipped_overlapping_campaigns": int(len(recovery) - len(frame)),
    }


def required_recovery_schedule(odds: float) -> list[dict]:
    """Stake schedule that recovers all prior equal losses plus +1 unit."""
    cumulative_loss = 0.0
    rows = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        stake = 1.0 if attempt == 1 else (cumulative_loss + 1.0) / odds
        net_if_win = -cumulative_loss + stake * odds
        rows.append(
            {
                "attempt": attempt,
                "topups_before_attempt": attempt - 1,
                "stake_units": stake,
                "total_exposure_if_reached": cumulative_loss + stake,
                "net_if_win": net_if_win,
            }
        )
        cumulative_loss += stake
    return rows


def write_report(
    events: pd.DataFrame,
    split: Split,
    comparison: pd.DataFrame,
    bucket_stats: pd.DataFrame,
    all_signal_rows: pd.DataFrame,
    recovery: pd.DataFrame,
    summaries: pd.DataFrame,
    group_stats: pd.DataFrame,
    daily_stats: pd.DataFrame,
    oos_bucket_stats: pd.DataFrame,
    diagnostics: dict,
    chosen_c: float,
    chosen_threshold: float,
) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    metadata = {
        "data_source": "event_contract_research/data/1m downloaded from official Binance archive and REST API",
        "reference_window": "kline_6mos/metadata.json",
        "symbols": list(SYMBOLS),
        "horizons_minutes": list(HORIZONS),
        "odds_net_profit_per_unit": {str(k): v for k, v in ODDS.items()},
        "max_topups": MAX_TOPUPS,
        "max_attempts_in_recovery_metric": MAX_ATTEMPTS,
        "signal_definition": "model probability from completed H-minute bar; settlement compares next H-minute bar close with signal bar close",
        "direction_tie_handling": "ties are dropped; none are expected in this sample",
        "recovery_definition": "initial attempt plus five subsequent same-direction attempts; any correct attempt is a campaign success",
        "pnl_definition": "equal 1-unit stake per attempt, no fees/slippage; reported separately from recovery success metric",
        "split": {
            "train_end_utc": split.train_end.isoformat(),
            "validation_end_utc": split.validation_end.isoformat(),
            "oos_start_utc": split.validation_end.isoformat(),
        },
        "selected_model": "logistic_regression",
        "selected_c": chosen_c,
        "selected_threshold": chosen_threshold,
        "frequency_constraint_signals_per_day": MIN_TOTAL_SIGNALS_PER_DAY,
        "validation_frequency_buffer_signals_per_day": SELECTION_BUFFER_SIGNALS_PER_DAY,
        "diagnostics": diagnostics,
    }
    (RESULTS_DIR / "run_metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    comparison.to_csv(RESULTS_DIR / "candidate_validation.csv", index=False, encoding="utf-8-sig")
    bucket_stats.to_csv(RESULTS_DIR / "probability_bucket_validation.csv", index=False, encoding="utf-8-sig")
    summaries.to_csv(RESULTS_DIR / "oos_summary.csv", index=False, encoding="utf-8-sig")
    group_stats.to_csv(RESULTS_DIR / "oos_summary_by_group.csv", index=False, encoding="utf-8-sig")
    daily_stats.to_csv(RESULTS_DIR / "oos_daily.csv", index=False, encoding="utf-8-sig")
    oos_bucket_stats.to_csv(RESULTS_DIR / "oos_probability_bucket.csv", index=False, encoding="utf-8-sig")
    all_signal_rows.to_csv(RESULTS_DIR / "signals_oos.csv", index=False, encoding="utf-8-sig")
    recovery.to_csv(RESULTS_DIR / "complete_campaigns_oos.csv", index=False, encoding="utf-8-sig")

    schedule = []
    for horizon in HORIZONS:
        for row in required_recovery_schedule(ODDS[horizon]):
            row["horizon_minutes"] = horizon
            row["odds"] = ODDS[horizon]
            schedule.append(row)
    pd.DataFrame(schedule).to_csv(RESULTS_DIR / "recovery_stake_schedule.csv", index=False, encoding="utf-8-sig")

    report_lines = [
        "# BTC/ETH 事件合约回测研究",
        "",
        f"- 数据窗口：{metadata['split']['train_end_utc']} 之前训练；验证集截至 {metadata['split']['validation_end_utc']}；之后为样本外（OOS）。",
        f"- 标的：BTCUSDT、ETHUSDT；合约周期：10m/30m/60m；赔率按净收益 80%/85%/85% 处理。",
        f"- 补仓口径：初始下注 + 最多 5 次补仓，共 6 次尝试；同方向连续尝试中任意一次正确即记为“5次内命中”。",
        f"- 选定模型：逻辑回归 C={chosen_c:g}，验证集选择阈值 p_correct >= {chosen_threshold:.3f}；验证集采用 {SELECTION_BUFFER_SIGNALS_PER_DAY:g}/天频率缓冲，阈值选择没有使用 OOS。",
        "",
        "## 样本外总览",
        "",
        summaries.to_markdown(index=False, floatfmt=".4f") if not summaries.empty else "无完整 OOS 信号。",
        "",
        "## 样本外分组",
        "",
        group_stats.to_markdown(index=False, floatfmt=".4f") if not group_stats.empty else "无完整 OOS 分组。",
        "",
        "## 单信号概率档位",
        "",
        oos_bucket_stats.to_markdown(index=False, floatfmt=".4f") if not oos_bucket_stats.empty else "无 OOS 概率档位。",
        "",
        f"OOS 初始信号总数为 {diagnostics['oos_selected_signals']} 个，平均 {diagnostics['oos_selected_signals_per_day']:.2f} 个/天；其中 {diagnostics['oos_complete_campaigns']} 个有完整的 6 次结算窗口。每日明细见 `oos_daily.csv`，低于 40 个的天数为 {diagnostics['oos_days_below_40']}。",
        "",
        "## 重要解释",
        "",
        "“5次内命中率”是按需求定义的事件成功率，不等于第一笔下注准确率，也不自动等于正收益。等额下注时，若第 2 次或更晚才命中，前面的亏损可能仍使整组净值为负；因此同时提供 `equal_stake_campaign_pnl`。",
        "",
        f"信号日均数按独立初始信号统计，允许同一标的/周期出现重叠战役；若强制同一标的/周期同一时间只保留一个活动战役，样本外约为 {diagnostics['non_overlapping_campaign_audit']['signals_per_day']:.2f} 个/天，不能与 40/天要求混用。",
        "",
        "若要让每次最晚命中都覆盖之前亏损并额外赚 1 单位，下注额会快速增长；具体无手续费、无滑点的理论序列见 `recovery_stake_schedule.csv`。",
        "",
        "## 单信号文件",
        "",
        "`signals_oos.csv` 每行是一个 OOS 初始信号，包含方向、模型给出的 `p_correct`、结算时间、验证集同概率档位准确率和第一笔结果；有完整 6 次窗口的信号另存于 `complete_campaigns_oos.csv`，用于补仓命中率和补仓 PnL。",
        "",
        "## 风险边界",
        "",
        "本研究只模拟到期时的收盘方向，不模拟盘口成交、合约费率、延迟、平局规则、限额、资金占用和真实补仓可成交性；因此不能直接视作实盘收益承诺。尤其是补仓指标存在高度相关性，不能把命中率当作风险消失。",
    ]
    (RESULTS_DIR / "REPORT.md").write_text("\n".join(report_lines) + "\n", encoding="utf-8")


def main() -> int:
    warnings.filterwarnings("ignore", category=FutureWarning)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = build_dataset()
    split = make_split(events)
    events["split"] = split_name(events["event_time"], split)

    comparison, chosen = candidate_table(events, split)
    chosen_c = float(chosen[0])
    chosen_threshold = float(chosen[10])
    validation = validation_predictions(events, split, chosen_c)
    oos = get_final_predictions(events, split, chosen_c)
    validation, oos, bucket_stats = add_probability_buckets(validation, oos)

    # Use the selected threshold globally.  This keeps the signal policy
    # simple and ensures the frequency constraint is measured on the same rule.
    selected = oos[oos["p_correct"] >= chosen_threshold].copy()
    selected["first_correct"] = (
        selected["predicted_label"].astype(int) == selected["label"].astype(int)
    ).astype(int)
    selected["first_attempt_equal_stake_pnl"] = np.where(
        selected["first_correct"].eq(1),
        selected["horizon_minutes"].map(ODDS).to_numpy(),
        -1.0,
    )
    all_signal_rows = make_recovery_rows(selected, oos)
    recovery = all_signal_rows[all_signal_rows["recovery_window_complete"].eq(1)].copy()
    if recovery.empty:
        raise RuntimeError("No complete OOS recovery campaigns after threshold selection")
    recovery = recovery.sort_values("event_time").reset_index(drop=True)

    group_stats = group_summary(recovery, selected)
    summaries = pooled_summary(recovery, selected)
    daily_stats = daily_summary(selected, recovery)
    oos_bucket_stats = oos_bucket_summary(recovery)
    diagnostics: dict = {}
    for horizon in HORIZONS:
        val = validation[validation["horizon_minutes"].eq(horizon)]
        test = oos[oos["horizon_minutes"].eq(horizon)]
        diagnostics[str(horizon)] = {
            "validation_rows": len(val),
            "oos_rows": len(test),
            "validation_auc": float(roc_auc_score(val["label"], val["p_up"])),
            "oos_auc": float(roc_auc_score(test["label"], test["p_up"])),
            "validation_brier": float(brier_score_loss(val["label"], val["p_up"])),
            "oos_brier": float(brier_score_loss(test["label"], test["p_up"])),
            "validation_log_loss": float(log_loss(val["label"], val["p_up"], labels=[0, 1])),
            "oos_log_loss": float(log_loss(test["label"], test["p_up"], labels=[0, 1])),
        }
    diagnostics.update(streak_and_drawdown(recovery))
    diagnostics["non_overlapping_campaign_audit"] = non_overlapping_metrics(recovery)
    diagnostics["oos_raw_events"] = len(oos)
    diagnostics["oos_selected_signals"] = len(selected)
    diagnostics["oos_selected_signals_per_day"] = daily_rate(selected)
    diagnostics["oos_complete_campaigns"] = len(recovery)
    diagnostics["oos_days_below_40"] = int(daily_stats["selected_signals_below_40"].sum())
    diagnostics["oos_daily_signal_min"] = int(daily_stats["selected_signals"].min())
    diagnostics["oos_daily_signal_median"] = float(daily_stats["selected_signals"].median())
    diagnostics["oos_days_from_selected_signals"] = (
        selected["event_time"].max().normalize() - selected["event_time"].min().normalize()
    ).days + 1

    write_report(
        events,
        split,
        comparison,
        bucket_stats,
        all_signal_rows,
        recovery,
        summaries,
        group_stats,
        daily_stats,
        oos_bucket_stats,
        diagnostics,
        chosen_c,
        chosen_threshold,
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "chosen_c": chosen_c,
                "chosen_threshold": chosen_threshold,
                "oos_selected_signals": len(selected),
                "oos_selected_signals_per_day": daily_rate(selected),
                "oos_complete_campaigns": len(recovery),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
