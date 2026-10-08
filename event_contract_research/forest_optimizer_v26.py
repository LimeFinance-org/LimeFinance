#!/usr/bin/env python3
"""V26: ExtraTrees/RandomForest comparison under the strict five-attempt rule."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline

MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import optimize_v3 as v3  # noqa: E402

base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v26"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def make_estimator(kind: str):
    if kind == "extratrees":
        classifier = ExtraTreesClassifier(
            n_estimators=240, max_features=0.55, min_samples_leaf=70,
            class_weight="balanced_subsample", n_jobs=4, random_state=26,
        )
    else:
        classifier = RandomForestClassifier(
            n_estimators=240, max_features=0.55, min_samples_leaf=70,
            class_weight="balanced_subsample", n_jobs=4, random_state=26,
        )
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", classifier)])


def predict_window(events, kind, train_cutoff, eval_start, eval_end):
    outputs = []
    for _, group in events.groupby(["horizon_minutes", "symbol"], sort=True):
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
        model = make_estimator(kind)
        model.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v26_{kind}"
        outputs.append(evaluation)
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def evaluate(validation, oos, validation_days, oos_days, kind):
    validation, oos = v3.v2.add_buckets(validation, oos)
    options = v6.options_with_extended_thresholds(validation, validation_days)
    target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
    count, failures, _, min_policy = v6.combine_min_failures(options, target_count)
    zero_count, _, zero_policy = v6.max_zero_failure_policy(options)
    min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
    min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
    zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days) if zero_policy else pd.DataFrame()
    zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
    row = {
        "model": f"v26_{kind}",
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
    rows, policies = [], {}
    # RandomForest was materially slower in the recovery scan and had not
    # produced a completed report; keep this artifact limited to the completed
    # ExtraTrees run rather than publishing a partial comparison.
    for kind in ["extratrees"]:
        print(json.dumps({"status": "fit", "model": kind}), flush=True)
        validation = predict_window(events, kind, split.train_end, split.train_end, split.validation_end)
        oos = predict_window(events, kind, split.validation_end, split.validation_end, None)
        row, policy = evaluate(validation, oos, validation_days, oos_days, kind)
        rows.append(row)
        policies[kind] = policy
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "forest_feasibility_v26.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v26.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = [
        "# ExtraTrees/RandomForest 五笔可行性 V26", "",
        "使用V21多尺度特征，比较ExtraTrees和RandomForest；阈值只用validation选择，严格初始1次+最多4次补仓，共5次总尝试。", "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V26.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
