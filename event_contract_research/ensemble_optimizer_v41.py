#!/usr/bin/env python3
"""V41: causal pooled-LightGBM/HistGB probability ensemble.

V37 showed pooled LightGBM is the strongest individual rolling-start model,
but HistGB makes different errors. V41 blends their same-timestamp p(up)
probabilities, rebuilds the global 5/6 gate from the blended direction, and
selects the blend weight/threshold on validation only. OOS is strictly a
frozen comparison. The route is always initial + at most four topups.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import rolling_model_optimizer_v37 as v37  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v41"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
WEIGHTS_LGBM = (0.0, 0.25, 0.50, 0.65, 0.75, 0.85, 0.95, 1.0)
THRESHOLDS = (0.56, 0.58, 0.59, 0.60, 0.61, 0.62)
RULES = ("model", "flip_prev_prediction")
MODE = "global_5of6"


def combine(lgbm: pd.DataFrame, histgb: pd.DataFrame, lgbm_weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol", "horizon_minutes"]
    left = lgbm.copy()
    right = histgb[keys + ["p_up"]].rename(columns={"p_up": "p_up_histgb"})
    output = left.merge(right, on=keys, how="inner", validate="one_to_one")
    output["p_up_lgbm"] = output["p_up"].astype(float)
    output["p_up"] = lgbm_weight * output["p_up_lgbm"] + (1.0 - lgbm_weight) * output["p_up_histgb"].astype(float)
    output["p_correct"] = output["p_up"].clip(lower=0.0, upper=1.0).where(
        output["p_up"].ge(0.5), 1.0 - output["p_up"]
    )
    output["predicted_label"] = (output["p_up"] >= 0.5).astype(int)
    output["direction"] = output["predicted_label"].map({1: "UP", 0: "DOWN"})
    output["model_name"] = f"v41_ensemble_lgbm_weight_{lgbm_weight:.2f}"
    return output.sort_values(["event_time", "symbol", "horizon_minutes"]).reset_index(drop=True)


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_complete_campaigns_per_day", "validation_failures", "validation_recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_complete_campaigns_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    print(json.dumps({"status": "fit", "models": ["lgbm_pooled", "histgb_pooled"]}), flush=True)
    val_lgbm = v37.predict_window(events, features, "lgbm_pooled", split.train_end, split.train_end, split.validation_end)
    oos_lgbm = v37.predict_window(events, features, "lgbm_pooled", split.validation_end, split.validation_end, None)
    val_hist = v37.predict_window(events, features, "histgb_pooled", split.train_end, split.train_end, split.validation_end)
    oos_hist = v37.predict_window(events, features, "histgb_pooled", split.validation_end, split.validation_end, None)

    validation_frames = {weight: combine(val_lgbm, val_hist, weight) for weight in WEIGHTS_LGBM}
    oos_frames = {weight: combine(oos_lgbm, oos_hist, weight) for weight in WEIGHTS_LGBM}
    rows = []
    policies = {}
    for weight in WEIGHTS_LGBM:
        for threshold in THRESHOLDS:
            val_context = v40.build_context(validation_frames[weight], MODE, threshold)
            oos_context = v40.build_context(oos_frames[weight], MODE, threshold)
            for rule in RULES:
                val_stats, _ = v40.evaluate_contexts(val_context, val_context, rule, validation_days)
                oos_stats, _ = v40.evaluate_contexts(oos_context, oos_context, rule, oos_days)
                name = f"v41_weight{weight:.2f}_p{threshold:.2f}_{rule}"
                row = {
                    "model": name,
                    "lgbm_weight": weight,
                    "histgb_weight": 1.0 - weight,
                    "threshold": threshold,
                    "route_rule": rule,
                    "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                    "validation_selected_signals_per_day": val_stats["signals_per_day"],
                    "validation_failures": val_stats["failed_campaigns"],
                    "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                    "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                    "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                    "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                    "oos_failures": oos_stats["failed_campaigns"],
                    "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                    "oos_first_accuracy": oos_stats["first_accuracy"],
                    "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                }
                rows.append(row)
                policies[name] = {"lgbm_weight": weight, "histgb_weight": 1.0 - weight, "threshold": threshold, "route_rule": rule, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "validation": val_stats, "oos": oos_stats}

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    selected_oos_frame = oos_frames[float(chosen["lgbm_weight"])]
    selected_oos_context = v40.build_context(selected_oos_frame, MODE, float(chosen["threshold"]))
    _, selected_routes = v40.evaluate_contexts(selected_oos_context, selected_oos_context, str(chosen["route_rule"]), oos_days, with_routes=True)
    selected_routes = pd.DataFrame(selected_routes)
    selected_routes.insert(0, "policy", chosen_name)
    selected_routes.to_csv(RESULTS_DIR / "signal_audit_selected_v41.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "ensemble_feasibility_v41.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v41.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v41.json").write_text(json.dumps({"model_names": ["lgbm_pooled", "histgb_pooled"], "weights_lgbm": list(WEIGHTS_LGBM), "thresholds": list(THRESHOLDS), "mode": MODE, "rules": list(RULES), "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# pooled LightGBM + HistGB 融合 V41",
        "",
        "同一滚动起始事件上融合两个方向模型的p(up)，再用融合方向计算全局5/6一致性；权重、阈值和补仓规则只在validation选择并冻结。",
        "",
        "总尝试严格为初始1次+最多4次补仓，共5次；OOS逐信号审计保存在signal_audit_selected_v41.csv。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "如果OOS仍有全错周期，不能把融合结果解释为五笔100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V41.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
