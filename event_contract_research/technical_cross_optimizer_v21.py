#!/usr/bin/env python3
"""V21: technical, distributional, and cross-asset features for five attempts.

V17 already summarized the current bar's 1m path and synchronized the three
event horizons.  This pass adds indicators that were absent from that feature
set (ADX/DI, MACD, Bollinger/Stochastic state, rolling distribution shape and
direction runs) plus causal BTC-vs-ETH relative-return features.

The feature builder is deliberately separate from execution evaluation so
that the same no-lookahead event table can later feed a campaign-risk model.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import flow_feature_optimizer_v12 as v12  # noqa: E402
import intrabar_multires_optimizer_v17 as v17  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v21"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def _safe_ratio(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    return numerator / denominator.replace(0.0, np.nan)


def _ema_gap(close: pd.Series, fast: int, slow: int) -> pd.Series:
    fast_ema = close.ewm(span=fast, adjust=False, min_periods=fast).mean()
    slow_ema = close.ewm(span=slow, adjust=False, min_periods=slow).mean()
    return fast_ema / slow_ema - 1.0


def _direction_run(body: pd.Series) -> pd.Series:
    sign = np.sign(body.to_numpy(dtype=float))
    output = np.ones(len(sign), dtype=float)
    for index in range(1, len(sign)):
        if sign[index] != 0.0 and sign[index] == sign[index - 1]:
            output[index] = output[index - 1] + 1.0
    return pd.Series(output, index=body.index)


def technical_features(bars: pd.DataFrame) -> pd.DataFrame:
    """Indicators computed only from complete bars at or before the index."""
    close = bars["close"].astype(float)
    open_ = bars["open"].astype(float)
    high = bars["high"].astype(float)
    low = bars["low"].astype(float)
    volume = bars["volume"].astype(float).replace(0.0, np.nan)
    result = pd.DataFrame(index=bars.index)

    log_return = np.log(close).diff()
    body = (close - open_) / open_
    bar_range = (high - low) / open_
    close_pos = (close - low) / (high - low).replace(0.0, np.nan)
    result["tech_body_signed"] = body
    result["tech_range"] = bar_range
    result["tech_close_pos"] = close_pos
    result["tech_body_to_range"] = _safe_ratio(body.abs(), bar_range.abs())
    result["tech_direction_run"] = _direction_run(body)
    result["tech_upper_wick_ratio"] = (high - pd.concat([open_, close], axis=1).max(axis=1)) / open_
    result["tech_lower_wick_ratio"] = (pd.concat([open_, close], axis=1).min(axis=1) - low) / open_

    for fast, slow in [(2, 5), (3, 8), (5, 13), (8, 21), (13, 34), (21, 55)]:
        result[f"tech_ema_gap_{fast}_{slow}"] = _ema_gap(close, fast, slow)

    ema12 = close.ewm(span=12, adjust=False, min_periods=12).mean()
    ema26 = close.ewm(span=26, adjust=False, min_periods=26).mean()
    macd = ema12 / ema26 - 1.0
    macd_signal = macd.ewm(span=9, adjust=False, min_periods=9).mean()
    result["tech_macd"] = macd
    result["tech_macd_signal"] = macd_signal
    result["tech_macd_hist"] = macd - macd_signal

    previous_close = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - previous_close).abs(), (low - previous_close).abs()], axis=1
    ).max(axis=1)
    for period in [7, 14, 28]:
        atr = true_range.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
        up_move = high.diff()
        down_move = -low.diff()
        plus_dm = pd.Series(
            np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0), index=bars.index
        )
        minus_dm = pd.Series(
            np.where((down_move > up_move) & (down_move > 0.0), down_move, 0.0), index=bars.index
        )
        plus_di = 100.0 * _safe_ratio(
            plus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean(), atr
        )
        minus_di = 100.0 * _safe_ratio(
            minus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean(), atr
        )
        dx = 100.0 * _safe_ratio((plus_di - minus_di).abs(), plus_di + minus_di)
        result[f"tech_atr_rel_{period}"] = _safe_ratio(atr, close)
        result[f"tech_plus_di_{period}"] = plus_di / 100.0
        result[f"tech_minus_di_{period}"] = minus_di / 100.0
        result[f"tech_adx_{period}"] = dx.ewm(
            alpha=1.0 / period, adjust=False, min_periods=period
        ).mean() / 100.0
        result[f"tech_di_spread_{period}"] = (plus_di - minus_di) / 100.0

    for period in [12, 24, 48, 96]:
        mean = close.rolling(period, min_periods=period).mean()
        std = close.rolling(period, min_periods=period).std(ddof=0)
        result[f"tech_bb_pos_{period}"] = _safe_ratio(close - mean, 2.0 * std)
        result[f"tech_bb_width_{period}"] = _safe_ratio(4.0 * std, mean)
        result[f"tech_return_vol_{period}"] = log_return.rolling(
            period, min_periods=period
        ).std(ddof=0)
        result[f"tech_return_skew_{period}"] = log_return.rolling(
            period, min_periods=period
        ).skew()
        result[f"tech_return_kurt_{period}"] = log_return.rolling(
            period, min_periods=period
        ).kurt()
        result[f"tech_up_rate_{period}"] = (body > 0.0).rolling(
            period, min_periods=period
        ).mean()
        result[f"tech_abs_return_mean_{period}"] = log_return.abs().rolling(
            period, min_periods=period
        ).mean()
        volume_mean = volume.rolling(period, min_periods=period).mean()
        result[f"tech_volume_rel_{period}"] = _safe_ratio(volume, volume_mean) - 1.0

    for period in [9, 14, 28]:
        lowest = low.rolling(period, min_periods=period).min()
        highest = high.rolling(period, min_periods=period).max()
        stochastic = _safe_ratio(close - lowest, highest - lowest)
        result[f"tech_stoch_k_{period}"] = stochastic
        result[f"tech_stoch_d_{period}"] = stochastic.rolling(3, min_periods=3).mean()
        result[f"tech_range_pos_{period}"] = _safe_ratio(close - lowest, highest - lowest)

    for short, long in [(3, 12), (6, 24), (12, 48), (24, 96)]:
        short_vol = log_return.rolling(short, min_periods=short).std(ddof=0)
        long_vol = log_return.rolling(long, min_periods=long).std(ddof=0)
        result[f"tech_vol_ratio_{short}_{long}"] = _safe_ratio(short_vol, long_vol)
        result[f"tech_return_ratio_{short}_{long}"] = _safe_ratio(
            log_return.rolling(short, min_periods=short).mean(),
            log_return.abs().rolling(long, min_periods=long).mean(),
        )

    # Time encodings finer than the hour features in the baseline.
    minute_of_day = bars.index.hour * 60 + bars.index.minute
    for period_hours in [4, 6, 8, 12, 24]:
        period_minutes = period_hours * 60
        phase = 2.0 * np.pi * minute_of_day.to_numpy() / period_minutes
        result[f"tech_slot_sin_{period_hours}"] = np.sin(phase)
        result[f"tech_slot_cos_{period_hours}"] = np.cos(phase)
    result["tech_dow"] = bars.index.dayofweek / 6.0
    return result


def cross_asset_features(
    symbol: str, horizon: int, bars_by_symbol: dict[str, dict[int, pd.DataFrame]]
) -> pd.DataFrame:
    """Causal same-horizon BTC/ETH relative-return and correlation state."""
    own = bars_by_symbol[symbol][horizon]
    other_symbol = "ETHUSDT" if symbol == "BTCUSDT" else "BTCUSDT"
    other = bars_by_symbol[other_symbol][horizon].reindex(own.index)
    own_close = own["close"].astype(float)
    other_close = other["close"].astype(float)
    own_log = np.log(own_close)
    other_log = np.log(other_close)
    own_return = own_log.diff()
    other_return = other_log.diff()
    result = pd.DataFrame(index=own.index)
    for period in [1, 2, 3, 6, 12, 24, 48]:
        own_p = own_log.diff(period)
        other_p = other_log.diff(period)
        result[f"cross_other_return_{period}"] = other_p
        result[f"cross_return_diff_{period}"] = own_p - other_p
        result[f"cross_return_mean_{period}"] = (own_p + other_p) / 2.0
    for period in [6, 12, 24, 48]:
        result[f"cross_corr_{period}"] = own_return.rolling(period, min_periods=period).corr(
            other_return
        )
        own_vol = own_return.rolling(period, min_periods=period).std(ddof=0)
        other_vol = other_return.rolling(period, min_periods=period).std(ddof=0)
        result[f"cross_relative_vol_{period}"] = _safe_ratio(own_vol, other_vol)
    result["cross_relative_level"] = own_log - other_log
    return result


TECHNICAL_FEATURES = list(technical_features(pd.DataFrame(
    {"open": [1.0] * 120, "high": [1.0] * 120, "low": [1.0] * 120,
     "close": [1.0] * 120, "volume": [1.0] * 120},
    index=pd.date_range("2020-01-01", periods=120, freq="min", tz="UTC"),
)).columns)
CROSS_FEATURES = list(cross_asset_features(
    "BTCUSDT", 10,
    {
        "BTCUSDT": {10: pd.DataFrame({"close": [1.0] * 120}, index=pd.date_range("2020-01-01", periods=120, freq="min", tz="UTC"))},
        "ETHUSDT": {10: pd.DataFrame({"close": [1.0] * 120}, index=pd.date_range("2020-01-01", periods=120, freq="min", tz="UTC"))},
    },
).columns)
FEATURE_COLUMNS = list(dict.fromkeys(
    list(v17.FEATURE_COLUMNS) + TECHNICAL_FEATURES + CROSS_FEATURES
))


def build_events_v21(
    symbol: str,
    horizon: int,
    raw: pd.DataFrame,
    bars_by_symbol: dict[str, dict[int, pd.DataFrame]],
) -> pd.DataFrame:
    bars_by_horizon = bars_by_symbol[symbol]
    bars = bars_by_horizon[horizon]
    features = pd.concat(
        [
            v17.base.build_features(bars),
            v12.flow_features(bars),
            v17.intrabar_features(raw, bars.index),
            v17.context_features(bars.index, bars_by_horizon),
            technical_features(bars),
            cross_asset_features(symbol, horizon, bars_by_symbol),
        ],
        axis=1,
    )
    future_close = bars["close"].shift(-1)
    events = features.copy()
    events["symbol"] = symbol
    events["horizon_minutes"] = horizon
    events["close"] = bars["close"]
    events["future_close"] = future_close
    events["future_return"] = future_close / bars["close"] - 1.0
    events["label"] = np.where(future_close > bars["close"], 1, 0)
    events["event_time"] = events.index
    events["symbol_is_eth"] = float(symbol == "ETHUSDT")
    events = events.replace([np.inf, -np.inf], np.nan)
    return events.dropna(subset=["future_close", "future_return"]).reset_index(drop=True)


def build_dataset_v21() -> pd.DataFrame:
    raw_by_symbol = {symbol: v12.load_raw_with_flow(symbol) for symbol in base.SYMBOLS}
    bars_by_symbol = {
        symbol: {
            horizon: v12.aggregate_bars_with_flow(raw_by_symbol[symbol], horizon)
            for horizon in base.HORIZONS
        }
        for symbol in base.SYMBOLS
    }
    frames = []
    for symbol in base.SYMBOLS:
        for horizon in base.HORIZONS:
            frame = build_events_v21(symbol, horizon, raw_by_symbol[symbol], bars_by_symbol)
            frames.append(frame)
            print(json.dumps({"built": True, "symbol": symbol, "horizon_minutes": horizon, "events": len(frame)}), flush=True)
    output = pd.concat(frames, ignore_index=True).sort_values("event_time").reset_index(drop=True)
    missing = [column for column in FEATURE_COLUMNS if column not in output]
    if missing:
        raise RuntimeError(f"missing feature columns: {missing}")
    return output


def make_fast_estimator(model_name: str):
    if model_name.startswith("histgb"):
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=120,
                        learning_rate=0.04,
                        max_leaf_nodes=15,
                        min_samples_leaf=70,
                        l2_regularization=3.0,
                        random_state=17,
                    ),
                ),
            ]
        )
    if model_name.startswith("lgbm"):
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=120,
                        learning_rate=0.04,
                        num_leaves=15,
                        min_child_samples=70,
                        subsample=0.9,
                        colsample_bytree=0.85,
                        reg_alpha=0.15,
                        reg_lambda=3.0,
                        random_state=17,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    raise ValueError(model_name)


def predict_window(
    events: pd.DataFrame,
    split: base.Split,
    model_name: str,
    *,
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    outputs = []
    grouped = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    for _, group in events.groupby(grouped, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & (label_end <= train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end
            ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = make_fast_estimator(model_name)
        model.fit(train[FEATURE_COLUMNS], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[FEATURE_COLUMNS])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v21_{model_name}"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_name}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = build_dataset_v21()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for model_name in ["lgbm_group", "lgbm_pooled", "histgb_group"]:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos = predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        options = v6.options_with_extended_thresholds(validation, validation_days)
        target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
        count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
        zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
        min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
        min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
        zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days) if zero_policy else pd.DataFrame()
        zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
        row = {
            "model": f"v21_{model_name}",
            "feature_count": len(FEATURE_COLUMNS),
            "validation_min_failure_signals_per_day": count / max(validation_days, 1),
            "validation_min_failures_at_40_per_day": failures,
            "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
            "validation_zero_reaches_40_per_day": zero_count >= target_count,
            "oos_min_policy_signals_per_day": float(min_oos["signals_per_day"]),
            "oos_min_policy_failures": int(min_oos["failed_campaigns"]),
            "oos_min_policy_recovery_accuracy": float(min_oos["recovery_accuracy"]),
            "oos_zero_policy_signals_per_day": float(zero_oos["signals_per_day"]) if zero_oos is not None else 0.0,
            "oos_zero_policy_failures": int(zero_oos["failed_campaigns"]) if zero_oos is not None else 0,
            "oos_zero_policy_recovery_accuracy": float(zero_oos["recovery_accuracy"]) if zero_oos is not None else np.nan,
        }
        rows.append(row)
        policies[model_name] = {
            "min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()},
            "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()},
        }
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "technical_cross_feasibility_v21.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v21.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v21.json").write_text(
        json.dumps(
            {
                "feature_count": len(FEATURE_COLUMNS),
                "technical_features": TECHNICAL_FEATURES,
                "cross_features": CROSS_FEATURES,
                "max_total_attempts": MAX_ATTEMPTS,
                "selection_set": "validation only",
                "comparison": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    report = [
        "# 技术指标与BTC-ETH相对状态 V21",
        "",
        "在V17的1m内部路径和多周期上下文基础上，加入ADX/DI、MACD、Bollinger、随机指标、收益分布形状、连续涨跌长度及BTC/ETH同周期相对收益；所有特征只使用信号时刻以前或当前已收盘数据。严格使用初始1次+最多4次补仓，共5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V21.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
