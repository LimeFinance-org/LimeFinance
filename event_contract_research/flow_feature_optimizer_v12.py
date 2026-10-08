#!/usr/bin/env python3
"""V12: add Binance trade-flow features absent from the earlier models.

The raw files contain quote volume, trade count, and taker-buy volume.  This
pass aggregates them into each complete event bar and evaluates the same
strict five-total-attempt protocol with walk-forward model fitting.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
ROOT = MODULE_DIR.parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v12"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0

FLOW_FEATURES = [
    "buy_ratio_base",
    "buy_ratio_quote",
    "buy_imbalance_3",
    "buy_imbalance_6",
    "buy_imbalance_12",
    "buy_imbalance_24",
    "quote_vol_rel_24",
    "quote_vol_z_24",
    "trades_rel_24",
    "trades_z_24",
    "avg_trade_quote_rel_24",
    "avg_trade_quote_z_24",
    "trades_per_volume_rel_24",
    "buy_ratio_change_3",
    "buy_ratio_change_6",
]
FEATURE_COLUMNS = list(base.FEATURE_COLUMNS) + FLOW_FEATURES


def load_raw_with_flow(symbol: str) -> pd.DataFrame:
    path = base.DATA_DIR / "1m" / f"{symbol}_1m.csv"
    raw = pd.read_csv(
        path,
        usecols=[
            "open_time", "open", "high", "low", "close", "volume",
            "quote_vol", "trades", "taker_buy_base", "taker_buy_quote",
        ],
    )
    raw["dt"] = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    raw = raw.sort_values("dt").drop_duplicates("dt").set_index("dt")
    raw = raw.drop(columns=["open_time"]).astype(float)
    gaps = raw.index.to_series().diff().dropna()
    if not gaps.eq(pd.Timedelta(minutes=1)).all():
        raise ValueError(f"{symbol}: raw 1m data has timestamp gaps")
    return raw


def aggregate_bars_with_flow(raw: pd.DataFrame, horizon_minutes: int) -> pd.DataFrame:
    close_indexed = raw.copy()
    close_indexed.index = close_indexed.index + pd.Timedelta(minutes=1)
    rule = f"{horizon_minutes}min"
    bars = close_indexed.resample(rule, origin="epoch", label="right", closed="right").agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        quote_vol=("quote_vol", "sum"),
        trades=("trades", "sum"),
        taker_buy_base=("taker_buy_base", "sum"),
        taker_buy_quote=("taker_buy_quote", "sum"),
        bar_count=("close", "count"),
    )
    bars = bars[bars["bar_count"].eq(horizon_minutes)].copy()
    if len(bars) > 1:
        step = pd.Timedelta(minutes=horizon_minutes)
        gaps = bars.index.to_series().diff().dropna()
        bars = bars[gaps.reindex(bars.index).fillna(step).eq(step).to_numpy()]
    return bars.drop(columns=["bar_count"])


def flow_features(bars: pd.DataFrame) -> pd.DataFrame:
    result = pd.DataFrame(index=bars.index)
    volume = bars["volume"].replace(0.0, np.nan)
    quote_vol = bars["quote_vol"].replace(0.0, np.nan)
    trades = bars["trades"].replace(0.0, np.nan)
    buy_ratio_base = bars["taker_buy_base"] / volume - 0.5
    buy_ratio_quote = bars["taker_buy_quote"] / quote_vol - 0.5
    result["buy_ratio_base"] = buy_ratio_base
    result["buy_ratio_quote"] = buy_ratio_quote
    for lookback in [3, 6, 12, 24]:
        result[f"buy_imbalance_{lookback}"] = (2.0 * buy_ratio_quote).rolling(
            lookback, min_periods=lookback
        ).mean()

    def relative_features(name: str, series: pd.Series) -> None:
        mean = series.rolling(24, min_periods=24).mean()
        log_series = np.log1p(series)
        log_mean = log_series.rolling(24, min_periods=24).mean()
        log_std = log_series.rolling(24, min_periods=24).std(ddof=0).replace(0.0, np.nan)
        result[f"{name}_rel_24"] = series / mean - 1.0
        result[f"{name}_z_24"] = (log_series - log_mean) / log_std

    relative_features("quote_vol", quote_vol)
    relative_features("trades", trades)
    avg_trade_quote = quote_vol / trades
    relative_features("avg_trade_quote", avg_trade_quote)
    trades_per_volume = trades / volume
    result["trades_per_volume_rel_24"] = trades_per_volume / trades_per_volume.rolling(
        24, min_periods=24
    ).mean() - 1.0
    result["buy_ratio_change_3"] = buy_ratio_quote - buy_ratio_quote.shift(3)
    result["buy_ratio_change_6"] = buy_ratio_quote - buy_ratio_quote.shift(6)
    return result[FLOW_FEATURES]


def build_events_with_flow(symbol: str, horizon: int) -> pd.DataFrame:
    raw = load_raw_with_flow(symbol)
    bars = aggregate_bars_with_flow(raw, horizon)
    base_features = base.build_features(bars)
    features = pd.concat([base_features, flow_features(bars)], axis=1)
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


def build_dataset_with_flow() -> pd.DataFrame:
    frames = []
    for symbol in base.SYMBOLS:
        for horizon in base.HORIZONS:
            frame = build_events_with_flow(symbol, horizon)
            frames.append(frame)
            print(
                json.dumps({"built": True, "symbol": symbol, "horizon_minutes": horizon, "events": len(frame)}, ensure_ascii=False),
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
        evaluation["model_name"] = f"flow_{model_name}"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_name}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = build_dataset_with_flow()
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
            "model": f"flow_{model_name}",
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
    comparison.to_csv(RESULTS_DIR / "flow_feature_feasibility_v12.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v12.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "feature_columns": FEATURE_COLUMNS,
        "flow_features": FLOW_FEATURES,
        "models": models,
        "selection_set": "validation only",
        "max_total_attempts": MAX_ATTEMPTS,
        "validation_start_utc": split.train_end.isoformat(),
        "validation_end_utc": split.validation_end.isoformat(),
        "oos_start_utc": split.validation_end.isoformat(),
        "oos_end_utc": events["event_time"].max().isoformat(),
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v12.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 成交结构特征优化 V12",
        "",
        "在原有价格/波动特征之外，加入成交额、成交笔数、主动买入量及其滚动相对值；这些特征只使用当前已收盘K线。最多5次总尝试 = 初始1次 + 最多4次补仓。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "所有模型和阈值只用 validation 选择，OOS 未参与选择。",
    ]
    (RESULTS_DIR / "REPORT_V12.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
