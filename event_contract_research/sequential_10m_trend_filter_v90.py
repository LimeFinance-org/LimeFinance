#!/usr/bin/env python3
"""V90: skip severe own-trend conflicts instead of reversing them."""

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


RESULTS_DIR = MODULE_DIR / "results_v90"
GATE = "symbol_same_direction"
INITIAL = 0.52
RETRY = 0.54
TARGET_PER_DAY = 40.0
CAP = 1.01
MODES = ("current", "filter_both", "filter_up", "filter_down")
QUANTILES = (0.20, 0.40)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy().reset_index(drop=True), frame[frame["event_time"] >= cut].copy().reset_index(drop=True)


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


def _allowed_candidates(context: v58.FastContext, allowed: np.ndarray, threshold: float) -> np.ndarray:
    score = context.frame["p_correct__blend_candidate"].astype(float).to_numpy()
    gate_ok = context.gate_mask("blend_candidate", GATE)
    result = np.full(context.n_times, -1, dtype=np.int32)
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        eligible = np.flatnonzero(gate_ok[lo:hi] & allowed[lo:hi] & np.isfinite(score[lo:hi]) & (score[lo:hi] >= threshold))
        if len(eligible):
            result[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return result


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


def _simulate(frame: pd.DataFrame, mode: str, cutoff: float) -> tuple[dict, pd.DataFrame, int]:
    base_pred = frame["predicted_label__blend_candidate"].astype(int).to_numpy()
    alignment = (2.0 * base_pred - 1.0) * frame["trend_score"].to_numpy(float)
    excluded = np.isfinite(alignment) & (alignment <= cutoff)
    if mode == "filter_up":
        excluded &= base_pred == 1
    elif mode == "filter_down":
        excluded &= base_pred == 0
    elif mode == "current":
        excluded[:] = False
    allowed_initial = ~excluded
    context = v58.FastContext(frame)
    initial_indices = _allowed_candidates(context, allowed_initial, INITIAL)
    retry_indices = context.candidate_indices("blend_candidate", GATE, RETRY)
    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    for time_index in range(context.n_times):
        row_index = int(initial_indices[time_index] if active is None else retry_indices[time_index])
        if row_index < 0:
            continue
        pred = int(base_pred[row_index])
        label = int(context.labels[row_index])
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(context.frame.iloc[row_index]["p_correct__blend_candidate"]),
                "initial_base": pred,
                "initial_direction": pred,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(v70.base.ODDS[10])
        attempts.append({
            "time": context.times[time_index],
            "symbol": str(context.symbols[row_index]),
            "base": pred,
            "executed": pred,
            "label": label,
            "score": float(context.frame.iloc[row_index]["p_correct__blend_candidate"]),
            "p_up": float(context.frame.iloc[row_index]["p_up__blend_candidate"]),
            "stake": float(stake),
            "correct": int(pred == label),
        })
        orders += 1
        if attempts[-1]["correct"] or len(attempts) >= 5:
            routes.append(v70._route_record(active, bool(attempts[-1]["correct"]), True))
            active = None
    if active is not None and active["attempts"]:
        routes.append(v70._route_record(active, None, False))
    audit = pd.DataFrame(routes)
    return _stats(audit, orders, _days(frame)), audit, int(excluded.sum())


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    val_components, oos_components = v77._load()
    val = v87._attach_raw(v77._blend(val_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75), pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_validation_v69.pkl"))
    oos = v87._attach_raw(v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75), pd.read_pickle(MODULE_DIR / "results_v69" / "campaign_risk_oos_v69.pkl"))
    val_first, val_second = _split(val)
    rows: list[dict] = []
    for feature_name, fields in v87.FEATURE_SETS.items():
        mean = val[list(fields)].astype(float).mean()
        scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
        val["trend_score"] = v87._trend_score(val, fields, mean, scale)
        oos["trend_score"] = v87._trend_score(oos, fields, mean, scale)
        val_first["trend_score"] = v87._trend_score(val_first, fields, mean, scale)
        val_second["trend_score"] = v87._trend_score(val_second, fields, mean, scale)
        alignment = ((2.0 * val["predicted_label__blend_candidate"].astype(int) - 1.0) * val["trend_score"]).dropna()
        for mode in MODES:
            cutoffs = (0.0,) if mode == "current" else [float(alignment.quantile(q)) for q in QUANTILES]
            for cutoff in cutoffs:
                first, _, first_excluded = _simulate(val_first, mode, cutoff)
                second, _, second_excluded = _simulate(val_second, mode, cutoff)
                full, _, full_excluded = _simulate(val, mode, cutoff)
                oos_stats, _, oos_excluded = _simulate(oos, mode, cutoff)
                rows.append({
                    "feature_set": feature_name,
                    "mode": mode,
                    "cutoff": cutoff,
                    "validation_first_excluded": first_excluded,
                    "validation_second_excluded": second_excluded,
                    "validation_full_excluded": full_excluded,
                    "oos_excluded": oos_excluded,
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
    chosen = pool.sort_values(["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day"], ascending=[True, True, False, False]).iloc[0]
    fields = v87.FEATURE_SETS[str(chosen["feature_set"])]
    mean = val[list(fields)].astype(float).mean()
    scale = val[list(fields)].astype(float).std().replace(0.0, 1.0).fillna(1.0)
    oos["trend_score"] = v87._trend_score(oos, fields, mean, scale)
    _, audit, _ = _simulate(oos, str(chosen["mode"]), float(chosen["cutoff"]))
    policy = f"v90_{chosen['feature_set']}_{chosen['mode']}_i{INITIAL:.2f}_r{RETRY}_c{float(chosen['cutoff']):.5g}"
    audit.insert(0, "policy", policy)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v90.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (frontier["feature_set"].eq(chosen["feature_set"]) & frontier["mode"].eq(chosen["mode"]) & frontier["cutoff"].eq(chosen["cutoff"])).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_trend_filter_feasibility_v90.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V90.md").write_text("\n".join([
        "# 严格10m趋势冲突跳过 V90",
        "",
        "固定 V80 的同向门控、初始0.52、补仓0.54；严重自身趋势冲突时跳过首单候选，不反向。",
        "",
        f"稳健选择策略：`{policy}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿在 sequential_10m_trend_filter_feasibility_v90.csv；逐战役 OOS 审计在 signal_audit_selected_v90.csv。",
    ]) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v90.json").write_text(json.dumps({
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
