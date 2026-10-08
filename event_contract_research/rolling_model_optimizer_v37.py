#!/usr/bin/env python3
"""V37: compare model families on the rolling-start event construction."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v37"
MODE = "global_5of6"
MODEL_NAMES = ["lgbm_pooled", "histgb_pooled", "lgbm_group"]
RULES = ["model", "flip_prev_prediction"]
THRESHOLDS = (0.56, 0.58, 0.59, 0.60, 0.61, 0.62, 0.64)
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def predict_window(events, features, model_name, train_cutoff, eval_start, eval_end):
    outputs = []
    group_columns = ["horizon_minutes", "symbol"] if model_name.endswith("_group") else ["horizon_minutes"]
    for _, group in events.groupby(group_columns, sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & label_end.le(train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = v21.make_fast_estimator(model_name)
        model.fit(train[features], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[features])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v37_{model_name}"
        outputs.append(evaluation)
    return pd.concat(outputs, ignore_index=True).sort_values(["event_time", "symbol", "horizon_minutes"]).reset_index(drop=True)


def select_candidates(frame, threshold):
    eligible = v34.apply_mode(frame, MODE)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(["event_time", "p_correct", "horizon_minutes", "symbol"], ascending=[True, False, False, True]).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def evaluate(frame, threshold, rule, days):
    initials, candidates = select_candidates(frame, threshold)
    routes = v32.make_routes(initials, candidates, rule)
    return {"threshold": threshold, **v32.route_stats(routes, days)}, routes


def choose(frontier):
    target = frontier[frontier["complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(["complete_campaigns_per_day", "failed_campaigns", "recovery_accuracy"], ascending=[False, True, False]).iloc[0]
    zero = target[target["failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(["failed_campaigns", "complete_campaigns_per_day", "recovery_accuracy", "recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows, policies = [], {}
    for model_name in MODEL_NAMES:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = predict_window(events, features, model_name, split.train_end, split.train_end, split.validation_end)
        oos = predict_window(events, features, model_name, split.validation_end, split.validation_end, None)
        for rule in RULES:
            frontier = pd.DataFrame([{ "rule": rule, **evaluate(validation, threshold, rule, validation_days)[0]} for threshold in THRESHOLDS])
            chosen = choose(frontier)
            threshold = float(chosen["threshold"])
            val_stats, _ = evaluate(validation, threshold, rule, validation_days)
            oos_stats, oos_routes = evaluate(oos, threshold, rule, oos_days)
            name = f"v37_{model_name}_{MODE}_{rule}"
            row = {
                "model": name,
                "feature_count": len(features),
                "rolling_start_every_minutes": 10,
                "mode": MODE,
                "route_rule": rule,
                "threshold": threshold,
                "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                "validation_selected_signals_per_day": val_stats["signals_per_day"],
                "validation_failures": val_stats["failed_campaigns"],
                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                "oos_failures": oos_stats["failed_campaigns"],
                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_first_accuracy": oos_stats["first_accuracy"],
                "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
            }
            rows.append(row)
            policies[name] = {"mode": MODE, "route_rule": rule, "threshold": threshold, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "validation": val_stats, "oos": oos_stats}
            oos_routes.insert(0, "policy", name)
            oos_routes.to_csv(RESULTS_DIR / f"signal_audit_{model_name}_{MODE}_{rule}_v37.csv", index=False, encoding="utf-8-sig")
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows).sort_values(["oos_failures", "oos_complete_campaigns_per_day", "oos_recovery_accuracy"], ascending=[True, False, False])
    comparison.to_csv(RESULTS_DIR / "rolling_model_feasibility_v37.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v37.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v37.json").write_text(json.dumps({"rolling_start_every_minutes": 10, "mode": MODE, "models": MODEL_NAMES, "rules": RULES, "thresholds": list(THRESHOLDS), "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 滚动起始模型族比较 V37",
        "",
        "在每10分钟滚动起始和全局5/6一致性门控下，比较pooled LightGBM、pooled HistGB和分组LightGBM；阈值只在validation选择。",
        "",
        "严格总尝试为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐信号OOS路由审计保存在signal_audit_*_v37.csv。",
    ]
    (RESULTS_DIR / "REPORT_V37.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
