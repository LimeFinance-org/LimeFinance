#!/usr/bin/env python3
"""Search the validation frontier for zero five-attempt failures at 40/day."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v6"
TARGET_PER_DAY = 40.0
MAX_ATTEMPTS = 5
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))


def options_with_extended_thresholds(validation: pd.DataFrame, common_days: int):
    """Use V3's exact recovery accounting with a wider threshold grid."""
    original = v3.THRESHOLDS
    try:
        v3.THRESHOLDS = THRESHOLDS
        return v3.risk_group_threshold_options(validation, common_days)
    finally:
        v3.THRESHOLDS = original


def failure_count(option: dict) -> int:
    if option["complete_campaigns"] <= 0 or not np.isfinite(option["loss_rate"]):
        return 0
    return int(round(float(option["loss_rate"]) * int(option["complete_campaigns"])))


def combine_min_failures(options, target_count: int):
    """For each exact signal count keep the fewest validation failures."""
    states = {0: (0, 0.0, {})}
    for key in sorted(options):
        next_states = {}
        for used_count, (used_failures, used_pnl, used_choices) in states.items():
            for option in options[key]:
                count = used_count + int(option["signals"])
                failures = used_failures + failure_count(option)
                pnl = used_pnl + float(option["pnl"])
                choices = dict(used_choices)
                choices[key] = float(option["threshold"])
                previous = next_states.get(count)
                score = (failures, -pnl)
                if previous is None or score < (previous[0], -previous[1]):
                    next_states[count] = (failures, pnl, choices)
        states = next_states
    feasible = [(count, value) for count, value in states.items() if count >= target_count]
    if not feasible:
        raise RuntimeError("no policy reaches the validation 40/day count")
    count, (failures, pnl, choices) = min(
        feasible, key=lambda item: (item[1][0], -item[1][1], -item[0])
    )
    return count, failures, pnl, choices


def max_zero_failure_policy(options):
    choices = {}
    total = 0
    total_pnl = 0.0
    for key in sorted(options):
        zero = [option for option in options[key] if failure_count(option) == 0]
        if not zero:
            return 0, 0.0, {}
        option = max(zero, key=lambda row: (int(row["signals"]), float(row["pnl"])))
        total += int(option["signals"])
        total_pnl += float(option["pnl"])
        choices[key] = float(option["threshold"])
    return total, total_pnl, choices


def policy_stats(policy, validation, oos, validation_days, oos_days):
    rows = []
    for label, frame, all_days in [("validation", validation, validation_days), ("oos", oos, oos_days)]:
        selected = v3.apply_policy(frame, policy)
        recovery = v3.make_recovery_rows_limit(selected, frame)
        complete = (
            recovery[recovery["recovery_window_complete"].eq(1)].copy()
            if not recovery.empty
            else recovery.copy()
        )
        first = v3.v2.first_stats(selected, all_days)
        failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
        rows.append(
            {
                "set": label,
                "selected_signals": len(selected),
                "signals_per_day": len(selected) / max(all_days, 1),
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
    validation = v3.v2.predict_window(
        events,
        split,
        "histgb_pooled",
        train_cutoff=split.train_end,
        eval_start=split.train_end,
        eval_end=split.validation_end,
    )
    oos = v3.v2.predict_window(
        events,
        split,
        "histgb_pooled",
        train_cutoff=split.validation_end,
        eval_start=split.validation_end,
        eval_end=None,
    )
    validation, oos = v3.v2.add_buckets(validation, oos)
    options = options_with_extended_thresholds(validation, validation_days)
    target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
    count, failures, pnl, min_failure_policy = combine_min_failures(options, target_count)
    zero_count, zero_pnl, zero_policy = max_zero_failure_policy(options)
    zero_reaches_target = zero_count >= target_count
    min_policy_stats = policy_stats(
        min_failure_policy, validation, oos, validation_days, oos_days
    )
    zero_stats = (
        policy_stats(zero_policy, validation, oos, validation_days, oos_days)
        if zero_policy
        else pd.DataFrame()
    )

    group_rows = []
    for key in sorted(options):
        zero = [row for row in options[key] if failure_count(row) == 0]
        group_rows.append(
            {
                "symbol": key[0],
                "horizon_minutes": key[1],
                "max_zero_failure_signals": max((int(row["signals"]) for row in zero), default=0),
                "max_zero_failure_signals_per_day": max(
                    (int(row["signals"]) for row in zero), default=0
                )
                / max(validation_days, 1),
                "zero_failure_thresholds": ",".join(
                    f"{row['threshold']:.3f}" for row in zero
                ),
            }
        )
    pd.DataFrame(group_rows).to_csv(
        RESULTS_DIR / "zero_failure_group_capacity_v6.csv", index=False, encoding="utf-8-sig"
    )
    min_policy_stats.to_csv(
        RESULTS_DIR / "minimum_failure_policy_stats_v6.csv", index=False, encoding="utf-8-sig"
    )
    zero_stats.to_csv(
        RESULTS_DIR / "maximum_zero_failure_policy_stats_v6.csv", index=False, encoding="utf-8-sig"
    )
    metadata = {
        "thresholds_min": min(THRESHOLDS),
        "thresholds_max": max(THRESHOLDS),
        "target_validation_signals_per_day": TARGET_PER_DAY,
        "target_validation_count": target_count,
        "minimum_failure_policy": {f"{s}_{h}": t for (s, h), t in min_failure_policy.items()},
        "minimum_failure_validation_count": count,
        "minimum_failure_validation_failures": failures,
        "maximum_zero_failure_validation_count": zero_count,
        "maximum_zero_failure_validation_reaches_40_per_day": zero_reaches_target,
        "maximum_zero_failure_policy": {
            f"{s}_{h}": t for (s, h), t in zero_policy.items()
        },
    }
    (RESULTS_DIR / "run_metadata_v6.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 五笔内100%可行性搜索 V6",
        "",
        f"阈值搜索范围：p_correct {min(THRESHOLDS):.3f} 至 {max(THRESHOLDS):.3f}；目标 validation 日均至少 {TARGET_PER_DAY:g} 个信号。",
        "所有组合只用 validation 选择，OOS 仅用于冻结策略后的检验。",
        "",
        "## 每组零失败容量",
        "",
        pd.DataFrame(group_rows).to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 日均40约束下最少失败策略",
        "",
        f"Validation 最少失败战役：{failures}；信号数：{count}；阈值：{metadata['minimum_failure_policy']}。",
        min_policy_stats.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 最大零失败策略",
        "",
        f"Validation 最大零失败信号数：{zero_count}，是否达到日均40：{zero_reaches_target}；阈值：{metadata['maximum_zero_failure_policy']}。",
        zero_stats.to_markdown(index=False, floatfmt=".4f") if not zero_stats.empty else "没有可用的零失败组合。",
        "",
        "若 validation 的零失败容量本身低于40/天，则‘五笔成功率100% + 日均40’在当前特征、阈值族和时间段内没有可行政策；若 validation 可行但 OOS 失败，说明100%不能跨阶段泛化。",
    ]
    (RESULTS_DIR / "REPORT_V6.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "validation_min_failures_at_40_per_day": failures,
                "validation_min_policy_count": count,
                "validation_max_zero_failure_count": zero_count,
                "validation_max_zero_failure_per_day": zero_count / max(validation_days, 1),
                "zero_policy_reaches_40_per_day": zero_reaches_target,
                "min_policy_oos": min_policy_stats[min_policy_stats["set"].eq("oos")].to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
