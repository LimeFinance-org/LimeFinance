#!/usr/bin/env python3
"""V52: reverse the model direction after a causal run of losses."""

from __future__ import annotations

import json
import sys
import warnings
from bisect import bisect_left
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v52"
BASE_MODE = "global_5of6"
BASE_THRESHOLD = 0.60
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
TRIGGERS = (1, 2, 3, 4)


def mixed_stakes(attempts: list[dict]) -> tuple[list[float], float]:
    cumulative_loss = 0.0
    stakes = []
    for index, attempt in enumerate(attempts):
        odds = float(base.ODDS[int(attempt["horizon_minutes"])])
        stake = 1.0 if index == 0 else (cumulative_loss + 1.0) / odds
        stakes.append(stake)
        cumulative_loss += stake
    return stakes, cumulative_loss


def route_with_loss_flip(initial: dict, context: dict, trigger: int) -> dict:
    attempts: list[dict] = []
    current = dict(initial)
    all_previous_wrong = True
    by_time = context["by_time"]
    times = context["times"]
    for attempt_index in range(MAX_ATTEMPTS):
        selected = dict(current)
        override = attempt_index >= trigger and all_previous_wrong
        if override:
            selected["predicted_label"] = 1 - int(selected["predicted_label"])
            selected["direction"] = "UP" if selected["predicted_label"] == 1 else "DOWN"
            selected["p_correct"] = 1.0 - float(current["p_correct"])
        attempts.append(selected)
        actual = int(current["label"])
        if int(selected["predicted_label"]) == actual:
            all_previous_wrong = False
        if attempt_index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(minutes=int(current["horizon_minutes"]))
        next_position = bisect_left(times, next_time)
        if next_position >= len(times):
            break
        current = dict(by_time[times[next_position]][0])
    stakes, worst_exposure = mixed_stakes(attempts)
    correct_indexes = [index for index, attempt in enumerate(attempts) if int(attempt["predicted_label"]) == int(attempt["label"])]
    success = bool(correct_indexes)
    complete = len(attempts) == MAX_ATTEMPTS
    first = attempts[0]
    return {
        "signal_id": f"{first['symbol']}_{first['horizon_minutes']}_{first['event_time'].isoformat()}",
        "event_time": first["event_time"], "symbol": first["symbol"], "horizon_minutes": int(first["horizon_minutes"]),
        "odds_initial": float(base.ODDS[int(first["horizon_minutes"])]), "direction": first["direction"],
        "p_up": float(first["p_up"]), "p_correct": float(first["p_correct"]), "label": int(first["label"]),
        "first_correct": int(int(first["predicted_label"]) == int(first["label"])),
        "first_attempt_equal_stake_pnl": float(base.ODDS[int(first["horizon_minutes"])] if int(first["predicted_label"]) == int(first["label"] ) else -1.0),
        "route_rule": f"flip_after_{trigger}_losses", "route_complete": int(complete), "available_attempts": len(attempts),
        "campaign_success_within_5_total_attempts": int(success) if complete else None,
        "campaign_loss_after_5_total_attempts": int(not success) if complete else None,
        "attempts_used": correct_indexes[0] + 1 if success else len(attempts), "topups_used": (correct_indexes[0] if success else len(attempts) - 1),
        "recovery_stake_campaign_pnl": (1.0 if success else -worst_exposure) if complete else None,
        "max_exposure_if_all_5_attempts_wrong": worst_exposure if complete else None,
        "route_symbols": ";".join(str(attempt["symbol"]) for attempt in attempts),
        "route_horizons": ";".join(str(int(attempt["horizon_minutes"])) for attempt in attempts),
        "route_directions": ";".join(str(attempt["direction"]) for attempt in attempts),
        "route_p_corrects": ";".join(f"{float(attempt['p_correct']):.6f}" for attempt in attempts),
        "route_attempt_stakes": ";".join(f"{stake:.6f}" for stake in stakes),
        "initial_future_return": float(first["future_return"]), "model_name": first["model_name"],
        "final_attempt_direction_overridden": int(any(attempt_index >= trigger for attempt_index in range(len(attempts)) if all_previous_wrong)),
    }


def evaluate(context: dict, trigger: int, days: int) -> tuple[dict, pd.DataFrame]:
    routes = [route_with_loss_flip(initial, context, trigger) for initial in context["initials"]]
    routes_frame = pd.DataFrame(routes)
    complete = routes_frame[routes_frame["route_complete"].eq(1)]
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    stats = {
        "selected_signals": int(len(routes_frame)), "signals_per_day": float(len(routes_frame) / max(days, 1)),
        "complete_campaigns": int(len(complete)), "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "failed_campaigns": failures, "recovery_accuracy": float(1.0 - failures / max(len(complete), 1)),
        "first_accuracy": float(complete["first_correct"].mean()) if len(complete) else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if len(complete) else 0.0,
    }
    return stats, routes_frame


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(["validation_failures", "validation_signals_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "predict"}), flush=True)
    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    rows = []
    policies = {}
    for trigger in TRIGGERS:
        val_context = v40.build_context(validation, BASE_MODE, BASE_THRESHOLD)
        oos_context = v40.build_context(oos, BASE_MODE, BASE_THRESHOLD)
        val_stats, _ = evaluate(val_context, trigger, validation_days)
        oos_stats, _ = evaluate(oos_context, trigger, oos_days)
        name = f"v52_flip_after_{trigger}_losses"
        row = {"model": name, "trigger_losses": trigger, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"]}
        rows.append(row)
        policies[name] = {**row, "selection_set": "validation only", "base_mode": BASE_MODE, "base_threshold": BASE_THRESHOLD, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    oos_context = v40.build_context(oos, BASE_MODE, BASE_THRESHOLD)
    _, selected_oos = evaluate(oos_context, int(chosen["trigger_losses"]), oos_days)
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v52.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "final_attempt_flip_feasibility_v52.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v52.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v52.json").write_text(json.dumps({"selection_set": "validation only", "selected_policy": chosen_name, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V52.md").write_text("\n".join(["# 连续错误后的最终笔方向反转 V52", "", "当此前连续若干笔已结算错误时，将当前模型方向反转；只使用已结算结果，触发次数只在validation选择。严格总尝试为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v52.csv。",]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
