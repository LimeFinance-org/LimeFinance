#!/usr/bin/env python3
"""V36: diversify the contract selected after a losing attempt.

V35 reached the 40/day boundary with global 5-of-6 consensus but still had
five all-wrong routes.  Those routes repeatedly selected 60m contracts.  V36
keeps the same rolling-start/global-consensus candidates and tests causal
retry diversification by symbol, horizon, or both.
"""

from __future__ import annotations

import json
import sys
from bisect import bisect_left
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v36"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = (0.56, 0.58, 0.59, 0.60, 0.61, 0.62, 0.64)
MODE = "global_5of6"
RULES = [
    "model",
    "flip_prev_prediction",
    "prefer_10m",
    "shorter_than_previous",
    "different_horizon",
    "different_symbol",
    "diversify_symbol_or_horizon",
    "opposite_and_diverse",
]


def select_candidates(frame: pd.DataFrame, threshold: float):
    eligible = v34.apply_mode(frame, MODE)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def choose_candidate(
    group: pd.DataFrame,
    rule: str,
    previous_prediction: int,
    previous_symbol: str,
    previous_horizon: int,
) -> pd.Series:
    def first(pool: pd.DataFrame) -> pd.Series:
        return pool.iloc[0] if not pool.empty else group.iloc[0]

    if rule == "model":
        return group.iloc[0]
    if rule == "flip_prev_prediction":
        return first(group[group["predicted_label"].astype(int).ne(previous_prediction)])
    if rule == "prefer_10m":
        return first(group[group["horizon_minutes"].eq(10)])
    if rule == "shorter_than_previous":
        shorter = group[group["horizon_minutes"].lt(previous_horizon)]
        if not shorter.empty:
            return shorter.sort_values(["horizon_minutes", "p_correct"], ascending=[True, False]).iloc[0]
        return group.iloc[0]
    if rule == "different_horizon":
        return first(group[group["horizon_minutes"].ne(previous_horizon)])
    if rule == "different_symbol":
        return first(group[group["symbol"].ne(previous_symbol)])
    if rule == "diversify_symbol_or_horizon":
        diverse = group[
            group["symbol"].ne(previous_symbol) | group["horizon_minutes"].ne(previous_horizon)
        ]
        return first(diverse)
    if rule == "opposite_and_diverse":
        diverse = group[
            group["predicted_label"].astype(int).ne(previous_prediction)
            & (group["symbol"].ne(previous_symbol) | group["horizon_minutes"].ne(previous_horizon))
        ]
        if not diverse.empty:
            return diverse.iloc[0]
        return first(group[group["predicted_label"].astype(int).ne(previous_prediction)])
    raise ValueError(rule)


def mixed_stakes(attempts: list[pd.Series]):
    cumulative = 0.0
    stakes = []
    for index, attempt in enumerate(attempts):
        odds = float(base.ODDS[int(attempt["horizon_minutes"])])
        stake = 1.0 if index == 0 else (cumulative + 1.0) / odds
        stakes.append(stake)
        cumulative += stake
    return stakes, cumulative


def route_campaign(initial: pd.Series, by_time, times, rule: str) -> dict:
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
        previous_prediction = int(current["predicted_label"])
        previous_symbol = str(current["symbol"])
        previous_horizon = int(current["horizon_minutes"])
        current = choose_candidate(by_time[times[position]], rule, previous_prediction, previous_symbol, previous_horizon)

    stakes, worst_exposure = mixed_stakes(attempts)
    correct = [
        i for i, attempt in enumerate(attempts)
        if int(attempt["predicted_label"]) == int(attempt["label"])
    ]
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
        "p_correct": float(first["p_correct"]),
        "label": int(first["label"]),
        "first_correct": first_correct,
        "first_attempt_equal_stake_pnl": float(base.ODDS[int(first["horizon_minutes"])] if first_correct else -1.0),
        "route_rule": rule,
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
        "route_p_corrects": ";".join(f"{float(a['p_correct']):.6f}" for a in attempts),
        "route_attempt_stakes": ";".join(f"{stake:.6f}" for stake in stakes),
        "initial_future_return": float(first["future_return"]),
        "model_name": first.get("model_name", ""),
    }


def make_routes(initials: pd.DataFrame, candidates: pd.DataFrame, rule: str) -> pd.DataFrame:
    if initials.empty or candidates.empty:
        return pd.DataFrame()
    ordered = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    by_time = {
        timestamp: group.reset_index(drop=True)
        for timestamp, group in ordered.groupby("event_time", sort=True)
    }
    times = list(by_time.keys())
    return pd.DataFrame([route_campaign(row, by_time, times, rule) for _, row in initials.iterrows()])


def evaluate(frame: pd.DataFrame, threshold: float, rule: str, days: int):
    initials, candidates = select_candidates(frame, threshold)
    routes = make_routes(initials, candidates, rule)
    return {"threshold": threshold, **v32.route_stats(routes, days)}, routes


def choose(frontier: pd.DataFrame) -> pd.Series:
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
    for rule in RULES:
        frontier = pd.DataFrame([{ "rule": rule, **evaluate(validation, threshold, rule, validation_days)[0]} for threshold in THRESHOLDS])
        chosen = choose(frontier)
        threshold = float(chosen["threshold"])
        val_stats, _ = evaluate(validation, threshold, rule, validation_days)
        oos_stats, oos_routes = evaluate(oos, threshold, rule, oos_days)
        name = f"v36_{MODE}_{rule}"
        row = {
            "model": name,
            "feature_count": len(features),
            "rolling_start_every_minutes": 10,
            "mode": MODE,
            "route_rule": rule,
            "threshold": threshold,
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
        policies[name] = {"mode": MODE, "route_rule": rule, "threshold": threshold, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "validation": val_stats, "oos": oos_stats}
        oos_routes.insert(0, "policy", name)
        oos_routes.to_csv(RESULTS_DIR / f"signal_audit_{MODE}_{rule}_v36.csv", index=False, encoding="utf-8-sig")
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows).sort_values(["oos_failures", "oos_complete_campaigns_per_day", "oos_recovery_accuracy"], ascending=[True, False, False])
    comparison.to_csv(RESULTS_DIR / "diverse_retry_feasibility_v36.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v36.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v36.json").write_text(json.dumps({"rolling_start_every_minutes": 10, "mode": MODE, "thresholds": list(THRESHOLDS), "rules": RULES, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 滚动起始+补仓合约多样化 V36",
        "",
        "沿用V35的每10分钟滚动起始和全局5/6一致性，只在上一笔亏损后改变下一笔的标的、周期或方向偏好；规则不读取未来标签。",
        "",
        "阈值和路由只在validation选择并冻结；严格总尝试为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐信号OOS路由审计保存在signal_audit_*_v36.csv。",
    ]
    (RESULTS_DIR / "REPORT_V36.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
