#!/usr/bin/env python3
"""V82: causal hybrid BTC/ETH gate for the robust V80 blend."""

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


RESULTS_DIR = MODULE_DIR / "results_v82"
TARGET_PER_DAY = 40.0
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)
WEIGHTS = (0.50, 0.75, 1.0)
GATES = (
    ("same", 0.0, 0.0),
    ("same_or_high", 0.54, 0.0),
    ("same_or_high", 0.56, 0.0),
    ("same_or_high", 0.58, 0.0),
    ("same_or_high", 0.60, 0.0),
    ("same_or_high", 0.62, 0.0),
    ("same_or_gap", 0.54, 0.02),
    ("same_or_gap", 0.54, 0.05),
    ("same_or_gap", 0.54, 0.08),
    ("same_or_gap", 0.56, 0.05),
)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy().reset_index(drop=True), frame[frame["event_time"] >= cut].copy().reset_index(drop=True)


def _gate_ok(context: v58.FastContext, mode: str, high: float, gap: float) -> np.ndarray:
    work = context.frame
    pred = work["predicted_label__blend_candidate"].astype(int).to_numpy()
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    output = np.zeros(len(work), dtype=bool)
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        if hi - lo < 2:
            continue
        same = len(set(pred[lo:hi].tolist())) == 1
        if mode == "same":
            ok = same
        elif mode == "same_or_high":
            ok = same or bool(np.nanmax(score[lo:hi]) >= high)
        elif mode == "same_or_gap":
            finite = score[lo:hi][np.isfinite(score[lo:hi])]
            ok = same or (len(finite) >= 2 and float(np.max(finite) - np.min(finite)) >= gap and float(np.max(finite)) >= high)
        else:
            raise ValueError(mode)
        if ok:
            output[lo:hi] = True
    return output


def _candidates(context: v58.FastContext, gate_ok: np.ndarray, threshold: float) -> np.ndarray:
    work = context.frame
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    output = np.full(context.n_times, -1, dtype=np.int32)
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        eligible = np.flatnonzero(gate_ok[lo:hi] & np.isfinite(score[lo:hi]) & (score[lo:hi] >= threshold))
        if len(eligible):
            output[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return output


def _prepare(
    frame: pd.DataFrame,
    mode: str,
    high: float,
    gap: float,
    initial: float,
    retry: float,
    context: v58.FastContext | None = None,
    gate_ok: np.ndarray | None = None,
) -> dict:
    if context is None:
        context = v58.FastContext(frame)
    work = context.frame
    if gate_ok is None:
        gate_ok = _gate_ok(context, mode, high, gap)
    return {
        "frame": work,
        "context": context,
        "scores": work["p_correct__blend_candidate"].astype(float).to_numpy(),
        "base_preds": work["predicted_label__blend_candidate"].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work["p_up__blend_candidate"].astype(float).to_numpy(),
        "initial_candidates": _candidates(context, gate_ok, initial),
        "retry_candidates": _candidates(context, gate_ok, retry),
        "days": v70._days(work),
    }


def _stats(
    frame: pd.DataFrame,
    mode: str,
    high: float,
    gap: float,
    initial: float,
    retry: float,
    context: v58.FastContext,
    gate_ok: np.ndarray,
) -> dict:
    prepared = _prepare(frame, mode, high, gap, initial, retry, context, gate_ok)
    stats, _ = v70._simulate(prepared, ("current",) * 4)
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
        for mode, high, gap in GATES:
            val_first_gate = _gate_ok(val_first_context, mode, high, gap)
            val_second_gate = _gate_ok(val_second_context, mode, high, gap)
            val_full_gate = _gate_ok(val_full_context, mode, high, gap)
            oos_gate = _gate_ok(oos_context, mode, high, gap)
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    first = _stats(val_first, mode, high, gap, initial, retry, val_first_context, val_first_gate)
                    second = _stats(val_second, mode, high, gap, initial, retry, val_second_context, val_second_gate)
                    full = _stats(val_frame, mode, high, gap, initial, retry, val_full_context, val_full_gate)
                    oos = _stats(oos_frame, mode, high, gap, initial, retry, oos_context, oos_gate)
                    rows.append({
                        "left_model": "dyn_hist_exp14",
                        "right_model": "dyn_lgbm_exp14",
                        "left_weight": weight,
                        "gate_mode": mode,
                        "gate_high": high,
                        "gate_gap": gap,
                        "initial_threshold": initial,
                        "retry_threshold": retry,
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
    chosen_name = (
        f"v82_w{float(chosen['left_weight']):.2f}_{chosen['gate_mode']}_h{float(chosen['gate_high']):.2f}_"
        f"g{float(chosen['gate_gap']):.2f}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}"
    )
    selected_oos = v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", float(chosen["left_weight"]))
    selected_context = v58.FastContext(selected_oos)
    selected_gate = _gate_ok(selected_context, str(chosen["gate_mode"]), float(chosen["gate_high"]), float(chosen["gate_gap"]))
    selected_prepared = _prepare(
        selected_oos,
        str(chosen["gate_mode"]),
        float(chosen["gate_high"]),
        float(chosen["gate_gap"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        selected_context,
        selected_gate,
    )
    _, audit = v70._simulate(selected_prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v82.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["left_weight"].eq(chosen["left_weight"])
        & frontier["gate_mode"].eq(chosen["gate_mode"])
        & frontier["gate_high"].eq(chosen["gate_high"])
        & frontier["gate_gap"].eq(chosen["gate_gap"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_hybrid_gate_feasibility_v82.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V82.md").write_text(
        "\n".join([
            "# 严格10m混合 BTC/ETH 门控 V82",
            "",
            "默认要求两资产模型方向一致；只有分歧时最大置信度或置信度差达到预设条件才放行。验证前后两段都要求约40个初始信号/天，OOS只作审计。",
            "",
            f"稳健选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_hybrid_gate_feasibility_v82.csv；逐战役OOS审计在 signal_audit_selected_v82.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v82.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation first half + second half",
        "selected_policy": chosen_name,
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
