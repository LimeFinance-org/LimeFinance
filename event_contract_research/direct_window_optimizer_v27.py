#!/usr/bin/env python3
"""V27: direct five-window all-up/all-down probability with V21 features."""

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
RESULTS_DIR = MODULE_DIR / "results_v27"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
DIRECT_THRESHOLDS = tuple(np.round(np.arange(0.85, 1.001, 0.005), 3))
MODEL_NAMES = ["lgbm_group", "lgbm_pooled"]


def add_window_targets(events: pd.DataFrame) -> pd.DataFrame:
    output = events.copy()
    output["target_end"] = output["event_time"] + pd.to_timedelta(
        output["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    output["window_complete"] = 0
    output["all_up_5"] = np.nan
    output["all_down_5"] = np.nan
    for _, frame in output.groupby(["symbol", "horizon_minutes"], sort=False):
        frame = frame.sort_values("event_time")
        indices = frame.index.to_list()
        labels = frame["label"].astype(int).to_numpy()
        for position, index in enumerate(indices):
            if position + MAX_ATTEMPTS > len(labels):
                continue
            window = labels[position : position + MAX_ATTEMPTS]
            output.loc[index, "window_complete"] = 1
            output.loc[index, "all_up_5"] = int(np.all(window == 1))
            output.loc[index, "all_down_5"] = int(np.all(window == 0))
    return output


def fit_target_model(model_name: str, x: pd.DataFrame, y: pd.Series):
    model = v21.make_fast_estimator(model_name)
    positives = max(int(y.sum()), 1)
    negatives = max(len(y) - positives, 1)
    weight = min(20.0, negatives / positives)
    model.fit(x, y.astype(int), classifier__sample_weight=np.where(y.to_numpy() == 1, weight, 1.0))
    return model


def direct_predictions(events, model_name, train_cutoff, eval_start, eval_end):
    outputs = []
    grouped = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    for _, group in events.groupby(grouped, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        train = group[
            (group["event_time"] < train_cutoff)
            & group["target_end"].le(train_cutoff)
            & group["window_complete"].eq(1)
        ].copy()
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["target_end"] <= eval_end].copy()
        if train.empty or evaluation.empty:
            continue
        if train["all_up_5"].nunique() < 2 or train["all_down_5"].nunique() < 2:
            continue
        up_model = fit_target_model(model_name, train[v21.FEATURE_COLUMNS], train["all_up_5"])
        down_model = fit_target_model(model_name, train[v21.FEATURE_COLUMNS], train["all_down_5"])
        x_eval = evaluation[v21.FEATURE_COLUMNS]
        evaluation["p_all_up_5"] = up_model.predict_proba(x_eval)[:, 1]
        evaluation["p_all_down_5"] = down_model.predict_proba(x_eval)[:, 1]
        evaluation["p_success_up_5"] = 1.0 - evaluation["p_all_down_5"]
        evaluation["p_success_down_5"] = 1.0 - evaluation["p_all_up_5"]
        evaluation["p_correct"] = evaluation[["p_success_up_5", "p_success_down_5"]].max(axis=1)
        evaluation["predicted_label"] = (
            evaluation["p_success_up_5"] >= evaluation["p_success_down_5"]
        ).astype(int)
        evaluation["p_up"] = evaluation["p_success_up_5"]
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v27_{model_name}"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_name}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = add_window_targets(v21.build_dataset_v21())
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    original_thresholds = v3.THRESHOLDS
    try:
        v3.THRESHOLDS = DIRECT_THRESHOLDS
        for model_name in MODEL_NAMES:
            print(json.dumps({"status": "fit", "model": model_name}), flush=True)
            validation = direct_predictions(
                events, model_name, split.train_end, split.train_end, split.validation_end
            )
            oos = direct_predictions(
                events, model_name, split.validation_end, split.validation_end, None
            )
            validation, oos = v3.v2.add_buckets(validation, oos)
            options = v3.risk_group_threshold_options(validation, validation_days)
            target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
            count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
            zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
            min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
            min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
            zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days) if zero_policy else pd.DataFrame()
            zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
            row = {
                "model": f"v27_{model_name}",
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
    finally:
        v3.THRESHOLDS = original_thresholds
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "direct_window_feasibility_v27.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v27.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = [
        "# 直接五笔窗口预测 V27", "",
        "模型直接估计未来五个同周期结果全涨/全跌的概率，再用1减去对立方向全错概率作为五笔成功概率；阈值只在validation选择，严格初始1次+最多4次补仓。", "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V27.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
