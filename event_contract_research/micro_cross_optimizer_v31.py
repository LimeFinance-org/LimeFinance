#!/usr/bin/env python3
"""V31: 1m BTC/ETH lead-lag features for event-contract signals."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import flow_feature_optimizer_v12 as v12  # noqa: E402
import intrabar_multires_optimizer_v17 as v17  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v31"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
MODEL_NAMES = ["lgbm_group", "lgbm_pooled"]
WINDOWS = (1, 3, 5, 10, 15, 30, 60, 120)
LAGS = (1, 3, 5, 10)


def raw_micro_cross_features(
    symbol: str,
    raw_by_symbol: dict[str, pd.DataFrame],
    event_index: pd.Index,
) -> pd.DataFrame:
    other_symbol = "ETHUSDT" if symbol == "BTCUSDT" else "BTCUSDT"
    own = raw_by_symbol[symbol].copy()
    other = raw_by_symbol[other_symbol].copy()
    own.index = own.index + pd.Timedelta(minutes=1)
    other.index = other.index + pd.Timedelta(minutes=1)
    own_log = np.log(own["close"].astype(float))
    other_log = np.log(other["close"].astype(float))
    own_ret = own_log.diff()
    other_ret = other_log.diff()
    result = pd.DataFrame(index=event_index)
    source = pd.DataFrame(index=own.index)
    for window in WINDOWS:
        own_window = own_log.diff(window)
        other_window = other_log.diff(window)
        source[f"micro_other_ret_{window}"] = other_window
        source[f"micro_return_diff_{window}"] = own_window - other_window
        source[f"micro_return_mean_{window}"] = (own_window + other_window) / 2.0
        for lag in LAGS:
            source[f"micro_other_ret_{window}_lag_{lag}"] = other_window.shift(lag)
            source[f"micro_diff_{window}_lag_{lag}"] = own_window.shift(lag) - other_window.shift(lag)
    for window in [5, 10, 30, 60, 120]:
        source[f"micro_corr_{window}"] = own_ret.rolling(window, min_periods=window).corr(other_ret)
        own_vol = own_ret.rolling(window, min_periods=window).std(ddof=0)
        other_vol = other_ret.rolling(window, min_periods=window).std(ddof=0)
        source[f"micro_vol_ratio_{window}"] = own_vol / other_vol.replace(0.0, np.nan)
    own_buy = own["taker_buy_quote"] / own["quote_vol"].replace(0.0, np.nan) - 0.5
    other_buy = other["taker_buy_quote"] / other["quote_vol"].replace(0.0, np.nan) - 0.5
    for window in [3, 5, 10, 30, 60]:
        own_flow = (2.0 * own_buy).rolling(window, min_periods=window).mean()
        other_flow = (2.0 * other_buy).rolling(window, min_periods=window).mean()
        source[f"micro_other_buy_{window}"] = other_flow
        source[f"micro_buy_diff_{window}"] = own_flow - other_flow
    source["micro_relative_level"] = own_log - other_log
    aligned = source.reindex(event_index)
    return aligned


def build_dataset_v31() -> tuple[pd.DataFrame, list[str]]:
    raw_by_symbol = {symbol: v12.load_raw_with_flow(symbol) for symbol in base.SYMBOLS}
    bars_by_symbol = {
        symbol: {
            horizon: v12.aggregate_bars_with_flow(raw_by_symbol[symbol], horizon)
            for horizon in base.HORIZONS
        }
        for symbol in base.SYMBOLS
    }
    frames = []
    micro_columns: list[str] = []
    for symbol in base.SYMBOLS:
        for horizon in base.HORIZONS:
            frame = v21.build_events_v21(
                symbol, horizon, raw_by_symbol[symbol], bars_by_symbol
            )
            micro = raw_micro_cross_features(symbol, raw_by_symbol, frame["event_time"])
            micro_columns = list(micro.columns)
            frame = pd.concat([frame.set_index("event_time"), micro], axis=1).reset_index()
            frames.append(frame)
            print(json.dumps({"built": True, "symbol": symbol, "horizon_minutes": horizon, "events": len(frame)}), flush=True)
    events = pd.concat(frames, ignore_index=True).sort_values("event_time").reset_index(drop=True)
    features = list(dict.fromkeys(v21.FEATURE_COLUMNS + micro_columns))
    events = events.replace([np.inf, -np.inf], np.nan)
    return events, features


def predict_window(events, features, model_name, train_cutoff, eval_start, eval_end):
    outputs = []
    grouped = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    for _, group in events.groupby(grouped, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & label_end.le(train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end
            ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = v21.make_fast_estimator(model_name)
        model.fit(train[features], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[features])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v31_{model_name}"
        outputs.append(evaluation)
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = build_dataset_v31()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows, policies = [], {}
    for model_name in MODEL_NAMES:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = predict_window(events, features, model_name, split.train_end, split.train_end, split.validation_end)
        oos = predict_window(events, features, model_name, split.validation_end, split.validation_end, None)
        validation, oos = v3.v2.add_buckets(validation, oos)
        options = v6.options_with_extended_thresholds(validation, validation_days)
        target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
        count, failures, _, min_policy = v6.combine_min_failures(options, target_count)
        zero_count, _, zero_policy = v6.max_zero_failure_policy(options)
        min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
        min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
        zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days) if zero_policy else pd.DataFrame()
        zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
        row = {
            "model": f"v31_{model_name}", "feature_count": len(features),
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
        policies[model_name] = {"min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()}, "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()}}
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "micro_cross_feasibility_v31.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v31.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v31.json").write_text(json.dumps({"feature_count": len(features), "micro_features": [c for c in features if c.startswith("micro_")], "max_total_attempts": MAX_ATTEMPTS, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V31.md").write_text("\n".join(["# 1m跨资产领先滞后特征 V31", "", "加入BTC/ETH同步1m收益、滞后收益、相关性、波动比和主动买入差异；阈值只用validation选择，严格初始1次+最多4次补仓。", "", comparison.to_markdown(index=False, floatfmt=".4f")]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
