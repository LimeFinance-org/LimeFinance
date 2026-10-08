#!/usr/bin/env python3
"""V45: strict walk-forward LightGBM complexity/regularization search."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.pipeline import Pipeline
from sklearn.impute import SimpleImputer


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v45"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = (0.58, 0.59, 0.60, 0.61, 0.62)
RULES = ("model", "flip_prev_prediction")
CONFIGS = (
    {"name": "baseline", "n_estimators": 120, "learning_rate": 0.04, "num_leaves": 15, "min_child_samples": 70, "reg_alpha": 0.15, "reg_lambda": 3.0, "subsample": 0.90, "colsample_bytree": 0.85},
    {"name": "long15", "n_estimators": 260, "learning_rate": 0.025, "num_leaves": 15, "min_child_samples": 70, "reg_alpha": 0.15, "reg_lambda": 3.0, "subsample": 0.90, "colsample_bytree": 0.85},
    {"name": "long31", "n_estimators": 300, "learning_rate": 0.03, "num_leaves": 31, "min_child_samples": 70, "reg_alpha": 0.20, "reg_lambda": 5.0, "subsample": 0.90, "colsample_bytree": 0.85},
    {"name": "long63", "n_estimators": 420, "learning_rate": 0.025, "num_leaves": 63, "min_child_samples": 100, "reg_alpha": 0.30, "reg_lambda": 8.0, "subsample": 0.85, "colsample_bytree": 0.80},
    {"name": "small7", "n_estimators": 260, "learning_rate": 0.03, "num_leaves": 7, "min_child_samples": 50, "reg_alpha": 0.10, "reg_lambda": 2.0, "subsample": 0.95, "colsample_bytree": 0.90},
    {"name": "child30", "n_estimators": 220, "learning_rate": 0.035, "num_leaves": 15, "min_child_samples": 30, "reg_alpha": 0.10, "reg_lambda": 1.0, "subsample": 0.90, "colsample_bytree": 0.90},
    {"name": "child140", "n_estimators": 260, "learning_rate": 0.03, "num_leaves": 31, "min_child_samples": 140, "reg_alpha": 0.30, "reg_lambda": 10.0, "subsample": 0.90, "colsample_bytree": 0.80},
    {"name": "depth5", "n_estimators": 300, "learning_rate": 0.03, "num_leaves": 31, "max_depth": 5, "min_child_samples": 70, "reg_alpha": 0.20, "reg_lambda": 5.0, "subsample": 0.90, "colsample_bytree": 0.85},
)


def estimator(config: dict):
    params = {
        "objective": "binary",
        "n_estimators": config["n_estimators"],
        "learning_rate": config["learning_rate"],
        "num_leaves": config["num_leaves"],
        "min_child_samples": config["min_child_samples"],
        "reg_alpha": config["reg_alpha"],
        "reg_lambda": config["reg_lambda"],
        "subsample": config["subsample"],
        "colsample_bytree": config["colsample_bytree"],
        "random_state": 17,
        "n_jobs": 1,
        "verbosity": -1,
    }
    if "max_depth" in config:
        params["max_depth"] = config["max_depth"]
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", LGBMClassifier(**params))])


def predict_window(events, features, config, train_cutoff, eval_start, eval_end):
    outputs = []
    for _, group in events.groupby(["horizon_minutes"], sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & label_end.le(train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = estimator(config)
        model.fit(train[features], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[features])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v45_lgbm_{config['name']}"
        outputs.append(evaluation)
    return pd.concat(outputs, ignore_index=True).sort_values(["event_time", "symbol", "horizon_minutes"]).reset_index(drop=True)


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(["validation_complete_campaigns_per_day", "validation_failures"], ascending=[False, True]).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(["validation_failures", "validation_complete_campaigns_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for config in CONFIGS:
        print(json.dumps({"status": "fit", "config": config["name"]}), flush=True)
        validation = predict_window(events, features, config, split.train_end, split.train_end, split.validation_end)
        oos = predict_window(events, features, config, split.validation_end, split.validation_end, None)
        val_contexts = {threshold: v40.build_context(validation, "global_5of6", threshold) for threshold in THRESHOLDS}
        oos_contexts = {threshold: v40.build_context(oos, "global_5of6", threshold) for threshold in THRESHOLDS}
        for threshold in THRESHOLDS:
            for rule in RULES:
                val_stats, _ = v40.evaluate_contexts(val_contexts[threshold], val_contexts[threshold], rule, validation_days)
                oos_stats, _ = v40.evaluate_contexts(oos_contexts[threshold], oos_contexts[threshold], rule, oos_days)
                name = f"v45_{config['name']}_p{threshold:.2f}_{rule}"
                row = {"model": name, "config": config["name"], "threshold": threshold, "route_rule": rule, "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_selected_signals_per_day": val_stats["signals_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_selected_signals_per_day": oos_stats["signals_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"]}
                rows.append(row)
                policies[name] = {**row, "params": config, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    chosen_config = next(config for config in CONFIGS if config["name"] == str(chosen["config"]))
    chosen_oos = predict_window(events, features, chosen_config, split.validation_end, split.validation_end, None)
    chosen_context = v40.build_context(chosen_oos, "global_5of6", float(chosen["threshold"]))
    _, routes = v40.evaluate_contexts(chosen_context, chosen_context, str(chosen["route_rule"]), oos_days, with_routes=True)
    audit = pd.DataFrame(routes)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v45.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "lgbm_hyper_feasibility_v45.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v45.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v45.json").write_text(json.dumps({"configs": list(CONFIGS), "thresholds": list(THRESHOLDS), "rules": list(RULES), "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = ["# LightGBM复杂度搜索 V45", "", "严格按时间切分比较LightGBM树数、叶子数、最小叶节点和正则化；参数和阈值只在validation选择。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "严格总尝试为初始1次+最多4次补仓，共5次；逐信号OOS审计保存在signal_audit_selected_v45.csv。"]
    (RESULTS_DIR / "REPORT_V45.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
