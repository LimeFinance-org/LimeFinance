#!/usr/bin/env python3
"""V10: test adaptive retry directions instead of repeating the initial side."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v10"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))
MODELS = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group"]


def adaptive_recovery_rows(signals: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    """At each retry use the current event's newly predicted direction."""
    rows = []
    all_grouped = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in all_events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    signal_grouped = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in signals.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, signal_frame in signal_grouped.items():
        symbol, horizon = key
        frame = all_grouped[key]
        positions = {timestamp: i for i, timestamp in enumerate(frame["event_time"])}
        odds = float(base.ODDS[horizon])
        for _, signal in signal_frame.iterrows():
            position = positions.get(signal["event_time"])
            if position is None:
                continue
            remaining = len(frame) - position
            available = min(MAX_ATTEMPTS, remaining)
            complete = remaining >= MAX_ATTEMPTS
            success = False
            first_correct = False
            attempts_used = available
            equal_pnl = 0.0
            directions = []
            for offset in range(available):
                attempt = frame.iloc[position + offset]
                direction = int(attempt["predicted_label"])
                actual = int(attempt["label"])
                directions.append("UP" if direction else "DOWN")
                correct = direction == actual
                equal_pnl += odds if correct else -1.0
                if correct:
                    first_correct = offset == 0
                    success = True
                    attempts_used = offset + 1
                    break
            if complete:
                recovery_pnl = 1.0 if success else -v3.max_exposure(odds, MAX_ATTEMPTS)
            else:
                recovery_pnl = np.nan
            rows.append(
                {
                    "signal_id": f"{symbol}_{horizon}_{signal['event_time'].isoformat()}",
                    "event_time": signal["event_time"],
                    "settlement_time_initial": signal["event_time"] + pd.Timedelta(minutes=horizon),
                    "symbol": symbol,
                    "horizon_minutes": horizon,
                    "odds": odds,
                    "direction": signal["direction"],
                    "adaptive_directions": ">".join(directions),
                    "p_up": signal["p_up"],
                    "p_correct": signal["p_correct"],
                    "probability_bucket": signal["probability_bucket"],
                    "validation_bucket_accuracy": signal.get("validation_bucket_accuracy", np.nan),
                    "expected_edge": signal["p_correct"] * odds - (1.0 - signal["p_correct"]),
                    "first_correct": int(first_correct),
                    "first_attempt_equal_stake_pnl": odds if first_correct else -1.0,
                    "recovery_window_complete": int(complete),
                    "recovery_available_attempts": available,
                    "campaign_success_within_5_total_attempts": int(success) if complete else np.nan,
                    "campaign_loss_after_5_total_attempts": int(not success) if complete else np.nan,
                    "topups_used": attempts_used - 1 if complete or success else np.nan,
                    "attempts_used": attempts_used,
                    "equal_stake_campaign_pnl": equal_pnl if complete else np.nan,
                    "recovery_stake_campaign_pnl": recovery_pnl,
                    "max_exposure_if_all_5_attempts_wrong": v3.max_exposure(odds, MAX_ATTEMPTS),
                    "label": int(signal["label"]),
                    "future_return_initial": signal["future_return"],
                }
            )
    return pd.DataFrame(rows)


def adaptive_options(validation: pd.DataFrame, common_days: int):
    options = {}
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        rows = []
        for threshold in THRESHOLDS:
            selected = group[group["p_correct"] >= threshold].copy()
            first = v3.v2.first_stats(selected, common_days)
            recovery = adaptive_recovery_rows(selected, validation)
            complete = recovery[recovery["recovery_window_complete"].eq(1)] if not recovery.empty else recovery
            failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
            loss_rate = failures / len(complete) if not complete.empty else np.nan
            rows.append(
                {
                    "threshold": float(threshold),
                    **first,
                    "complete_campaigns": len(complete),
                    "loss_rate": loss_rate,
                    "recovery_stake_pnl": complete["recovery_stake_campaign_pnl"].sum()
                    if not complete.empty
                    else 0.0,
                }
            )
        options[key] = rows
    return options


def adaptive_policy_stats(policy, validation, oos, validation_days, oos_days):
    rows = []
    for name, frame, days in [("validation", validation, validation_days), ("oos", oos, oos_days)]:
        selected = v3.apply_policy(frame, policy)
        recovery = adaptive_recovery_rows(selected, frame)
        complete = recovery[recovery["recovery_window_complete"].eq(1)] if not recovery.empty else recovery
        first = v3.v2.first_stats(selected, days)
        failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
        rows.append(
            {
                "set": name,
                "selected_signals": len(selected),
                "signals_per_day": len(selected) / max(days, 1),
                "first_accuracy": first["accuracy"],
                "first_pnl": first["pnl"],
                "complete_campaigns": len(complete),
                "failed_campaigns": failures,
                "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
                "recovery_stake_pnl": complete["recovery_stake_campaign_pnl"].sum()
                if not complete.empty
                else 0.0,
            }
        )
    return pd.DataFrame(rows)


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"model": model_name, "status": "fit"}), flush=True)
        validation = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end
        )
        oos = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        original = v3.THRESHOLDS
        try:
            options = adaptive_options(validation, validation_days)
        finally:
            v3.THRESHOLDS = original
        target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
        count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
        zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
        min_stats = adaptive_policy_stats(min_policy, validation, oos, validation_days, oos_days)
        min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
        if zero_policy:
            zero_stats = adaptive_policy_stats(zero_policy, validation, oos, validation_days, oos_days)
            zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0]
        else:
            zero_oos = None
        row = {
            "model": model_name,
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
            "min_failure_policy": {f"{s}_{h}": t for (s, h), t in min_policy.items()},
            "zero_failure_policy": {f"{s}_{h}": t for (s, h), t in zero_policy.items()},
        }
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "adaptive_retry_feasibility_v10.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v10.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 自适应补仓方向 V10",
        "",
        "每次补仓使用当时最新模型方向，不固定沿用初始方向；最多5次总尝试。阈值只用 validation 选择。",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "如果自适应方向仍不能在validation达到40/天零失败，则固定初始方向不是100%目标的唯一限制。",
    ]
    (RESULTS_DIR / "REPORT_V10.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
