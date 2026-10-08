#!/usr/bin/env python3
"""V59: focused high-confidence frontier for strict sequential 10m orders."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v59"
MODEL_NAMES = ("lgbm_pooled", "lgbm_group", "blend_lgbm")
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.54, 0.56, 0.58, 0.60, 0.62)
RETRY_THRESHOLDS = (0.50, 0.56)
ROUTE_RULES = ("model", "flip_prev_prediction")
TREND_VARIANTS = (("none", None, None), ("cross48_up_only", 0.20, 0.60))
MIN_CAPACITY_FOR_SELECTION = 20.0


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(MIN_CAPACITY_FOR_SELECTION)].copy()
    if target.empty:
        target = frontier
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, oos = v58._load_predictions()
    events, _ = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    val_context = v58.FastContext(validation)
    oos_context = v58.FastContext(oos)
    rows = []
    policies = {}
    for model_name in MODEL_NAMES:
        pred = validation[v58.pred_col(model_name)].astype(float)
        conflict = (2.0 * pred - 1.0) * validation["cross_return_diff_48"]
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        for trend_rule, quantile, p_cap in TREND_VARIANTS:
                            cutoff = None if quantile is None else float(conflict.dropna().quantile(quantile))
                            val_stats, _ = v58.simulate(val_context, model_name, gate, initial_threshold, retry_threshold, route_rule, trend_rule, cutoff, p_cap, validation_days)
                            oos_stats, _ = v58.simulate(oos_context, model_name, gate, initial_threshold, retry_threshold, route_rule, trend_rule, cutoff, p_cap, oos_days)
                            name = f"v59_{model_name}_{gate}_i{initial_threshold:.2f}_r{retry_threshold:.2f}_{route_rule}_{trend_rule}_{'none' if quantile is None else f'q{quantile:.2f}_pc{p_cap:.2f}'}"
                            row = {
                                "model": name,
                                "model_name": model_name,
                                "gate": gate,
                                "initial_threshold": initial_threshold,
                                "retry_threshold": retry_threshold,
                                "route_rule": route_rule,
                                "trend_rule": trend_rule,
                                "trend_quantile": quantile,
                                "trend_cutoff": cutoff,
                                "trend_p_cap": p_cap,
                                **{f"validation_{k}": v for k, v in val_stats.items()},
                                **{f"oos_{k}": v for k, v in oos_stats.items()},
                                "validation_failures": val_stats["failed_campaigns"],
                                "oos_failures": oos_stats["failed_campaigns"],
                            }
                            rows.append(row)
                            policies[name] = {**row, "selection_set": "validation only", "horizon_minutes": 10, "max_total_attempts": 5, "max_topups": 4}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos = v58.simulate(
        oos_context, str(chosen["model_name"]), str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), str(chosen["route_rule"]), str(chosen["trend_rule"]), None if pd.isna(chosen["trend_cutoff"]) else float(chosen["trend_cutoff"]), None if pd.isna(chosen["trend_p_cap"]) else float(chosen["trend_p_cap"]), oos_days, with_routes=True
    )
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v59.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_initial_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "high_threshold_feasibility_v59.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v59.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v59.json").write_text(json.dumps({"horizon_minutes": 10, "single_order_per_10m_slot": True, "max_total_attempts": 5, "max_topups": 4, "selection_set": "validation only", "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 仅10m高置信度顺序前沿 V59",
        "",
        "只使用10m BTCUSDT/ETHUSDT，每10m最多一单，上一单结果出来后才允许下一单；V59专门检查提高首笔置信度后五笔零失败的容量边界。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐战役OOS审计保存在signal_audit_selected_v59.csv。",
    ]
    (RESULTS_DIR / "REPORT_V59.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]), "oos_orders_per_day": float(chosen["oos_orders_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
