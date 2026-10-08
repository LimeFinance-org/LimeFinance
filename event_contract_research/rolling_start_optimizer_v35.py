#!/usr/bin/env python3
"""V35: evaluate contracts starting every 10 minutes.

The earlier experiments used non-overlapping 30m/60m bars.  If the event
market offers a fresh 30m/60m contract every 10 minutes, that construction
throws away valid candidates.  V35 keeps the 10-minute event clock, builds
rolling 30m/60m completed bars ending at every 10m close, and labels the
future close at +30m/+60m.  It then applies the same strict five-attempt route
and validation-only policy selection.

This is reported as a separate market-availability assumption; it must not
replace the non-overlapping baseline unless the exchange contract schedule
actually permits those rolling starts.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import flow_feature_optimizer_v12 as v12  # noqa: E402
import intrabar_multires_optimizer_v17 as v17  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v35"
HORIZONS = (10, 30, 60)
MODEL_NAME = "lgbm_pooled"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64, 0.66, 0.68, 0.70)
MODES = ["none", "symbol_2of3", "symbol_3of3", "global_4of6", "global_5of6"]
RULES = ["model", "flip_prev_prediction"]


def rolling_bars(base_bars: pd.DataFrame, horizon: int) -> pd.DataFrame:
    periods = horizon // 10
    result = pd.DataFrame(index=base_bars.index)
    result["open"] = base_bars["open"].shift(periods - 1)
    result["high"] = base_bars["high"].rolling(periods, min_periods=periods).max()
    result["low"] = base_bars["low"].rolling(periods, min_periods=periods).min()
    result["close"] = base_bars["close"]
    for column in ["volume", "quote_vol", "trades", "taker_buy_base", "taker_buy_quote"]:
        result[column] = base_bars[column].rolling(periods, min_periods=periods).sum()
    return result


def build_events_rolling(
    symbol: str,
    horizon: int,
    raw: pd.DataFrame,
    base_bars: pd.DataFrame,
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
            v21.technical_features(bars),
            v21.cross_asset_features(symbol, horizon, bars_by_symbol),
        ],
        axis=1,
    )
    base_close = base_bars["close"]
    future_close = base_close.shift(-(horizon // 10))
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


def build_dataset() -> tuple[pd.DataFrame, list[str]]:
    raw_by_symbol = {symbol: v12.load_raw_with_flow(symbol) for symbol in base.SYMBOLS}
    base_by_symbol = {
        symbol: v12.aggregate_bars_with_flow(raw_by_symbol[symbol], 10)
        for symbol in base.SYMBOLS
    }
    rolling_by_symbol = {
        symbol: {
            horizon: rolling_bars(base_by_symbol[symbol], horizon)
            for horizon in HORIZONS
        }
        for symbol in base.SYMBOLS
    }
    frames = []
    for symbol in base.SYMBOLS:
        for horizon in HORIZONS:
            frame = build_events_rolling(
                symbol,
                horizon,
                raw_by_symbol[symbol],
                base_by_symbol[symbol],
                rolling_by_symbol,
            )
            frames.append(frame)
            print(
                json.dumps(
                    {"built": True, "rolling_start": True, "symbol": symbol, "horizon_minutes": horizon, "events": len(frame)},
                    ensure_ascii=False,
                ),
                flush=True,
            )
    events = pd.concat(frames, ignore_index=True).sort_values("event_time").reset_index(drop=True)
    features = list(dict.fromkeys(v21.FEATURE_COLUMNS))
    return events, features


def make_estimator():
    return v21.make_fast_estimator(MODEL_NAME)


def predict_window(
    events: pd.DataFrame,
    features: list[str],
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    outputs = []
    for _, group in events.groupby(["horizon_minutes"], sort=True):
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
        model = make_estimator()
        model.fit(train[features], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[features])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = "v35_lgbm_pooled_rolling_start"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError("no rolling predictions")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ).reset_index(drop=True)


def select_candidates(frame: pd.DataFrame, threshold: float, mode: str):
    eligible = v34.apply_mode(frame, mode)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def evaluate_threshold(frame: pd.DataFrame, threshold: float, mode: str, rule: str, days: int):
    initials, candidates = select_candidates(frame, threshold, mode)
    routes = v32.make_routes(initials, candidates, rule)
    return {"threshold": threshold, **v32.route_stats(routes, days)}, routes


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["complete_campaigns_per_day", "failed_campaigns", "recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["failed_campaigns", "complete_campaigns_per_day", "recovery_accuracy", "recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    validation = predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = predict_window(events, features, split.validation_end, split.validation_end, None)
    rows = []
    policies = {}
    for mode in MODES:
        for rule in RULES:
            frontier = pd.DataFrame(
                [
                    {"mode": mode, "rule": rule, **evaluate_threshold(validation, threshold, mode, rule, validation_days)[0]}
                    for threshold in THRESHOLDS
                ]
            )
            chosen = choose(frontier)
            threshold = float(chosen["threshold"])
            val_stats, _ = evaluate_threshold(validation, threshold, mode, rule, validation_days)
            oos_stats, oos_routes = evaluate_threshold(oos, threshold, mode, rule, oos_days)
            name = f"v35_{MODEL_NAME}_{mode}_{rule}"
            row = {
                "model": name,
                "feature_count": len(features),
                "rolling_start_every_minutes": 10,
                "mode": mode,
                "route_rule": rule,
                "threshold": threshold,
                "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                "validation_selected_signals_per_day": val_stats["signals_per_day"],
                "validation_failures": val_stats["failed_campaigns"],
                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                "oos_failures": oos_stats["failed_campaigns"],
                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_first_accuracy": oos_stats["first_accuracy"],
                "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
            }
            rows.append(row)
            policies[name] = {"mode": mode, "route_rule": rule, "threshold": threshold, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "validation": val_stats, "oos": oos_stats}
            oos_routes.insert(0, "policy", name)
            oos_routes.to_csv(RESULTS_DIR / f"signal_audit_{MODEL_NAME}_{mode}_{rule}_v35.csv", index=False, encoding="utf-8-sig")
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows).sort_values(["oos_failures", "oos_complete_campaigns_per_day", "oos_recovery_accuracy"], ascending=[True, False, False])
    comparison.to_csv(RESULTS_DIR / "rolling_start_feasibility_v35.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v35.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v35.json").write_text(json.dumps({"rolling_start_every_minutes": 10, "feature_count": len(features), "thresholds": list(THRESHOLDS), "modes": MODES, "rules": RULES, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 每10分钟滚动起始的30m/60m合约 V35",
        "",
        "本版本假设市场每10分钟都能新开30m/60m合约；使用10m事件钟构造滚动30m/60m已完成窗口，预测t+30m/t+60m方向。该假设必须与实际合约上架时间核对。",
        "",
        "阈值和门控只在validation选择并冻结；严格总尝试为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐信号OOS路由审计保存在signal_audit_*_v35.csv。",
    ]
    (RESULTS_DIR / "REPORT_V35.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
