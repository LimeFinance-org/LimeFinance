#!/usr/bin/env python3
"""V30: direct five-window model augmented with causal label-state features."""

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
RESULTS_DIR = MODULE_DIR / "results_v30"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
DIRECT_THRESHOLDS = tuple(np.round(np.arange(0.85, 1.001, 0.005), 3))
MODEL_NAMES = ["lgbm_group", "lgbm_pooled"]


def add_state_and_targets(events: pd.DataFrame) -> pd.DataFrame:
    output = events.copy()
    output["target_end"] = output["event_time"] + pd.to_timedelta(
        output["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    output["window_complete"] = 0
    output["all_up_5"] = np.nan
    output["all_down_5"] = np.nan
    for column in ["state_last", "state_prev", "state_rate_3", "state_rate_5", "state_flip_rate_3", "state_run_length"]:
        output[column] = np.nan
    feature_frames = []
    for _, frame in output.groupby(["symbol", "horizon_minutes"], sort=False):
        frame = frame.sort_values("event_time").copy()
        labels = frame["label"].astype(float)
        prior = labels.shift(1)
        previous = labels.shift(2)
        frame["state_last"] = prior
        frame["state_prev"] = previous
        frame["state_rate_3"] = prior.rolling(3, min_periods=3).mean()
        frame["state_rate_5"] = prior.rolling(5, min_periods=5).mean()
        frame["state_flip_rate_3"] = prior.diff().abs().rolling(3, min_periods=3).mean()
        run = np.ones(len(frame), dtype=float)
        prior_values = prior.to_numpy()
        for index in range(1, len(run)):
            if np.isfinite(prior_values[index]) and prior_values[index] == prior_values[index - 1]:
                run[index] = run[index - 1] + 1.0
        frame["state_run_length"] = run
        labels_int = labels.astype(int).to_numpy()
        indices = frame.index.to_list()
        for position, index in enumerate(indices):
            if position + MAX_ATTEMPTS <= len(labels_int):
                window = labels_int[position : position + MAX_ATTEMPTS]
                output.loc[index, "window_complete"] = 1
                output.loc[index, "all_up_5"] = int(np.all(window == 1))
                output.loc[index, "all_down_5"] = int(np.all(window == 0))
        feature_frames.append(frame[["event_time", "symbol", "horizon_minutes", "state_last", "state_prev", "state_rate_3", "state_rate_5", "state_flip_rate_3", "state_run_length"]])
    state = pd.concat(feature_frames, ignore_index=True)
    output = output.drop(columns=["state_last", "state_prev", "state_rate_3", "state_rate_5", "state_flip_rate_3", "state_run_length"])
    return output.merge(state, on=["event_time", "symbol", "horizon_minutes"], how="left", validate="one_to_one")


STATE_FEATURES = ["state_last", "state_prev", "state_rate_3", "state_rate_5", "state_flip_rate_3", "state_run_length"]
FEATURE_COLUMNS = list(dict.fromkeys(v21.FEATURE_COLUMNS + STATE_FEATURES))


def fit_target_model(model_name, x, y):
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
        train = group[(group["event_time"] < train_cutoff) & group["target_end"].le(train_cutoff) & group["window_complete"].eq(1)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["target_end"] <= eval_end].copy()
        if train.empty or evaluation.empty or train["all_up_5"].nunique() < 2 or train["all_down_5"].nunique() < 2:
            continue
        up = fit_target_model(model_name, train[FEATURE_COLUMNS], train["all_up_5"])
        down = fit_target_model(model_name, train[FEATURE_COLUMNS], train["all_down_5"])
        x_eval = evaluation[FEATURE_COLUMNS]
        evaluation["p_all_up_5"] = up.predict_proba(x_eval)[:, 1]
        evaluation["p_all_down_5"] = down.predict_proba(x_eval)[:, 1]
        evaluation["p_success_up_5"] = 1.0 - evaluation["p_all_down_5"]
        evaluation["p_success_down_5"] = 1.0 - evaluation["p_all_up_5"]
        evaluation["p_correct"] = evaluation[["p_success_up_5", "p_success_down_5"]].max(axis=1)
        evaluation["predicted_label"] = (evaluation["p_success_up_5"] >= evaluation["p_success_down_5"]).astype(int)
        evaluation["p_up"] = evaluation["p_success_up_5"]
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v30_{model_name}"
        outputs.append(evaluation)
    return pd.concat(outputs, ignore_index=True).sort_values(["event_time", "symbol", "horizon_minutes"])


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = add_state_and_targets(v21.build_dataset_v21())
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows, policies = [], {}
    original = v3.THRESHOLDS
    try:
        v3.THRESHOLDS = DIRECT_THRESHOLDS
        for model_name in MODEL_NAMES:
            print(json.dumps({"status": "fit", "model": model_name}), flush=True)
            validation = direct_predictions(events, model_name, split.train_end, split.train_end, split.validation_end)
            oos = direct_predictions(events, model_name, split.validation_end, split.validation_end, None)
            validation, oos = v3.v2.add_buckets(validation, oos)
            options = v3.risk_group_threshold_options(validation, validation_days)
            target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
            count, failures, _, min_policy = v6.combine_min_failures(options, target_count)
            zero_count, _, zero_policy = v6.max_zero_failure_policy(options)
            min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
            min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
            zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days) if zero_policy else pd.DataFrame()
            zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
            row = {
                "model": f"v30_{model_name}",
                "validation_min_failure_signals_per_day": count / max(validation_days, 1),
                "validation_min_failures_at_40_per_day": failures,
                "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
                "validation_zero_reaches_40_per_day": zero_count >= target_count,
                "oos_min_policy_signals_per_day": float(min_oos["signals_per_day"]),
                "oos_min_policy_failures": int(min_oos["failed_campaigns"]),
                "oos_min_policy_recovery_accuracy": float(min_oos["recovery_accuracy"]),
                "oos_zero_policy_signals_per_day": float(zero_oos["signals_per_day"]) if zero_oos is not None else 0.0,
                "oos_zero_policy_failures": int(zero_oos["failed_campaigns"]) if zero_oos is not None else 0,
            }
            rows.append(row)
            policies[model_name] = {"min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()}, "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()}}
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    finally:
        v3.THRESHOLDS = original
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "direct_state_feasibility_v30.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v30.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V30.md").write_text("\n".join(["# 状态增强直接五笔模型 V30", "", "将过去已结算方向状态直接加入未来五笔全错模型；阈值只用validation选择，严格初始1次+最多4次补仓。", "", comparison.to_markdown(index=False, floatfmt=".4f")]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
