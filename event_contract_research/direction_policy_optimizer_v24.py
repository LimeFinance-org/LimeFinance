#!/usr/bin/env python3
"""V24: adaptive direction policies using settled previous outcomes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v24"
MODEL_NAMES = ["lgbm_group", "lgbm_pooled"]
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))
POLICIES = (
    "fixed_initial",
    "current_model",
    "opposite_last_actual",
    "follow_last_actual",
    "opposite_current_model",
    "alternate_initial",
    "opposite_majority_last3",
    "follow_majority_last3",
)


def direction_for(
    policy: str,
    attempt_index: int,
    current: pd.Series,
    previous_actuals: list[int],
    initial_direction: int,
) -> int:
    model_direction = int(current["predicted_label"])
    if policy == "fixed_initial":
        return initial_direction
    if policy == "current_model":
        return model_direction
    if policy == "opposite_current_model":
        return 1 - model_direction
    if policy == "alternate_initial":
        return initial_direction if attempt_index % 2 == 0 else 1 - initial_direction
    if not previous_actuals:
        return initial_direction
    if policy == "opposite_last_actual":
        return 1 - previous_actuals[-1]
    if policy == "follow_last_actual":
        return previous_actuals[-1]
    majority = int(sum(previous_actuals[-3:]) * 2 >= len(previous_actuals[-3:]))
    if policy == "opposite_majority_last3":
        return 1 - majority
    if policy == "follow_majority_last3":
        return majority
    raise ValueError(policy)


def recovery_rows(signals: pd.DataFrame, all_events: pd.DataFrame, policy: str) -> pd.DataFrame:
    rows = []
    grouped = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in all_events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, signal_frame in signals.groupby(["symbol", "horizon_minutes"], sort=False):
        frame = grouped[key]
        position = {timestamp: i for i, timestamp in enumerate(frame["event_time"])}
        odds = float(base.ODDS[int(key[1])])
        for _, signal in signal_frame.iterrows():
            start = position.get(signal["event_time"])
            if start is None:
                continue
            available = min(MAX_ATTEMPTS, len(frame) - start)
            complete = available >= MAX_ATTEMPTS
            initial_direction = int(signal["predicted_label"])
            actuals: list[int] = []
            cumulative_loss = 0.0
            success = False
            attempts_used = available
            first_correct = False
            equal_pnl = 0.0
            for attempt_index in range(available):
                current = frame.iloc[start + attempt_index]
                direction = direction_for(policy, attempt_index, current, actuals, initial_direction)
                actual = int(current["label"])
                stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
                correct = direction == actual
                equal_pnl += odds if correct else -1.0
                actuals.append(actual)
                if correct:
                    success = True
                    first_correct = attempt_index == 0
                    attempts_used = attempt_index + 1
                    break
                cumulative_loss += stake
            if complete:
                recovery_pnl = 1.0 if success else -cumulative_loss
                failure = int(not success)
            else:
                recovery_pnl = np.nan
                failure = np.nan
            rows.append(
                {
                    "event_time": signal["event_time"],
                    "symbol": key[0],
                    "horizon_minutes": int(key[1]),
                    "p_correct": float(signal["p_correct"]),
                    "first_correct": int(first_correct),
                    "first_pnl": odds if first_correct else -1.0,
                    "recovery_window_complete": int(complete),
                    "campaign_success": int(success) if complete else np.nan,
                    "campaign_failure": failure,
                    "attempts_used": attempts_used,
                    "recovery_pnl": recovery_pnl,
                }
            )
    return pd.DataFrame(rows)


def options_for(validation: pd.DataFrame, policy: str, days: int):
    recovery = recovery_rows(validation, validation, policy)
    options = {}
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        group_recovery = recovery[
            recovery["symbol"].eq(key[0]) & recovery["horizon_minutes"].eq(key[1])
        ]
        rows = []
        for threshold in THRESHOLDS:
            selected = group[group["p_correct"] >= threshold]
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            failures = int(complete["campaign_failure"].sum()) if not complete.empty else 0
            first_correct = (
                (selected["predicted_label"].astype(int) == selected["label"].astype(int)).mean()
                if not selected.empty else np.nan
            )
            first_pnl = float(
                np.where(
                    selected["predicted_label"].astype(int).eq(selected["label"].astype(int)),
                    selected["horizon_minutes"].map(base.ODDS),
                    -1.0,
                ).sum()
            ) if not selected.empty else 0.0
            rows.append(
                {
                    "threshold": float(threshold),
                    "signals": int(len(selected)),
                    "pnl": first_pnl,
                    "complete_campaigns": int(len(complete)),
                    "loss_rate": failures / len(complete) if len(complete) else np.nan,
                    "failed_campaigns": failures,
                }
            )
        options[key] = rows
    return options


def apply_policy(frame: pd.DataFrame, policy: dict[tuple[str, int], float]) -> pd.DataFrame:
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        pieces.append(group[group["p_correct"] >= policy.get(key, np.inf)])
    if not pieces:
        return frame.iloc[0:0].copy()
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def stats(frame: pd.DataFrame, all_events: pd.DataFrame, policy: str, days: int) -> dict:
    recovery = recovery_rows(frame, all_events, policy)
    complete = recovery[recovery["recovery_window_complete"].eq(1)]
    first = v3.v2.first_stats(frame, days)
    failures = int(complete["campaign_failure"].sum()) if not complete.empty else 0
    return {
        "signals": int(len(frame)),
        "signals_per_day": len(frame) / max(days, 1),
        "first_accuracy": float(first["accuracy"]),
        "first_pnl": float(first["pnl"]),
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_pnl": float(complete["recovery_pnl"].sum()) if not complete.empty else 0.0,
    }


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v21.build_dataset_v21()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for model_name in MODEL_NAMES:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = v21.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos = v21.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        for direction_policy in POLICIES:
            options = options_for(validation, direction_policy, validation_days)
            target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
            count, failures, pnl, threshold_policy = v6.combine_min_failures(options, target_count)
            zero_count, zero_pnl, zero_threshold_policy = v6.max_zero_failure_policy(options)
            selected_val = apply_policy(validation, threshold_policy)
            selected_oos = apply_policy(oos, threshold_policy)
            val_stats = stats(selected_val, validation, direction_policy, validation_days)
            oos_stats = stats(selected_oos, oos, direction_policy, oos_days)
            zero_oos = stats(
                apply_policy(oos, zero_threshold_policy), oos, direction_policy, oos_days
            ) if zero_threshold_policy else None
            row = {
                "model": model_name,
                "direction_policy": direction_policy,
                "validation_min_failure_signals_per_day": count / max(validation_days, 1),
                "validation_min_failures_at_40_per_day": failures,
                "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
                "validation_zero_reaches_40_per_day": zero_count >= target_count,
                "oos_min_policy_signals_per_day": oos_stats["signals_per_day"],
                "oos_min_policy_failures": oos_stats["failed_campaigns"],
                "oos_min_policy_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_min_policy_first_accuracy": oos_stats["first_accuracy"],
                "oos_min_policy_recovery_pnl": oos_stats["recovery_pnl"],
                "oos_zero_policy_signals_per_day": zero_oos["signals_per_day"] if zero_oos else 0.0,
                "oos_zero_policy_failures": zero_oos["failed_campaigns"] if zero_oos else 0,
            }
            rows.append(row)
            key = f"{model_name}__{direction_policy}"
            policies[key] = {
                "thresholds": {f"{s}_{h}": float(t) for (s, h), t in threshold_policy.items()},
                "zero_thresholds": {f"{s}_{h}": float(t) for (s, h), t in zero_threshold_policy.items()},
            }
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "direction_policy_feasibility_v24.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v24.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v24.json").write_text(
        json.dumps({"models": MODEL_NAMES, "policies": list(POLICIES), "max_total_attempts": MAX_ATTEMPTS, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 结算结果驱动的补仓方向 V24",
        "",
        "比较固定初始方向、当前模型、上一笔实际结果的相反/跟随、模型相反、交替和最近三笔多数方向；方向只使用已经结算的上一笔结果。阈值只在validation选择，最多5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V24.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
