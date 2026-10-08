#!/usr/bin/env python3
"""V44: causal retry diversity with broader candidate pools.

V40 broadened retry pools but retained a simple model/follow/flip chooser.
V44 adds explicit causal diversification: after a loss, prefer a different
symbol and/or horizon, and optionally combine that with the opposite model
direction. It never reads future labels and keeps five total attempts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v44"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
INITIAL_THRESHOLDS = (0.59, 0.60)
RETRY_MODES = ("global_4of6", "symbol_2of3", "none")
RETRY_THRESHOLDS = (0.50, 0.54, 0.56, 0.58, 0.60)
RULES = ("model", "flip_prev_prediction", "different_horizon", "different_symbol", "diversify", "opposite_diverse")


def context(frame: pd.DataFrame, mode: str, threshold: float) -> dict:
    return v40.build_context(frame, mode, threshold)


def choose_candidate(group: list[dict], rule: str, previous: dict, first_prediction: int, retry_index: int) -> dict:
    previous_prediction = int(previous["predicted_label"])
    previous_actual = int(previous["label"])
    if rule == "model":
        desired = None
    elif rule == "flip_prev_prediction":
        desired = 1 - previous_prediction
    elif rule == "different_horizon":
        desired = None
    elif rule == "different_symbol":
        desired = None
    elif rule == "diversify":
        desired = previous_prediction if retry_index % 2 == 0 else 1 - previous_prediction
    elif rule == "opposite_diverse":
        desired = 1 - previous_prediction
    else:
        raise ValueError(rule)

    preferred = group
    if desired is not None:
        preferred = [candidate for candidate in preferred if candidate["predicted_label"] == desired]
        if not preferred:
            preferred = group

    if rule == "different_horizon":
        different = [candidate for candidate in preferred if candidate["horizon_minutes"] != previous["horizon_minutes"]]
        if different:
            return different[0]
    elif rule == "different_symbol":
        different = [candidate for candidate in preferred if candidate["symbol"] != previous["symbol"]]
        if different:
            return different[0]
    elif rule == "diversify":
        different = [candidate for candidate in preferred if candidate["symbol"] != previous["symbol"] and candidate["horizon_minutes"] != previous["horizon_minutes"]]
        if different:
            return different[0]
        different = [candidate for candidate in preferred if candidate["symbol"] != previous["symbol"] or candidate["horizon_minutes"] != previous["horizon_minutes"]]
        if different:
            return different[0]
    elif rule == "opposite_diverse":
        different = [candidate for candidate in preferred if candidate["symbol"] != previous["symbol"] and candidate["horizon_minutes"] != previous["horizon_minutes"]]
        if different:
            return different[0]
        different = [candidate for candidate in preferred if candidate["symbol"] != previous["symbol"] or candidate["horizon_minutes"] != previous["horizon_minutes"]]
        if different:
            return different[0]
    return preferred[0] if preferred else group[0]


def route(initial: dict, retry_context: dict, rule: str) -> dict:
    attempts = []
    current = initial
    first_prediction = int(initial["predicted_label"])
    by_time = retry_context["by_time"]
    times = retry_context["times"]
    from bisect import bisect_left

    for attempt_index in range(MAX_ATTEMPTS):
        attempts.append(current)
        if attempt_index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(minutes=int(current["horizon_minutes"]))
        position = bisect_left(times, next_time)
        if position >= len(times):
            break
        current = choose_candidate(by_time[times[position]], rule, current, first_prediction, attempt_index)

    stakes, worst_exposure = v40._mixed_stakes(attempts)
    correct_indexes = [index for index, attempt in enumerate(attempts) if attempt["predicted_label"] == attempt["label"]]
    success = bool(correct_indexes)
    complete = len(attempts) == MAX_ATTEMPTS
    first = attempts[0]
    first_correct = int(first["predicted_label"] == first["label"])
    return {
        "signal_id": f"{first['symbol']}_{first['horizon_minutes']}_{first['event_time'].isoformat()}",
        "event_time": first["event_time"],
        "symbol": first["symbol"],
        "horizon_minutes": first["horizon_minutes"],
        "odds_initial": float(base.ODDS[first["horizon_minutes"]]),
        "direction": first["direction"],
        "p_up": first["p_up"],
        "p_correct": first["p_correct"],
        "label": first["label"],
        "first_correct": first_correct,
        "first_attempt_equal_stake_pnl": float(base.ODDS[first["horizon_minutes"]] if first_correct else -1.0),
        "route_rule": rule,
        "route_complete": int(complete),
        "available_attempts": len(attempts),
        "campaign_success_within_5_total_attempts": int(success) if complete else None,
        "campaign_loss_after_5_total_attempts": int(not success) if complete else None,
        "attempts_used": (correct_indexes[0] + 1) if success else len(attempts),
        "topups_used": ((correct_indexes[0] + 1) if success else len(attempts)) - 1,
        "recovery_stake_campaign_pnl": (1.0 if success else -worst_exposure) if complete else None,
        "max_exposure_if_all_5_attempts_wrong": worst_exposure if complete else None,
        "route_symbols": ";".join(attempt["symbol"] for attempt in attempts),
        "route_horizons": ";".join(str(attempt["horizon_minutes"]) for attempt in attempts),
        "route_directions": ";".join(attempt["direction"] for attempt in attempts),
        "route_p_corrects": ";".join(f"{attempt['p_correct']:.6f}" for attempt in attempts),
        "route_attempt_stakes": ";".join(f"{stake:.6f}" for stake in stakes),
        "initial_future_return": first["future_return"],
        "model_name": first["model_name"],
    }


def evaluate(initial_context: dict, retry_context: dict, rule: str, days: int, with_routes: bool = False):
    routes = [route(initial, retry_context, rule) for initial in initial_context["initials"]]
    stats = v40.route_stats_fast(routes, days)
    return stats, routes if with_routes else []


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(["validation_complete_campaigns_per_day", "validation_failures"], ascending=[False, True]).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(["validation_failures", "validation_complete_campaigns_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "fit", "model": "v35_lgbm_pooled_rolling_start"}), flush=True)
    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)

    val_initial = {(threshold): context(validation, "global_5of6", threshold) for threshold in INITIAL_THRESHOLDS}
    oos_initial = {(threshold): context(oos, "global_5of6", threshold) for threshold in INITIAL_THRESHOLDS}
    val_retry = {(mode, threshold): context(validation, mode, threshold) for mode in RETRY_MODES for threshold in RETRY_THRESHOLDS}
    oos_retry = {(mode, threshold): context(oos, mode, threshold) for mode in RETRY_MODES for threshold in RETRY_THRESHOLDS}

    rows = []
    policies = {}
    for initial_threshold in INITIAL_THRESHOLDS:
        for retry_mode in RETRY_MODES:
            for retry_threshold in RETRY_THRESHOLDS:
                for rule in RULES:
                    val_stats, _ = evaluate(val_initial[initial_threshold], val_retry[(retry_mode, retry_threshold)], rule, validation_days)
                    oos_stats, _ = evaluate(oos_initial[initial_threshold], oos_retry[(retry_mode, retry_threshold)], rule, oos_days)
                    name = f"v44_init{initial_threshold:.2f}_{retry_mode}_p{retry_threshold:.2f}_{rule}"
                    row = {"model": name, "initial_threshold": initial_threshold, "retry_mode": retry_mode, "retry_threshold": retry_threshold, "route_rule": rule, "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_selected_signals_per_day": val_stats["signals_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_selected_signals_per_day": oos_stats["signals_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"]}
                    rows.append(row)
                    policies[name] = {**row, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_routes = evaluate(oos_initial[float(chosen["initial_threshold"])], oos_retry[(str(chosen["retry_mode"]), float(chosen["retry_threshold"]))], str(chosen["route_rule"]), oos_days, with_routes=True)
    audit = pd.DataFrame(selected_routes)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v44.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "diversity_retry_feasibility_v44.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v44.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v44.json").write_text(json.dumps({"initial_thresholds": list(INITIAL_THRESHOLDS), "retry_modes": list(RETRY_MODES), "retry_thresholds": list(RETRY_THRESHOLDS), "rules": list(RULES), "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = ["# 多样化补仓路由 V44", "", "在严格首笔候选基础上，补仓优先换币种/换周期，并测试上一笔方向反向；所有选择只使用当时可见预测与已结算结果。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "总尝试严格为初始1次+最多4次补仓，共5次；逐信号OOS审计保存在signal_audit_selected_v44.csv。"]
    (RESULTS_DIR / "REPORT_V44.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
