#!/usr/bin/env python3
"""V28: future-return regression and strength-ranked event signals."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v28"
MODEL_NAMES = ["lgbm_group", "lgbm_pooled"]
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def make_regressor():
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            (
                "regressor",
                LGBMRegressor(
                    objective="regression",
                    n_estimators=140,
                    learning_rate=0.035,
                    num_leaves=7,
                    min_child_samples=60,
                    subsample=0.9,
                    colsample_bytree=0.85,
                    reg_alpha=0.10,
                    reg_lambda=3.0,
                    random_state=28,
                    n_jobs=1,
                    verbosity=-1,
                ),
            ),
        ]
    )


def predict_window(events, model_name, train_cutoff, eval_start, eval_end):
    outputs = []
    grouped = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    for _, group in events.groupby(grouped, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & label_end.le(train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end
            ].copy()
        if train.empty or evaluation.empty:
            continue
        model = make_regressor()
        model.fit(train[v21.FEATURE_COLUMNS], train["future_return"].astype(float))
        evaluation["predicted_return"] = model.predict(evaluation[v21.FEATURE_COLUMNS])
        evaluation["score"] = evaluation["predicted_return"].abs()
        evaluation["predicted_label"] = (evaluation["predicted_return"] >= 0.0).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v28_{model_name}"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_name}")
    output = pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )
    # These columns are only metadata required by the common recovery audit;
    # selection itself uses the causal raw predicted-return strength.
    output["p_correct"] = 0.5
    for _, group in output.groupby(["symbol", "horizon_minutes"], sort=False):
        ranks = group["score"].rank(pct=True, method="average")
        output.loc[group.index, "p_correct"] = 0.5 + 0.5 * ranks.to_numpy()
    output["p_up"] = output["p_correct"] * output["predicted_label"] + (1.0 - output["p_correct"]) * (1 - output["predicted_label"])
    return output


def threshold_candidates(group: pd.DataFrame) -> list[float]:
    values = group["score"].dropna().to_numpy(dtype=float)
    if values.size == 0:
        return [np.inf]
    return sorted(set([0.0, *[float(np.quantile(values, q)) for q in np.linspace(0.0, 1.0, 41)]]))


def make_options(validation: pd.DataFrame):
    recovery = v3.make_recovery_rows_limit(validation, validation)
    options = {}
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        group_recovery = recovery[
            recovery["symbol"].eq(key[0]) & recovery["horizon_minutes"].eq(key[1])
        ]
        rows = []
        for threshold in threshold_candidates(group):
            selected = group[group["score"] >= threshold]
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
            first_pnl = float(
                np.where(
                    selected["predicted_label"].astype(int).eq(selected["label"].astype(int)),
                    selected["horizon_minutes"].map(base.ODDS), -1.0,
                ).sum()
            ) if not selected.empty else 0.0
            rows.append({
                "threshold": float(threshold),
                "signals": int(len(selected)),
                "pnl": first_pnl,
                "complete_campaigns": int(len(complete)),
                "loss_rate": failures / len(complete) if len(complete) else np.nan,
            })
        options[key] = rows
    return options


def apply_policy(frame, policy):
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        pieces.append(group[group["score"] >= policy.get(key, np.inf)])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else frame.iloc[0:0].copy()


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v21.build_dataset_v21()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows, policies = [], {}
    for model_name in MODEL_NAMES:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = predict_window(events, model_name, split.train_end, split.train_end, split.validation_end)
        oos = predict_window(events, model_name, split.validation_end, split.validation_end, None)
        validation, oos = v3.v2.add_buckets(validation, oos)
        options = make_options(validation)
        target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
        count, failures, _, min_policy = v6.combine_min_failures(options, target_count)
        zero_count, _, zero_policy = v6.max_zero_failure_policy(options)
        min_val = apply_policy(validation, min_policy)
        min_oos = apply_policy(oos, min_policy)
        val_recovery = v3.make_recovery_rows_limit(min_val, validation)
        oos_recovery = v3.make_recovery_rows_limit(min_oos, oos)
        val_complete = val_recovery[val_recovery["recovery_window_complete"].eq(1)]
        oos_complete = oos_recovery[oos_recovery["recovery_window_complete"].eq(1)]
        val_failures = int(val_complete["campaign_loss_after_5_total_attempts"].sum()) if not val_complete.empty else 0
        oos_failures = int(oos_complete["campaign_loss_after_5_total_attempts"].sum()) if not oos_complete.empty else 0
        if zero_policy:
            zero_oos = apply_policy(oos, zero_policy)
            zero_rec = v3.make_recovery_rows_limit(zero_oos, oos)
            zero_complete = zero_rec[zero_rec["recovery_window_complete"].eq(1)]
        else:
            zero_oos = oos.iloc[0:0]
            zero_complete = zero_oos
        row = {
            "model": f"v28_{model_name}",
            "validation_min_failure_signals_per_day": count / max(validation_days, 1),
            "validation_min_failures_at_40_per_day": failures,
            "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
            "validation_zero_reaches_40_per_day": zero_count >= target_count,
            "validation_min_policy_recovery_accuracy": 1.0 - val_failures / max(len(val_complete), 1),
            "oos_min_policy_signals_per_day": len(min_oos) / max(oos_days, 1),
            "oos_min_policy_failures": oos_failures,
            "oos_min_policy_recovery_accuracy": 1.0 - oos_failures / max(len(oos_complete), 1),
            "oos_zero_policy_signals_per_day": len(zero_oos) / max(oos_days, 1),
            "oos_zero_policy_failures": int(zero_complete["campaign_loss_after_5_total_attempts"].sum()) if not zero_complete.empty else 0,
        }
        rows.append(row)
        policies[model_name] = {
            "min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()},
            "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()},
        }
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "return_regression_feasibility_v28.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v28.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V28.md").write_text(
        "\n".join([
            "# 收益回归强度筛选 V28", "",
            "回归下一周期收益，以预测收益绝对值作为信号强度；阈值只用validation选择，严格初始1次+最多4次补仓，共5次总尝试。", "",
            comparison.to_markdown(index=False, floatfmt=".4f"),
        ]) + "\n", encoding="utf-8"
    )
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
