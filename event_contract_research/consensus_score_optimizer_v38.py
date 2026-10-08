#!/usr/bin/env python3
"""V38: rank rolling-start candidates by confidence plus consensus strength."""

from __future__ import annotations

import json
import sys
from bisect import bisect_left
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v38"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = (0.56, 0.58, 0.59, 0.60, 0.61, 0.62)
ALPHAS = (0.0, 0.01, 0.02, 0.03, 0.05, 0.08)


def add_score(frame: pd.DataFrame, alpha: float) -> pd.DataFrame:
    output = v34.add_votes(frame)
    output = output[
        output["global_n"].eq(6)
        & output["global_agreement"].ge(5.0 / 6.0)
        & output["predicted_label"].eq(output["global_consensus"])
    ].copy()
    output["raw_p_correct"] = output["p_correct"].astype(float)
    output["route_score"] = output["raw_p_correct"] + alpha * (output["global_agreement"] - 5.0 / 6.0)
    return output


def select_candidates(frame: pd.DataFrame, threshold: float, alpha: float):
    eligible = add_score(frame, alpha)
    candidates = eligible[eligible["raw_p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "route_score", "raw_p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def mixed_stakes(attempts):
    cumulative = 0.0
    stakes = []
    for index, attempt in enumerate(attempts):
        odds = float(base.ODDS[int(attempt["horizon_minutes"])])
        stake = 1.0 if index == 0 else (cumulative + 1.0) / odds
        stakes.append(stake)
        cumulative += stake
    return stakes, cumulative


def route_campaign(initial, by_time, times):
    attempts = []
    current = initial
    for index in range(MAX_ATTEMPTS):
        attempts.append(current)
        if index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(minutes=int(current["horizon_minutes"]))
        position = bisect_left(times, next_time)
        if position >= len(times):
            break
        current = by_time[times[position]].iloc[0]
    stakes, worst_exposure = mixed_stakes(attempts)
    correct = [i for i, attempt in enumerate(attempts) if int(attempt["predicted_label"]) == int(attempt["label"])]
    success = bool(correct)
    complete = len(attempts) == MAX_ATTEMPTS
    first = attempts[0]
    attempts_used = correct[0] + 1 if success else len(attempts)
    first_correct = int(int(first["predicted_label"]) == int(first["label"]))
    return {
        "signal_id": f"{first['symbol']}_{int(first['horizon_minutes'])}_{first['event_time'].isoformat()}",
        "event_time": first["event_time"],
        "symbol": first["symbol"],
        "horizon_minutes": int(first["horizon_minutes"]),
        "odds_initial": float(base.ODDS[int(first["horizon_minutes"])]),
        "direction": first["direction"],
        "p_up": float(first["p_up"]),
        "p_correct": float(first["raw_p_correct"]),
        "initial_route_score": float(first["route_score"]),
        "label": int(first["label"]),
        "first_correct": first_correct,
        "first_attempt_equal_stake_pnl": float(base.ODDS[int(first["horizon_minutes"])] if first_correct else -1.0),
        "route_complete": int(complete),
        "available_attempts": len(attempts),
        "campaign_success_within_5_total_attempts": int(success) if complete else np.nan,
        "campaign_loss_after_5_total_attempts": int(not success) if complete else np.nan,
        "attempts_used": attempts_used,
        "topups_used": attempts_used - 1,
        "recovery_stake_campaign_pnl": (1.0 if success else -worst_exposure) if complete else np.nan,
        "max_exposure_if_all_5_attempts_wrong": worst_exposure if complete else np.nan,
        "route_symbols": ";".join(str(a["symbol"]) for a in attempts),
        "route_horizons": ";".join(str(int(a["horizon_minutes"])) for a in attempts),
        "route_directions": ";".join(str(a["direction"]) for a in attempts),
        "route_p_corrects": ";".join(f"{float(a['raw_p_correct']):.6f}" for a in attempts),
        "route_scores": ";".join(f"{float(a['route_score']):.6f}" for a in attempts),
        "route_attempt_stakes": ";".join(f"{stake:.6f}" for stake in stakes),
        "initial_future_return": float(first["future_return"]),
        "model_name": first.get("model_name", ""),
    }


def make_routes(initials: pd.DataFrame, candidates: pd.DataFrame) -> pd.DataFrame:
    if initials.empty or candidates.empty:
        return pd.DataFrame()
    ordered = candidates.sort_values(
        ["event_time", "route_score", "raw_p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, False, True],
    ).reset_index(drop=True)
    by_time = {timestamp: group.reset_index(drop=True) for timestamp, group in ordered.groupby("event_time", sort=True)}
    times = list(by_time.keys())
    return pd.DataFrame([route_campaign(row, by_time, times) for _, row in initials.iterrows()])


def evaluate(frame, threshold, alpha, days):
    initials, candidates = select_candidates(frame, threshold, alpha)
    routes = make_routes(initials, candidates)
    return {"threshold": threshold, "alpha": alpha, **v34.v32.route_stats(routes, days)}, routes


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
    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    rows, policies = [], {}
    frontier_rows = []
    for alpha in ALPHAS:
        for threshold in THRESHOLDS:
            stats, _ = evaluate(validation, threshold, alpha, validation_days)
            frontier_rows.append(stats)
    frontier = pd.DataFrame(frontier_rows)
    chosen = choose(frontier)
    # Evaluate all alpha/threshold combinations on OOS for a transparent
    # frontier, while the marked policy below is selected only on validation.
    for alpha in ALPHAS:
        for threshold in THRESHOLDS:
            val_stats, _ = evaluate(validation, threshold, alpha, validation_days)
            oos_stats, oos_routes = evaluate(oos, threshold, alpha, oos_days)
            selected = int(float(alpha) == float(chosen["alpha"]) and float(threshold) == float(chosen["threshold"]))
            name = f"v38_global_5of6_alpha{alpha:.2f}_p{threshold:.2f}"
            row = {
                "model": name,
                "feature_count": len(features),
                "alpha_consensus_bonus": alpha,
                "threshold": threshold,
                "selected_on_validation": selected,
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
            policies[name] = {"alpha": alpha, "threshold": threshold, "selected_on_validation": selected, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "validation": val_stats, "oos": oos_stats}
            if selected:
                oos_routes.insert(0, "policy", name)
                oos_routes.to_csv(RESULTS_DIR / "signal_audit_selected_v38.csv", index=False, encoding="utf-8-sig")
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows).sort_values(["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "consensus_score_feasibility_v38.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v38.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v38.json").write_text(json.dumps({"rolling_start_every_minutes": 10, "alphas": list(ALPHAS), "thresholds": list(THRESHOLDS), "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selected_validation": {"alpha": float(chosen["alpha"]), "threshold": float(chosen["threshold"])}, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 一致性加权排序 V38",
        "",
        "在V35滚动起始、全局5/6一致性基础上，按p_correct加全局6/6一致性奖励排序；alpha和阈值只在validation选择并冻结。",
        "",
        "严格总尝试为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "validation选中的策略逐信号OOS审计保存在signal_audit_selected_v38.csv。",
    ]
    (RESULTS_DIR / "REPORT_V38.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
