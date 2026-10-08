#!/usr/bin/env python3
"""V18: time-of-day threshold allocation with strict walk-forward scoring."""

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
RESULTS_DIR = MODULE_DIR / "results_v18"
MODELS = ["histgb_pooled", "lgbm_pooled", "histgb_group", "lgbm_group"]
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))


def add_slot(frame: pd.DataFrame, slot_hours: int) -> pd.DataFrame:
    output = frame.copy()
    output["time_slot"] = (output["event_time"].dt.hour // slot_hours).astype(int)
    return output


def recovery_for_selected(selected: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    return v3.make_recovery_rows_limit(selected, all_events)


def options_for(validation: pd.DataFrame, all_events: pd.DataFrame, slot_hours: int):
    validation = add_slot(validation, slot_hours)
    recovery = recovery_for_selected(validation, validation)
    recovery = recovery.merge(
        validation[["event_time", "symbol", "horizon_minutes", "time_slot"]],
        on=["event_time", "symbol", "horizon_minutes"],
        how="left",
    )
    options = {}
    for key, group in validation.groupby(["symbol", "horizon_minutes", "time_slot"], sort=True):
        symbol, horizon, slot = key
        group_recovery = recovery[
            recovery["symbol"].eq(symbol)
            & recovery["horizon_minutes"].eq(horizon)
            & recovery["time_slot"].eq(slot)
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
    return options, validation


def apply_policy(frame: pd.DataFrame, policy, slot_hours: int) -> pd.DataFrame:
    output = add_slot(frame, slot_hours)
    pieces = []
    for key, group in output.groupby(["symbol", "horizon_minutes", "time_slot"], sort=False):
        pieces.append(group[group["p_correct"] >= policy.get(key, 1.0)])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else output.iloc[0:0].copy()


def stats(policy, validation, oos, validation_days, oos_days, slot_hours):
    rows = []
    for name, frame, days in [("validation", validation, validation_days), ("oos", oos, oos_days)]:
        selected = apply_policy(frame, policy, slot_hours)
        all_events = add_slot(frame, slot_hours)
        recovery = recovery_for_selected(selected, all_events)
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
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"status": "fit", "model": model_name}, ensure_ascii=False), flush=True)
        validation = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        for slot_hours in [6, 4]:
            variant = f"{model_name}_slot{slot_hours}h"
            options, validation_slotted = options_for(validation, validation, slot_hours)
            target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
            count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
            zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
            min_stats = stats(min_policy, validation, oos, validation_days, oos_days, slot_hours)
            min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
            zero_stats = stats(zero_policy, validation, oos, validation_days, oos_days, slot_hours) if zero_policy else pd.DataFrame()
            zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
            row = {
                "variant": variant,
                "slot_hours": slot_hours,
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
            policies[variant] = {
                "min_failure_policy": {f"{s}_{h}_{slot}": float(t) for (s, h, slot), t in min_policy.items()},
                "zero_failure_policy": {f"{s}_{h}_{slot}": float(t) for (s, h, slot), t in zero_policy.items()},
            }
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "session_threshold_feasibility_v18.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v18.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "models": MODELS,
        "slot_hours": [6, 4],
        "max_total_attempts": MAX_ATTEMPTS,
        "selection_set": "validation only",
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v18.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# UTC时段分层阈值 V18",
        "",
        "按UTC 6小时/4小时时段为每个币种-周期单独选择p_correct阈值；时段标签只由信号时间决定，阈值只在validation选择。最多5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V18.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
