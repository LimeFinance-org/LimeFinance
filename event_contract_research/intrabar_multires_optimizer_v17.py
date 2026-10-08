#!/usr/bin/env python3
"""V17: use intrabar 1m path and synchronized multi-resolution features."""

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
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v17"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
WINDOWS = (1, 3, 5, 10, 15, 30, 60)
CONTEXT_HORIZONS = (10, 30, 60)

PATH_FEATURES = []
for _w in WINDOWS:
    PATH_FEATURES.extend(
        [
            f"path_ret_{_w}",
            f"path_up_rate_{_w}",
            f"path_return_vol_{_w}",
            f"path_buy_imbalance_{_w}",
            f"path_close_pos_{_w}",
            f"path_body_mean_{_w}",
            f"path_range_mean_{_w}",
            f"path_vwap_gap_{_w}",
        ]
    )
CONTEXT_FEATURES = []
for _h in CONTEXT_HORIZONS:
    CONTEXT_FEATURES.extend(
        [
            f"ctx_ret_{_h}",
            f"ctx_ema_gap_{_h}",
            f"ctx_range_{_h}",
            f"ctx_vol_{_h}",
            f"ctx_age_minutes_{_h}",
        ]
    )
FEATURE_COLUMNS = list(base.FEATURE_COLUMNS) + list(v12.FLOW_FEATURES) + PATH_FEATURES + CONTEXT_FEATURES


def intrabar_features(raw: pd.DataFrame, event_index: pd.Index) -> pd.DataFrame:
    close_indexed = raw.copy()
    close_indexed.index = close_indexed.index + pd.Timedelta(minutes=1)
    close = close_indexed["close"]
    open_ = close_indexed["open"]
    high = close_indexed["high"]
    low = close_indexed["low"]
    volume = close_indexed["volume"].replace(0.0, np.nan)
    quote_vol = close_indexed["quote_vol"].replace(0.0, np.nan)
    buy_ratio = close_indexed["taker_buy_quote"] / quote_vol - 0.5
    one_min_return = close.pct_change(1)
    body = (close - open_) / open_
    bar_range = (high - low) / open_
    result = pd.DataFrame(index=close_indexed.index)
    for w in WINDOWS:
        rolling_close = close.rolling(w, min_periods=w)
        rolling_low = low.rolling(w, min_periods=w).min()
        rolling_high = high.rolling(w, min_periods=w).max()
        rolling_quote = quote_vol.rolling(w, min_periods=w).sum()
        rolling_volume = volume.rolling(w, min_periods=w).sum()
        result[f"path_ret_{w}"] = close.pct_change(w)
        result[f"path_up_rate_{w}"] = (close > open_).rolling(w, min_periods=w).mean()
        result[f"path_return_vol_{w}"] = one_min_return.rolling(w, min_periods=w).std(ddof=0)
        result[f"path_buy_imbalance_{w}"] = 2.0 * buy_ratio.rolling(w, min_periods=w).mean()
        result[f"path_close_pos_{w}"] = (close - rolling_low) / (rolling_high - rolling_low).replace(0.0, np.nan)
        result[f"path_body_mean_{w}"] = body.rolling(w, min_periods=w).mean()
        result[f"path_range_mean_{w}"] = bar_range.rolling(w, min_periods=w).mean()
        vwap = rolling_quote / rolling_volume
        result[f"path_vwap_gap_{w}"] = close / vwap - 1.0
    return result.reindex(event_index)[PATH_FEATURES]


def context_features(event_index: pd.Index, bars_by_horizon: dict[int, pd.DataFrame]) -> pd.DataFrame:
    result = pd.DataFrame(index=event_index)
    for horizon in CONTEXT_HORIZONS:
        bars = bars_by_horizon[horizon]
        close = bars["close"]
        ema_fast = close.ewm(span=3, adjust=False, min_periods=3).mean()
        ema_slow = close.ewm(span=9, adjust=False, min_periods=9).mean()
        returns = close.pct_change()
        source = pd.DataFrame(
            {
                f"ctx_ret_{horizon}": returns,
                f"ctx_ema_gap_{horizon}": ema_fast / ema_slow - 1.0,
                f"ctx_range_{horizon}": (bars["high"] - bars["low"]) / bars["open"],
                f"ctx_vol_{horizon}": returns.rolling(12, min_periods=12).std(ddof=0),
            },
            index=bars.index,
        )
        aligned = source.reindex(event_index, method="ffill")
        # Use the timestamp of the most recent completed context bar to
        # measure alignment age; forward-fill never reaches into the future.
        last_times = source.index.to_series().reindex(event_index, method="ffill").to_numpy()
        result[f"ctx_age_minutes_{horizon}"] = (event_index - pd.DatetimeIndex(last_times)).total_seconds() / 60.0
        for column in source.columns:
            result[column] = aligned[column].to_numpy()
    return result[CONTEXT_FEATURES]


def build_events_v17(symbol: str, horizon: int, raw: pd.DataFrame, bars_by_horizon: dict[int, pd.DataFrame]) -> pd.DataFrame:
    bars = bars_by_horizon[horizon]
    features = pd.concat(
        [
            base.build_features(bars),
            v12.flow_features(bars),
            intrabar_features(raw, bars.index),
            context_features(bars.index, bars_by_horizon),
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


def build_dataset_v17() -> pd.DataFrame:
    frames = []
    for symbol in base.SYMBOLS:
        raw = v12.load_raw_with_flow(symbol)
        bars_by_horizon = {
            horizon: v12.aggregate_bars_with_flow(raw, horizon)
            for horizon in base.HORIZONS
        }
        for horizon in base.HORIZONS:
            frame = build_events_v17(symbol, horizon, raw, bars_by_horizon)
            frames.append(frame)
            print(
                json.dumps(
                    {"built": True, "symbol": symbol, "horizon_minutes": horizon, "events": len(frame)},
                    ensure_ascii=False,
                ),
                flush=True,
            )
    return pd.concat(frames, ignore_index=True).sort_values("event_time").reset_index(drop=True)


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
    group_columns = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    for _, group in events.groupby(group_columns, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & (label_end <= train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = v3.v2.make_estimator(model_name)
        model.fit(train[FEATURE_COLUMNS], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[FEATURE_COLUMNS])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["direction"] = np.where(evaluation["p_up"] >= 0.5, "UP", "DOWN")
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["model_name"] = f"v17_{model_name}"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_name}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = build_dataset_v17()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    models = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group", "logistic_pooled", "logistic_group"]
    rows = []
    policies = {}
    for model_name in models:
        print(json.dumps({"status": "fit", "model": model_name}, ensure_ascii=False), flush=True)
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
            "model": f"v17_{model_name}",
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
    comparison.to_csv(RESULTS_DIR / "intrabar_multires_feasibility_v17.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v17.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "feature_columns": FEATURE_COLUMNS,
        "path_features": PATH_FEATURES,
        "context_features": CONTEXT_FEATURES,
        "models": models,
        "max_total_attempts": MAX_ATTEMPTS,
        "selection_set": "validation only",
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v17.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 当前K线内部路径与多周期特征 V17",
        "",
        "加入当前事件K线内的1分钟路径、子窗口成交方向、收盘位置、VWAP偏离和10/30/60分钟同步状态；所有信息在当前K线收盘时已知。最多5次总尝试 = 初始1次 + 最多4次补仓。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "模型和阈值只使用 validation 选择，OOS 未参与选择。",
    ]
    (RESULTS_DIR / "REPORT_V17.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
