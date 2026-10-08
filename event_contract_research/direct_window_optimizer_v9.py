#!/usr/bin/env python3
"""Directly model the probability of at least one hit within five attempts."""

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
RESULTS_DIR = MODULE_DIR / "results_v9"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
DIRECT_THRESHOLDS = tuple(np.round(np.arange(0.900, 1.001, 0.005), 3))
MODELS = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group"]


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
        for pos, index in enumerate(indices):
            if pos + MAX_ATTEMPTS > len(labels):
                continue
            window = labels[pos : pos + MAX_ATTEMPTS]
            output.loc[index, "window_complete"] = 1
            output.loc[index, "all_up_5"] = int(np.all(window == 1))
            output.loc[index, "all_down_5"] = int(np.all(window == 0))
    return output


def fit_target_model(model_name: str, x: pd.DataFrame, y: pd.Series):
    model = v3.v2.make_estimator(model_name)
    positives = max(int(y.sum()), 1)
    negatives = max(len(y) - positives, 1)
    weights = np.where(y.to_numpy() == 1, min(20.0, negatives / positives), 1.0)
    model.fit(x, y.astype(int), classifier__sample_weight=weights)
    return model


def direct_predictions(
    events: pd.DataFrame,
    split: base.Split,
    model_name: str,
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    output_frames = []
    grouped = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    base_name = model_name.replace("direct_", "")
    for _, group in events.groupby(grouped, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon * MAX_ATTEMPTS)
        train = group[
            (group["event_time"] < train_cutoff)
            & (label_end <= train_cutoff)
            & group["window_complete"].eq(1)
        ].copy()
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["target_end"] <= eval_end].copy()
        if train.empty or evaluation.empty:
            continue
        if train["all_up_5"].nunique() < 2 or train["all_down_5"].nunique() < 2:
            continue
        x_train = train[base.FEATURE_COLUMNS]
        up_model = fit_target_model(base_name, x_train, train["all_up_5"])
        down_model = fit_target_model(base_name, x_train, train["all_down_5"])
        x_eval = evaluation[base.FEATURE_COLUMNS]
        evaluation["p_all_up_5"] = up_model.predict_proba(x_eval)[:, 1]
        evaluation["p_all_down_5"] = down_model.predict_proba(x_eval)[:, 1]
        evaluation["p_success_up_5"] = 1.0 - evaluation["p_all_down_5"]
        evaluation["p_success_down_5"] = 1.0 - evaluation["p_all_up_5"]
        evaluation["p_correct"] = evaluation[["p_success_up_5", "p_success_down_5"]].max(axis=1)
        evaluation["p_up"] = evaluation["p_success_up_5"]
        evaluation["predicted_label"] = (
            evaluation["p_success_up_5"] >= evaluation["p_success_down_5"]
        ).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"direct_{model_name}"
        output_frames.append(evaluation)
    if not output_frames:
        raise RuntimeError(f"no direct predictions for {model_name}")
    return pd.concat(output_frames, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def add_direct_buckets(validation: pd.DataFrame, oos: pd.DataFrame):
    bins = [0.0, 0.95, 0.97, 0.98, 0.985, 0.99, 0.995, 1.000001]
    labels = ["<95%", "95-97%", "97-98%", "98-98.5%", "98.5-99%", "99-99.5%", "99.5%+"]
    validation = validation.copy()
    oos = oos.copy()
    for frame in [validation, oos]:
        frame["probability_bucket"] = pd.cut(
            frame["p_correct"], bins=bins, labels=labels, right=False, include_lowest=True
        )
    validation["first_correct"] = (
        validation["predicted_label"].astype(int) == validation["label"].astype(int)
    ).astype(int)
    bucket = (
        validation.groupby(["symbol", "horizon_minutes", "probability_bucket"], observed=False)
        .agg(validation_bucket_accuracy=("first_correct", "mean"))
        .reset_index()
    )
    mapping = bucket.set_index(["symbol", "horizon_minutes", "probability_bucket"])[
        "validation_bucket_accuracy"
    ]
    oos["validation_bucket_accuracy"] = [
        float(mapping.get((row.symbol, int(row.horizon_minutes), row.probability_bucket), np.nan))
        for row in oos.itertuples()
    ]
    return validation, oos


def evaluate_model(model_name: str, validation: pd.DataFrame, oos: pd.DataFrame, validation_days: int, oos_days: int):
    original = v3.THRESHOLDS
    try:
        v3.THRESHOLDS = DIRECT_THRESHOLDS
        options = v3.risk_group_threshold_options(validation, validation_days)
    finally:
        v3.THRESHOLDS = original
    target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
    count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
    zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
    min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
    min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
    if zero_policy:
        zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days)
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
    policy = {
        "min_failure_policy": {f"{s}_{h}": t for (s, h), t in min_policy.items()},
        "zero_failure_policy": {f"{s}_{h}": t for (s, h), t in zero_policy.items()},
    }
    return row, policy


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = add_window_targets(base.build_dataset())
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"model": model_name, "status": "fit"}), flush=True)
        validation = direct_predictions(
            events, split, model_name, split.train_end, split.train_end, split.validation_end
        )
        oos = direct_predictions(
            events, split, model_name, split.validation_end, split.validation_end, None
        )
        validation, oos = add_direct_buckets(validation, oos)
        row, policy = evaluate_model(model_name, validation, oos, validation_days, oos_days)
        rows.append(row)
        policies[model_name] = policy
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "direct_window_feasibility_v9.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v9.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 直接预测五笔成功率的 V9 可行性",
        "",
        "模型直接估计未来五笔全涨、全跌的概率，再选择‘未来五笔至少出现一次当前方向’概率较高的方向；阈值仅用 validation 选择。",
        f"阈值范围：{min(DIRECT_THRESHOLDS):.3f}–{max(DIRECT_THRESHOLDS):.3f}；validation 日均信号下限：{TARGET_PER_DAY:g}。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "如果直接建模也无法在 validation 达到40/天零失败，则当前数据和特征对100%目标没有可行证据。",
    ]
    (RESULTS_DIR / "REPORT_V9.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
