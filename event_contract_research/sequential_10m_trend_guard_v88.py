#!/usr/bin/env python3
"""V88: direction-specific and initial-only trend conflict guards."""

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
import sequential_10m_trend_guard_v87 as v87  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v88"
TARGET_PER_DAY = 40.0
INITIAL = 0.52
RETRY = 0.54
GATE = "symbol_same_direction"
CAPS = (0.54, 1.01)
CONFLICT_QUANTILES = (0.20, 0.40)
FEATURE_SET_NAMES = ("trend_short", "trend_medium", "trend_full")
MODES = (
    "current",
    "flip_all_both",
    "flip_all_up",
    "flip_all_down",
    "flip_initial_both",
    "flip_initial_up",
    "flip_initial_down",
)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy().reset_index(drop=True), frame[frame["event_time"] >= cut].copy().reset_index(drop=True)


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


def _mask(frame: pd.DataFrame, cutoff: float, cap: float, direction: str) -> np.ndarray:
    base_pred = frame["predicted_label__blend_candidate"].astype(int).to_numpy()
    score = frame["p_correct__blend_candidate"].astype(float).to_numpy()
    alignment = (2.0 * base_pred - 1.0) * frame["trend_score"].to_numpy(float)
    mask = np.isfinite(alignment) & (alignment <= cutoff) & (score <= cap)
    if direction == "up":
        mask &= base_pred == 1
    elif direction == "down":
        mask &= base_pred == 0
    return mask


def _prepare_frame(frame: pd.DataFrame, changed: np.ndarray) -> pd.DataFrame:
    output = frame.copy()
    base_pred = output["predicted_label__blend_candidate"].astype(int).to_numpy()
    p_up = output["p_up__blend_candidate"].astype(float).to_numpy()
    executed = base_pred.copy()
    executed[changed] = 1 - executed[changed]
    output["predicted_label__blend_candidate"] = executed
    output["p_up__blend_candidate"] = np.where(executed == 1, p_up, 1.0 - p_up)
    return output


def _stats(audit: pd.DataFrame, orders: int, days: int) -> dict:
    complete = audit[audit["route_complete"].eq(1)] if not audit.empty else audit
    return {
        "initial_signals": int(len(audit)),
        "initial_signals_per_day": float(len(audit) / max(days, 1)),
        "orders": int(orders),
        "orders_per_day": float(orders / max(days, 1)),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "successes_within_5": int(complete["success"].sum()) if not complete.empty else 0,
        "failed_campaigns": int(complete["failure_after_5"].sum()) if not complete.empty else 0,
        "recovery_accuracy": float(complete["success"].mean()) if not complete.empty else np.nan,
        "first_accuracy": float(complete["first_correct"].mean()) if not complete.empty else np.nan,
        "average_attempts": float(complete["attempts_used"].mean()) if not complete.empty else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_pnl"].sum()) if not complete.empty else 0.0,
        "max_attempts": int(audit["attempts_used"].max()) if not audit.empty else 0,
        "max_topups": int(audit["topups_used"].max()) if not audit.empty else 0,
    }


def _simulate_initial_only(frame: pd.DataFrame, changed: np.ndarray) -> tuple[dict, pd.DataFrame]:
    base_frame = frame.copy()
    initial_frame = _prepare_frame(base_frame, changed)
    base_context = v58.FastContext(base_frame)
    initial_context = v58.FastContext(initial_frame)
    initial_indices = initial_context.candidate_indices("blend_candidate", GATE, INITIAL)
    retry_indices = base_context.candidate_indices("blend_candidate", GATE, RETRY)
    active: dict | None = None
    routes: list[dict] = []
    total_orders = 0
    for time_index in range(initial_context.n_times):
        row_index = int(initial_indices[time_index] if active is None else retry_indices[time_index])
        if row_index < 0:
            continue
        source = initial_context if active is None else base_context
        score = float(source.frame.iloc[row_index]["p_correct__blend_candidate"])
        base_pred = int(source.frame.iloc[row_index]["predicted_label__blend_candidate"])
        executed_pred = base_pred
        label = int(source.labels[row_index])
        if active is None:
            active = {
                "initial_time": source.times[time_index],
                "initial_symbol": source.symbols[row_index],
                "initial_score": score,
                "initial_base": int(base_context.frame.iloc[row_index]["predicted_label__blend_candidate"]),
                "initial_direction": executed_pred,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(v70.base.ODDS[10])
        attempts.append({
            "time": source.times[time_index],
            "symbol": source.symbols[row_index],
            "base": base_pred,
            "executed": executed_pred,
            "label": label,
            "score": score,
            "p_up": float(source.frame.iloc[row_index]["p_up__blend_candidate"]),
            "stake": stake,
            "flip": int(changed[row_index]) if attempt_index == 0 else 0,
            "correct": int(executed_pred == label),
        })
        total_orders += 1
        if attempts[-1]["correct"] or len(attempts) >= 5:
            routes.append(v70._route_record(active, bool(attempts[-1]["correct"]), True))
            active = None
    if active is not None and active["attempts"]:
        routes.append(v70._route_record(active, None, False))
    audit = pd.DataFrame(routes)
    return _stats(audit, total_orders, _days(frame)), audit


def _simulate(frame: pd.DataFrame, mode: str, cutoff: float, cap: float) -> tuple[dict, pd.DataFrame, int]:
    direction = "both"
    if mode.endswith("_up"):
        direction = "up"
    elif mode.endswith("_down"):
        direction = "down"
    changed = _mask(frame, cutoff, cap, direction) if mode != "current" else np.zeros(len(frame), dtype=bool)
    if mode.startswith("flip_initial"):
        stats, audit = _simulate_initial_only(frame, changed)
        return stats, audit, int(changed.sum())
    if mode.startswith("flip_all"):
        working = _prepare_frame(frame, changed)
    else:
        working = frame.copy()
    context = v58.FastContext(working)
    prepared = {
        "frame": context.frame,
        "context": context,
        "scores": context.frame["p_correct__blend_candidate"].astype(float).to_numpy(),
        "base_preds": context.frame["predicted_label__blend_candidate"].astype(int).to_numpy(),
        "labels": context.frame["label"].astype(int).to_numpy(),
        "p_up": context.frame["p_up__blend_candidate"].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices("blend_candidate", GATE, INITIAL),
        "retry_candidates": context.candidate_indices("blend_candidate", GATE, RETRY),
        "days": _days(working),
    }
    stats, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    return stats, audit, int(changed.sum())


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    val_components, oos_components = v77._load()
    val = v87._attach_raw(v77._blend(val_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75), pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_validation_v69.pkl"))
    oos = v87._attach_raw(v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75), pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_oos_v69.pkl"))
    val_first, val_second = _split(val)
    rows: list[dict] = []
    for feature_name in FEATURE_SET_NAMES:
        fields = v87.FEATURE_SETS[feature_name]
        mean = val[list(fields)].astype(float).mean()
        scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
        val["trend_score"] = v87._trend_score(val, fields, mean, scale)
        oos["trend_score"] = v87._trend_score(oos, fields, mean, scale)
        val_first["trend_score"] = v87._trend_score(val_first, fields, mean, scale)
        val_second["trend_score"] = v87._trend_score(val_second, fields, mean, scale)
        alignment = ((2.0 * val["predicted_label__blend_candidate"].astype(int) - 1.0) * val["trend_score"]).dropna()
        for mode in MODES:
            cutoffs = (0.0,) if mode == "current" else [float(alignment.quantile(q)) for q in CONFLICT_QUANTILES]
            for cutoff in cutoffs:
                for cap in ((1.01,) if mode == "current" else CAPS):
                    first, _, first_changes = _simulate(val_first, mode, cutoff, cap)
                    second, _, second_changes = _simulate(val_second, mode, cutoff, cap)
                    full, _, full_changes = _simulate(val, mode, cutoff, cap)
                    oos_stats, _, oos_changes = _simulate(oos, mode, cutoff, cap)
                    rows.append({
                        "feature_set": feature_name,
                        "mode": mode,
                        "cutoff": cutoff,
                        "cap": cap,
                        "validation_first_changes": first_changes,
                        "validation_second_changes": second_changes,
                        "validation_full_changes": full_changes,
                        "oos_changes": oos_changes,
                        **{f"validation_first_half_{k}": v for k, v in first.items()},
                        **{f"validation_second_half_{k}": v for k, v in second.items()},
                        **{f"validation_full_{k}": v for k, v in full.items()},
                        **{f"oos_{k}": v for k, v in oos_stats.items()},
                    })
    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_PER_DAY) & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].max(axis=1)
    pool["sum_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day", "validation_full_changes"], ascending=[True, True, False, False, True]).iloc[0]
    fields = v87.FEATURE_SETS[str(chosen["feature_set"])]
    mean = val[list(fields)].astype(float).mean()
    scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
    oos["trend_score"] = v87._trend_score(oos, fields, mean, scale)
    _, audit, _ = _simulate(oos, str(chosen["mode"]), float(chosen["cutoff"]), float(chosen["cap"]))
    policy = f"v88_{chosen['feature_set']}_{chosen['mode']}_i{INITIAL:.2f}_r{RETRY}_c{float(chosen['cutoff']):.5g}_cap{float(chosen['cap']):.2f}"
    audit.insert(0, "policy", policy)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v88.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["feature_set"].eq(chosen["feature_set"]) & frontier["mode"].eq(chosen["mode"]) & frontier["cutoff"].eq(chosen["cutoff"]) & frontier["cap"].eq(chosen["cap"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_trend_guard_feasibility_v88.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V88.md").write_text("\n".join([
        "# 严格10m单侧/首单趋势保护 V88",
        "",
        "固定 V80 的同向门控、初始0.52、补仓0.54，只细化冲突反向的方向范围与是否仅作用于首单。",
        "",
        f"稳健选择策略：`{policy}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿在 sequential_10m_trend_guard_feasibility_v88.csv；逐战役 OOS 审计在 signal_audit_selected_v88.csv。",
    ]) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v88.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation first half + second half",
        "selected_policy": policy,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": policy,
        "validation_first_half_failures": int(chosen["validation_first_half_failed_campaigns"]),
        "validation_second_half_failures": int(chosen["validation_second_half_failed_campaigns"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_first_accuracy": float(chosen["oos_first_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
