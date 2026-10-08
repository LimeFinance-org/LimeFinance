#!/usr/bin/env python3
"""V14: search executable retry-direction policies using settled outcomes."""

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
RESULTS_DIR = MODULE_DIR / "results_v14"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))
MODELS = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group"]


def direction_for(
    policy: str,
    attempt: int,
    current: pd.Series,
    prior_actuals: list[int],
    initial_direction: int,
) -> int:
    model_direction = int(current["predicted_label"])
    if attempt == 0:
        return model_direction
    last_actual = int(prior_actuals[-1])
    if policy == "fixed_initial":
        return int(initial_direction)
    if policy == "current_model":
        return model_direction
    if policy == "follow_last_actual":
        return last_actual
    if policy == "opposite_last_actual":
        return 1 - last_actual
    if policy == "opposite_current_model":
        return 1 - model_direction
    if policy == "majority_last3":
        window = prior_actuals[-3:]
        return int(sum(window) >= (len(window) / 2.0))
    if policy == "opposite_majority_last3":
        window = prior_actuals[-3:]
        return 1 - int(sum(window) >= (len(window) / 2.0))
    if policy.startswith("model_else_opposite_last_"):
        cutoff = float(policy.rsplit("_", 1)[-1])
        return model_direction if float(current["p_correct"]) >= cutoff else 1 - last_actual
    if policy.startswith("model_else_follow_last_"):
        cutoff = float(policy.rsplit("_", 1)[-1])
        return model_direction if float(current["p_correct"]) >= cutoff else last_actual
    raise ValueError(policy)


def recovery_rows(signals: pd.DataFrame, all_events: pd.DataFrame, policy: str) -> pd.DataFrame:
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
            pnl = 0.0
            prior_actuals: list[int] = []
            directions: list[str] = []
            for offset in range(available):
                current = frame.iloc[position + offset]
                direction = direction_for(
                    policy, offset, current, prior_actuals, int(signal["predicted_label"])
                )
                actual = int(current["label"])
                directions.append("UP" if direction else "DOWN")
                correct = direction == actual
                pnl += odds if correct else -1.0
                prior_actuals.append(actual)
                if correct:
                    first_correct = offset == 0
                    success = True
                    attempts_used = offset + 1
                    break
            rows.append(
                {
                    "event_time": signal["event_time"],
                    "symbol": symbol,
                    "horizon_minutes": horizon,
                    "adaptive_policy": policy,
                    "directions": ">".join(directions),
                    "recovery_window_complete": int(complete),
                    "campaign_success_within_5_total_attempts": int(success) if complete else np.nan,
                    "campaign_loss_after_5_total_attempts": int(not success) if complete else np.nan,
                    "first_correct": int(first_correct),
                    "attempts_used": attempts_used,
                    "topups_used": attempts_used - 1,
                    "equal_stake_campaign_pnl": pnl if complete else np.nan,
                    "recovery_stake_campaign_pnl": 1.0 if success else -v3.max_exposure(odds, MAX_ATTEMPTS),
                }
            )
    return pd.DataFrame(rows)


def policy_names() -> list[str]:
    names = [
        "fixed_initial", "current_model", "follow_last_actual", "opposite_last_actual",
        "opposite_current_model", "majority_last3", "opposite_majority_last3",
    ]
    for cutoff in [0.55, 0.58, 0.60, 0.63]:
        names.extend([
            f"model_else_opposite_last_{cutoff:.2f}",
            f"model_else_follow_last_{cutoff:.2f}",
        ])
    return names


def options_for(validation: pd.DataFrame, policy: str) -> dict[tuple[str, int], list[dict]]:
    options = {}
    recovery = recovery_rows(validation, validation, policy)
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        symbol, horizon = key
        group_recovery = recovery[
            recovery["symbol"].eq(symbol) & recovery["horizon_minutes"].eq(horizon)
        ]
        rows = []
        for threshold in THRESHOLDS:
            selected = group[group["p_correct"] >= threshold]
            first = v3.v2.first_stats(selected, 1)
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
            rows.append(
                {
                    "threshold": float(threshold),
                    "signals": int(first["signals"]),
                    "pnl": float(first["pnl"]),
                    "complete_campaigns": int(len(complete)),
                    "loss_rate": failures / len(complete) if len(complete) else np.nan,
                }
            )
        options[key] = rows
    return options


def apply_policy(frame: pd.DataFrame, threshold_policy: dict[tuple[str, int], float]) -> pd.DataFrame:
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        pieces.append(group[group["p_correct"] >= threshold_policy.get(key, 1.0)])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else frame.iloc[0:0].copy()


def stats(threshold_policy, direction_policy, validation, oos, validation_days, oos_days):
    rows = []
    for name, frame, days in [("validation", validation, validation_days), ("oos", oos, oos_days)]:
        selected = apply_policy(frame, threshold_policy)
        recovery = recovery_rows(selected, frame, direction_policy)
        complete = recovery[recovery["recovery_window_complete"].eq(1)]
        first = v3.v2.first_stats(selected, days)
        failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
        rows.append(
            {
                "set": name,
                "selected_signals": int(len(selected)),
                "signals_per_day": len(selected) / max(days, 1),
                "first_accuracy": first["accuracy"],
                "first_pnl": first["pnl"],
                "complete_campaigns": int(len(complete)),
                "failed_campaigns": failures,
                "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
                "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
            }
        )
    return pd.DataFrame(rows)


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    results = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        for direction_policy in policy_names():
            options = options_for(validation, direction_policy)
            target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
            count, failures, pnl, threshold_policy = v6.combine_min_failures(options, target_count)
            zero_count, zero_pnl, zero_threshold_policy = v6.max_zero_failure_policy(options)
            min_stats = stats(threshold_policy, direction_policy, validation, oos, validation_days, oos_days)
            min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
            zero_stats = stats(zero_threshold_policy, direction_policy, validation, oos, validation_days, oos_days) if zero_threshold_policy else pd.DataFrame()
            zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
            row = {
                "model": model_name,
                "direction_policy": direction_policy,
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
            results.append(row)
            policies[f"{model_name}__{direction_policy}"] = {
                "min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in threshold_policy.items()},
                "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_threshold_policy.items()},
            }
        print(json.dumps({"model": model_name, "status": "done"}), flush=True)

    comparison = pd.DataFrame(results)
    comparison.to_csv(RESULTS_DIR / "retry_direction_feasibility_v14.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v14.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "models": MODELS,
        "direction_policies": policy_names(),
        "max_total_attempts": MAX_ATTEMPTS,
        "selection_set": "validation only",
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v14.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 补仓方向策略搜索 V14",
        "",
        "补仓时允许使用已经结算的上一笔结果，并比较跟随、反向、当前模型及低置信度切换规则；所有方向在当时均可执行，最多5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V14.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
