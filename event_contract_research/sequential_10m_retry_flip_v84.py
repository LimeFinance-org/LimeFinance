#!/usr/bin/env python3
"""V84: test immediate post-loss direction flips on the robust V80 blend."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v84"
TARGET_PER_DAY = 40.0
WEIGHTS = (0.50, 0.75, 1.0)
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)
ROUTES = {
    "current": ("current", "current", "current", "current"),
    "flip_a2": ("flip_current", "current", "current", "current"),
    "flip_a3": ("current", "flip_current", "current", "current"),
    "flip_a4": ("current", "current", "flip_current", "current"),
    "flip_a5": ("current", "current", "current", "flip_current"),
    "flip_all": ("flip_current", "flip_current", "flip_current", "flip_current"),
    "previous": ("previous", "previous", "previous", "previous"),
    "flip_previous": ("flip_previous", "flip_previous", "flip_previous", "flip_previous"),
    "initial": ("initial", "initial", "initial", "initial"),
    "flip_initial": ("flip_initial", "flip_initial", "flip_initial", "flip_initial"),
    "flip_a2_a3": ("flip_current", "flip_current", "current", "current"),
    "flip_a2_a4": ("flip_current", "current", "flip_current", "current"),
}


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy().reset_index(drop=True), frame[frame["event_time"] >= cut].copy().reset_index(drop=True)


def _prepare(
    frame: pd.DataFrame,
    model_name: str,
    gate: str,
    initial: float,
    retry: float,
    context: v58.FastContext | None = None,
) -> dict:
    if context is None:
        context = v58.FastContext(frame)
    work = context.frame
    columns = v58.v57._prediction_columns(model_name)
    return {
        "frame": work,
        "context": context,
        "scores": work[columns["p_correct"]].astype(float).to_numpy(),
        "base_preds": work[columns["predicted_label"]].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work[columns["p_up"]].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices(model_name, gate, initial),
        "retry_candidates": context.candidate_indices(model_name, gate, retry),
        "days": v70._days(work),
    }


def _stats(
    frame: pd.DataFrame,
    gate: str,
    initial: float,
    retry: float,
    route: tuple[str, ...],
    context: v58.FastContext,
) -> dict:
    prepared = _prepare(frame, "blend_candidate", gate, initial, retry, context)
    stats, _ = v70._simulate(prepared, route)
    return stats


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    val_components, oos_components = v77._load()
    rows: list[dict] = []
    for weight in WEIGHTS:
        val_frame = v77._blend(val_components, "dyn_hist_exp14", "dyn_lgbm_exp14", weight)
        oos_frame = v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", weight)
        val_first, val_second = _split(val_frame)
        val_first_context = v58.FastContext(val_first)
        val_second_context = v58.FastContext(val_second)
        val_full_context = v58.FastContext(val_frame)
        oos_context = v58.FastContext(oos_frame)
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    for route_name, route in ROUTES.items():
                        first = _stats(val_first, gate, initial, retry, route, val_first_context)
                        second = _stats(val_second, gate, initial, retry, route, val_second_context)
                        full = _stats(val_frame, gate, initial, retry, route, val_full_context)
                        oos = _stats(oos_frame, gate, initial, retry, route, oos_context)
                        rows.append({
                            "left_model": "dyn_hist_exp14",
                            "right_model": "dyn_lgbm_exp14",
                            "left_weight": weight,
                            "gate": gate,
                            "initial_threshold": initial,
                            "retry_threshold": retry,
                            "route_name": route_name,
                            "route": "|".join(route),
                            **_prefixed("validation_first_half", first),
                            **_prefixed("validation_second_half", second),
                            **_prefixed("validation_full", full),
                            **_prefixed("oos", oos),
                        })
    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
        & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].max(axis=1)
    pool["sum_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(
        ["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    chosen_name = f"v84_w{float(chosen['left_weight']):.2f}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}_{chosen['route_name']}"
    selected_oos = v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", float(chosen["left_weight"]))
    selected_context = v58.FastContext(selected_oos)
    selected_prepared = _prepare(selected_oos, "blend_candidate", str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), selected_context)
    _, audit = v70._simulate(selected_prepared, ROUTES[str(chosen["route_name"])], with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v84.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["left_weight"].eq(chosen["left_weight"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["route_name"].eq(chosen["route_name"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_retry_flip_feasibility_v84.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V84.md").write_text(
        "\n".join([
            "# 严格10m结算后立即反向补仓 V84",
            "",
            "在上一笔结果已经结算且确实错误后，比较第二笔立即反向、第三/四/五笔反向、全部反向及当前方向；验证前后两段共同选择，OOS只作审计。",
            "",
            f"稳健选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_retry_flip_feasibility_v84.csv；逐战役OOS审计在 signal_audit_selected_v84.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v84.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation first half + second half",
        "selected_policy": chosen_name,
        "routes": ROUTES,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_first_half_failures": int(chosen["validation_first_half_failed_campaigns"]),
        "validation_second_half_failures": int(chosen["validation_second_half_failed_campaigns"]),
        "validation_full_initial_per_day": float(chosen["validation_full_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
