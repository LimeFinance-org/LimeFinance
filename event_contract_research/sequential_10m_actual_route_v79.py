#!/usr/bin/env python3
"""V79: strict 10m retry routes driven by the previous settled outcome."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v79"
TARGET_INITIAL_PER_DAY = 40.0
MODEL_NAMES = (
    "dyn_hist_exp14",
    "dyn_lgbm_exp14",
    "dyn_hist_60d14",
    "dyn_lgbm_60d14",
    "dyn_aug_lgbm_pool",
    "dyn_aug_blend_pool",
)
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54)
ROUTE_RULES = (
    "model",
    "follow_prev_actual",
    "flip_prev_actual",
    "follow_prev_prediction",
    "flip_prev_prediction",
    "alternate_from_first",
    "flip_current_after_2",
    "flip_current_after_3",
    "follow_current_after_2",
    "follow_current_after_3",
)


def _load(name: str, split: str) -> pd.DataFrame:
    if name == "dyn_aug_blend_pool":
        left = _load("dyn_aug_lgbm_pool", split)
        right = _load("dyn_aug_hist_pool", split)
        keys = ["event_time", "symbol"]
        left_col = "p_up__dyn_aug_lgbm_pool"
        right_col = "p_up__dyn_aug_hist_pool"
        output = left[keys + ["label", "cross_return_diff_48", left_col]].merge(
            right[keys + [right_col]],
            on=keys,
            how="inner",
            validate="one_to_one",
        )
        p_up = 0.5 * output[left_col].astype(float) + 0.5 * output[right_col].astype(float)
        output["p_up__dyn_aug_blend_pool"] = p_up
        output["p_correct__dyn_aug_blend_pool"] = (p_up.where(p_up.ge(0.5), 1.0 - p_up)).astype(float)
        output["predicted_label__dyn_aug_blend_pool"] = (p_up.ge(0.5)).astype(int)
        return output.sort_values(keys).reset_index(drop=True)
    if name.startswith("dyn_aug_"):
        path = MODULE_DIR / "results_v78" / f"predictions_{split}_{name}.csv"
    else:
        path = MODULE_DIR / "results_v62" / f"predictions_{split}_{name}.csv"
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _stats(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    contexts: dict[tuple[str, str], tuple[pd.DataFrame, v58.FastContext]] = {}
    rows: list[dict] = []
    for model_name in MODEL_NAMES:
        validation = _load(model_name, "validation")
        oos = _load(model_name, "oos")
        val_context = v58.FastContext(validation)
        oos_context = v58.FastContext(oos)
        validation_days = v70._days(validation)
        oos_days = v70._days(oos)
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        val_stats, _ = v58.simulate(
                            val_context,
                            model_name,
                            gate,
                            initial,
                            retry,
                            route_rule,
                            "none",
                            None,
                            None,
                            validation_days,
                        )
                        oos_stats, _ = v58.simulate(
                            oos_context,
                            model_name,
                            gate,
                            initial,
                            retry,
                            route_rule,
                            "none",
                            None,
                            None,
                            oos_days,
                        )
                        rows.append({
                            "model_name": model_name,
                            "gate": gate,
                            "initial_threshold": initial,
                            "retry_threshold": retry,
                            "route_rule": route_rule,
                            **_stats("validation", val_stats),
                            **_stats("oos", oos_stats),
                        })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier
    chosen = pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    chosen_name = (
        f"v79_{chosen['model_name']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_"
        f"r{float(chosen['retry_threshold']):.2f}_{chosen['route_rule']}"
    )
    selected_oos = _load(str(chosen["model_name"]), "oos")
    selected_context = v58.FastContext(selected_oos)
    _, audit = v58.simulate(
        selected_context,
        str(chosen["model_name"]),
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        str(chosen["route_rule"]),
        "none",
        None,
        None,
        v70._days(selected_oos),
        with_routes=True,
    )
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v79.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["model_name"].eq(chosen["model_name"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["route_rule"].eq(chosen["route_rule"])
    ).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_actual_route_feasibility_v79.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V79.md").write_text(
        "\n".join([
            "# 严格10m结算结果驱动补仓 V79",
            "",
            "补仓动作使用上一笔已经结算的实际方向继续/反向，并比较延迟反转；初始信号仍来自因果模型，战役最多5笔。",
            "",
            f"validation 选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_actual_route_feasibility_v79.csv；逐战役OOS审计在 signal_audit_selected_v79.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v79.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "selection_set": "validation only",
                "selected_policy": chosen_name,
                "route_rules": list(ROUTE_RULES),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_failures": int(chosen["validation_failed_campaigns"]),
        "validation_initial_per_day": float(chosen["validation_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
