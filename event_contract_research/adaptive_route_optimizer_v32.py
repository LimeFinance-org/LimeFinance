#!/usr/bin/env python3
"""V32: adaptive direction routing after a losing settlement.

V20 always selected the highest-confidence candidate at the next settlement
time.  This pass keeps the candidate score frozen, but tests whether the
direction of the next contract should follow or oppose the last settled
prediction/outcome.  The route rule is chosen on validation only and then
frozen for OOS.

The initial signal is the top candidate at each timestamp.  Retry candidates
keep all qualifying BTC/ETH and 10m/30m/60m rows, so a retry can change both
the contract and the direction without consulting the future label.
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

import micro_cross_optimizer_v31 as v31  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v32"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
# V31's validation frontier concentrated the useful boundary near 0.60.  A
# narrow final scan keeps this routing comparison reproducible and avoids
# spending most of the run time re-evaluating obviously low-capacity policies.
THRESHOLDS = (0.585, 0.595, 0.605)
MODEL_NAMES = ["lgbm_group", "lgbm_pooled"]
RULES = [
    "model",
    "follow_prev_prediction",
    "flip_prev_prediction",
    "follow_prev_actual",
    "flip_prev_actual",
    "alternate_from_first",
]


def select_candidates(frame: pd.DataFrame, threshold: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return one initial candidate per timestamp and the full retry pool."""
    candidates = frame[frame["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1).copy()
    return initials.reset_index(drop=True), candidates


def _choose_direction_candidate(group: pd.DataFrame, desired: int | None) -> pd.Series:
    if desired is not None:
        preferred = group[group["predicted_label"].astype(int).eq(int(desired))]
        if not preferred.empty:
            return preferred.iloc[0]
    return group.iloc[0]


def _next_candidate(
    group: pd.DataFrame,
    rule: str,
    previous_prediction: int,
    previous_actual: int,
    first_prediction: int,
    retry_index: int,
) -> pd.Series:
    if rule == "model":
        desired = None
    elif rule == "follow_prev_prediction":
        desired = previous_prediction
    elif rule == "flip_prev_prediction":
        desired = 1 - previous_prediction
    elif rule == "follow_prev_actual":
        desired = previous_actual
    elif rule == "flip_prev_actual":
        desired = 1 - previous_actual
    elif rule == "alternate_from_first":
        desired = first_prediction if retry_index % 2 == 0 else 1 - first_prediction
    else:
        raise ValueError(rule)
    return _choose_direction_candidate(group, desired)


def _mixed_stake_schedule(attempts: list[pd.Series]) -> tuple[list[float], float]:
    cumulative_loss = 0.0
    stakes: list[float] = []
    for index, attempt in enumerate(attempts):
        odds = float(base.ODDS[int(attempt["horizon_minutes"])])
        stake = 1.0 if index == 0 else (cumulative_loss + 1.0) / odds
        stakes.append(stake)
        cumulative_loss += stake
    return stakes, cumulative_loss


def route_campaign(
    initial: pd.Series,
    by_time: dict[pd.Timestamp, pd.DataFrame],
    times: list[pd.Timestamp],
    rule: str,
) -> dict:
    """Build a causal route; only settled outcomes affect future choices."""
    attempts: list[pd.Series] = []
    current = initial
    first_prediction = int(initial["predicted_label"])
    previous_prediction = first_prediction
    previous_actual = first_prediction
    for attempt_index in range(MAX_ATTEMPTS):
        attempts.append(current)
        actual = int(current["label"])
        prediction = int(current["predicted_label"])
        # A hit ends the campaign economically, but we still need to build the
        # remaining observable route slots to decide whether a five-slot
        # campaign is complete.  Later slots cannot change the already-known
        # success result, and no future label is used to choose them.
        if attempt_index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(
            minutes=int(current["horizon_minutes"])
        )
        next_position = bisect_left(times, next_time)
        if next_position >= len(times):
            break
        current_time = times[next_position]
        previous_prediction = prediction
        previous_actual = actual
        current = _next_candidate(
            by_time[current_time],
            rule,
            previous_prediction,
            previous_actual,
            first_prediction,
            attempt_index,
        )

    stakes, worst_exposure = _mixed_stake_schedule(attempts)
    correct_indexes = [
        index
        for index, attempt in enumerate(attempts)
        if int(attempt["predicted_label"]) == int(attempt["label"])
    ]
    success = bool(correct_indexes)
    complete = len(attempts) == MAX_ATTEMPTS
    attempts_used = correct_indexes[0] + 1 if success else len(attempts)
    first = attempts[0]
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
        "first_attempt_equal_stake_pnl": float(
            base.ODDS[int(first["horizon_minutes"])] if first_correct else -1.0
        ),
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
    # ``ordered`` is already sorted by event_time and then confidence, so the
    # groupby preserves the desired within-timestamp order.  Avoid sorting
    # every small timestamp group again for each threshold/rule scan.
    by_time = {
        timestamp: group.reset_index(drop=True)
        for timestamp, group in ordered.groupby("event_time", sort=True)
    }
    times = list(by_time.keys())
    return pd.DataFrame(
        [route_campaign(initial, by_time, times, rule) for _, initial in initials.iterrows()]
    )


def route_stats(routes: pd.DataFrame, days: int) -> dict:
    if routes.empty:
        return {
            "selected_signals": 0,
            "signals_per_day": 0.0,
            "complete_campaigns": 0,
            "complete_campaigns_per_day": 0.0,
            "failed_campaigns": 0,
            "recovery_accuracy": np.nan,
            "first_accuracy": np.nan,
            "recovery_stake_pnl": 0.0,
        }
    complete = routes[routes["route_complete"].eq(1)].copy()
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {
        "selected_signals": int(len(routes)),
        "signals_per_day": float(len(routes) / max(days, 1)),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "first_accuracy": float(complete["first_correct"].mean()) if not complete.empty else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
    }


def evaluate_threshold(frame: pd.DataFrame, threshold: float, rule: str, days: int) -> tuple[dict, pd.DataFrame]:
    initials, candidates = select_candidates(frame, threshold)
    routes = make_routes(initials, candidates, rule)
    return {"threshold": float(threshold), **route_stats(routes, days)}, routes


def choose_validation_policy(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["complete_campaigns_per_day", "failed_campaigns", "recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["failed_campaigns", "complete_campaigns_per_day", "recovery_accuracy", "recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v31.build_dataset_v31()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows: list[dict] = []
    policies: dict[str, dict] = {}

    for model_name in MODEL_NAMES:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation = v31.predict_window(
            events, features, model_name, split.train_end, split.train_end, split.validation_end
        )
        oos = v31.predict_window(
            events, features, model_name, split.validation_end, split.validation_end, None
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        for rule in RULES:
            frontier_rows = [
                {"rule": rule, **evaluate_threshold(validation, threshold, rule, validation_days)[0]}
                for threshold in THRESHOLDS
            ]
            frontier = pd.DataFrame(frontier_rows)
            chosen = choose_validation_policy(frontier)
            threshold = float(chosen["threshold"])
            val_stats, val_routes = evaluate_threshold(validation, threshold, rule, validation_days)
            oos_stats, oos_routes = evaluate_threshold(oos, threshold, rule, oos_days)
            policy_name = f"v32_{model_name}_{rule}"
            row = {
                "model": policy_name,
                "feature_count": len(features),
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
                "selected_on_validation": 1,
            }
            rows.append(row)
            policies[policy_name] = {
                "threshold": threshold,
                "route_rule": rule,
                "selection_set": "validation only",
                "max_total_attempts": MAX_ATTEMPTS,
                "validation": val_stats,
                "oos": oos_stats,
            }
            oos_routes.insert(0, "policy", policy_name)
            oos_routes.to_csv(
                RESULTS_DIR / f"signal_audit_{model_name}_{rule}_v32.csv",
                index=False,
                encoding="utf-8-sig",
            )
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows).sort_values(
        ["oos_failures", "oos_complete_campaigns_per_day", "oos_recovery_accuracy"],
        ascending=[True, False, False],
    )
    comparison.to_csv(RESULTS_DIR / "adaptive_route_feasibility_v32.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v32.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v32.json").write_text(
        json.dumps(
            {
                "feature_count": len(features),
                "thresholds": list(THRESHOLDS),
                "rules": RULES,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation only",
                "comparison": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    report = [
        "# 结算后方向自适应五次路由 V32",
        "",
        "初始信号取每个时刻最高p_correct候选；补仓候选保留满足阈值的全部BTC/ETH与10m/30m/60m合约。亏损后只根据已结算的上一笔预测/实际方向选择跟随、反向或交替方向，绝不读取未来标签。",
        "",
        "阈值和路由规则只在validation选择并冻结；OOS仅用于严格样本外检验。总尝试为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "每个候选策略的OOS逐信号路由审计保存在signal_audit_*_v32.csv。",
    ]
    (RESULTS_DIR / "REPORT_V32.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
