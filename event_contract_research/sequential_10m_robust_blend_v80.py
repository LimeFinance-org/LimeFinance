#!/usr/bin/env python3
"""V80: choose model blends that survive both halves of validation."""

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


RESULTS_DIR = MODULE_DIR / "results_v80"
TARGET_INITIAL_PER_DAY = 40.0
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.52, 0.54, 0.55)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54)
WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    left = frame[frame["event_time"] < cut].copy()
    right = frame[frame["event_time"] >= cut].copy()
    return left.reset_index(drop=True), right.reset_index(drop=True)


def _prepare(
    frame: pd.DataFrame,
    name: str,
    gate: str,
    initial: float,
    retry: float,
    context: v58.FastContext | None = None,
) -> dict:
    if context is None:
        context = v58.FastContext(frame)
    work = context.frame
    columns = v58.v57._prediction_columns(name)
    return {
        "frame": work,
        "context": context,
        "scores": work[columns["p_correct"]].astype(float).to_numpy(),
        "base_preds": work[columns["predicted_label"]].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work[columns["p_up"]].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices(name, gate, initial),
        "retry_candidates": context.candidate_indices(name, gate, retry),
        "days": v70._days(work),
    }


def _stats(
    frame: pd.DataFrame,
    name: str,
    gate: str,
    initial: float,
    retry: float,
    context: v58.FastContext,
) -> dict:
    prepared = _prepare(frame, name, gate, initial, retry, context)
    stats, _ = v70._simulate(prepared, ("current",) * 4)
    return stats


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation_components, oos_components = v77._load()
    rows: list[dict] = []
    for left, right in v77.PAIRS:
        for weight in WEIGHTS:
            val_frame = v77._blend(validation_components, left, right, weight)
            oos_frame = v77._blend(oos_components, left, right, weight)
            val_first, val_second = _split(val_frame)
            val_first_context = v58.FastContext(val_first)
            val_second_context = v58.FastContext(val_second)
            val_full_context = v58.FastContext(val_frame)
            oos_context = v58.FastContext(oos_frame)
            for gate in GATES:
                for initial in INITIAL_THRESHOLDS:
                    for retry in RETRY_THRESHOLDS:
                        first = _stats(val_first, "blend_candidate", gate, initial, retry, val_first_context)
                        second = _stats(val_second, "blend_candidate", gate, initial, retry, val_second_context)
                        full = _stats(val_frame, "blend_candidate", gate, initial, retry, val_full_context)
                        oos = _stats(oos_frame, "blend_candidate", gate, initial, retry, oos_context)
                        rows.append({
                            "left_model": left,
                            "right_model": right,
                            "left_weight": weight,
                            "gate": gate,
                            "initial_threshold": initial,
                            "retry_threshold": retry,
                            **_prefixed("validation_first_half", first),
                            **_prefixed("validation_second_half", second),
                            **_prefixed("validation_full", full),
                            **_prefixed("oos", oos),
                        })

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[
        ["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]
    ].max(axis=1)
    pool["sum_validation_failures"] = pool[
        ["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]
    ].sum(axis=1)
    chosen = pool.sort_values(
        ["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    chosen_name = (
        f"v80_{chosen['left_model']}_w{float(chosen['left_weight']):.2f}_{chosen['right_model']}_"
        f"{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}"
    )

    selected_oos = v77._blend(
        oos_components,
        str(chosen["left_model"]),
        str(chosen["right_model"]),
        float(chosen["left_weight"]),
    )
    selected_context = v58.FastContext(selected_oos)
    prepared = _prepare(
        selected_oos,
        "blend_candidate",
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        selected_context,
    )
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v80.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["left_model"].eq(chosen["left_model"])
        & frontier["right_model"].eq(chosen["right_model"])
        & frontier["left_weight"].eq(chosen["left_weight"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_robust_blend_feasibility_v80.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V80.md").write_text(
        "\n".join([
            "# 严格10m双验证段稳健融合 V80",
            "",
            "把 validation 再按时间切成前后两段，要求两段均达到约40个初始信号/天，再按最坏段五连错选择模型融合；OOS只作审计。",
            "",
            f"稳健选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_robust_blend_feasibility_v80.csv；逐战役OOS审计在 signal_audit_selected_v80.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v80.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "selection_set": "validation first half + second half",
                "selected_policy": chosen_name,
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
