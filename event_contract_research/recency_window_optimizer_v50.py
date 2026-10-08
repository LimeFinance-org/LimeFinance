#!/usr/bin/env python3
"""V50: strict recency-window search for the pooled V35 direction model."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v50"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
BASE_MODE = "global_5of6"
WINDOWS = (None, 7, 14, 21, 30, 45, 60, 90)
THRESHOLDS = (0.58, 0.59, 0.60, 0.61, 0.62)
RULES = ("model", "flip_prev_prediction")


def predict_window(events: pd.DataFrame, features: list[str], train_cutoff: pd.Timestamp, eval_start: pd.Timestamp, eval_end: pd.Timestamp | None, window_days: int | None) -> pd.DataFrame:
    outputs = []
    for _, group in events.groupby(["horizon_minutes"], sort=True):
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & label_end.le(train_cutoff)].copy()
        if window_days is not None:
            train = train[train["event_time"] >= train_cutoff - pd.Timedelta(days=window_days)].copy()
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = v21.make_fast_estimator("lgbm_pooled")
        model.fit(train[features], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[features])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        evaluation["model_name"] = f"v50_lgbm_pooled_window_{window_days if window_days is not None else 'all'}d"
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for window {window_days}")
    return pd.concat(outputs, ignore_index=True).sort_values(["event_time", "symbol", "horizon_minutes"]).reset_index(drop=True)


def evaluate(frame: pd.DataFrame, threshold: float, rule: str, days: int) -> tuple[dict, list[dict]]:
    context = v40.build_context(frame, BASE_MODE, threshold)
    return v40.evaluate_contexts(context, context, rule, days, with_routes=True)


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(["validation_signals_per_day", "validation_failures"], ascending=[False, True]).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(["validation_failures", "validation_signals_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for window_days in WINDOWS:
        print(json.dumps({"status": "fit", "window_days": window_days}), flush=True)
        validation = predict_window(events, features, split.train_end, split.train_end, split.validation_end, window_days)
        oos = predict_window(events, features, split.validation_end, split.validation_end, None, window_days)
        for threshold in THRESHOLDS:
            for rule in RULES:
                val_stats, _ = evaluate(validation, threshold, rule, validation_days)
                oos_stats, _ = evaluate(oos, threshold, rule, oos_days)
                name = f"v50_window_{window_days if window_days is not None else 'all'}d_p{threshold:.2f}_{rule}"
                row = {"model": name, "window_days": window_days, "threshold": threshold, "route_rule": rule, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"]}
                rows.append(row)
                policies[name] = {**row, "selection_set": "validation only", "base_mode": BASE_MODE, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    selected_window = None if pd.isna(chosen["window_days"]) else int(chosen["window_days"])
    selected_oos_frame = predict_window(events, features, split.validation_end, split.validation_end, None, selected_window)
    _, selected_oos = evaluate(selected_oos_frame, float(chosen["threshold"]), str(chosen["route_rule"]), oos_days)
    selected_oos = pd.DataFrame(selected_oos)
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v50.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "recency_window_feasibility_v50.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v50.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v50.json").write_text(json.dumps({"windows_days": list(WINDOWS), "thresholds": list(THRESHOLDS), "selection_set": "validation only", "selected_policy": chosen_name, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V50.md").write_text("\n".join(["# 训练窗口新鲜度搜索 V50", "", "比较全历史与最近7/14/21/30/45/60/90天训练窗口；窗口、阈值和路线只在validation选择。总尝试严格为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v50.csv。",]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
