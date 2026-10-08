#!/usr/bin/env python3
"""V23: recent-regime training windows under the strict five-attempt rule."""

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
RESULTS_DIR = MODULE_DIR / "results_v23"
MODEL_NAME = "lgbm_group"
WINDOW_DAYS = (30, 45, 60, 90, 120, 180)
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def predict_recent(
    events: pd.DataFrame,
    model_name: str,
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
    window_days: int,
) -> pd.DataFrame:
    outputs = []
    grouped = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    train_start = train_cutoff - pd.Timedelta(days=window_days)
    for _, group in events.groupby(grouped, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[
            group["event_time"].ge(train_start)
            & group["event_time"].lt(train_cutoff)
            & label_end.le(train_cutoff)
        ]
        evaluation = group[group["event_time"].ge(eval_start)].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end
            ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = v21.make_fast_estimator(model_name)
        model.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v23_{model_name}_{window_days}d"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for window {window_days}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def evaluate_window(
    validation: pd.DataFrame,
    oos: pd.DataFrame,
    validation_days: int,
    oos_days: int,
) -> tuple[dict, dict]:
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
    policy = {
        "min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()},
        "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()},
    }
    return row, policy


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v21.build_dataset_v21()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for window_days in WINDOW_DAYS:
        print(json.dumps({"status": "fit", "window_days": window_days}), flush=True)
        validation = predict_recent(
            events, MODEL_NAME, split.train_end, split.train_end, split.validation_end, window_days
        )
        oos = predict_recent(
            events, MODEL_NAME, split.validation_end, split.validation_end, None, window_days
        )
        row, policy = evaluate_window(validation, oos, validation_days, oos_days)
        row = {"model": f"v23_{MODEL_NAME}", "window_days": window_days, **row}
        rows.append(row)
        policies[str(window_days)] = policy
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "recent_window_feasibility_v23.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v23.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v23.json").write_text(
        json.dumps(
            {
                "model": MODEL_NAME,
                "windows_days": list(WINDOW_DAYS),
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
        "# 近期行情窗口训练 V23",
        "",
        "主模型只使用信号时间前30/45/60/90/120/180天的完整样本训练；阈值只在validation选择，OOS冻结检验。严格为初始1次+最多4次补仓，共5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V23.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
