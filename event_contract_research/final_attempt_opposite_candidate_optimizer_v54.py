#!/usr/bin/env python3
"""V54: after four losses, choose a same-time opposite candidate if available."""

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
import final_attempt_flip_optimizer_v52 as v52  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v54"
BASE_MODE = "global_5of6"
BASE_THRESHOLD = 0.60
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
MODES = ("opposite_candidate", "opposite_or_flip")
TRIGGERS = (1, 2, 3, 4)


def route(initial: dict, context: dict, mode: str, trigger: int) -> dict:
    attempts: list[dict] = []
    current = dict(initial)
    all_previous_wrong = True
    overridden = False
    by_time = context["by_time"]
    times = context["times"]
    for attempt_index in range(MAX_ATTEMPTS):
        selected = dict(current)
        if attempt_index == trigger and all_previous_wrong:
            opposite = next((dict(item) for item in by_time.get(current["event_time"], []) if int(item["predicted_label"]) != int(current["predicted_label"])), None)
            if opposite is not None:
                selected = opposite
                overridden = True
            elif mode == "opposite_or_flip":
                selected["predicted_label"] = 1 - int(selected["predicted_label"])
                selected["direction"] = "UP" if selected["predicted_label"] == 1 else "DOWN"
                selected["p_correct"] = 1.0 - float(current["p_correct"])
                overridden = True
        attempts.append(selected)
        if int(selected["predicted_label"]) == int(current["label"]):
            all_previous_wrong = False
        if attempt_index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(minutes=int(current["horizon_minutes"]))
        next_position = bisect_left(times, next_time)
        if next_position >= len(times):
            break
        current = dict(by_time[times[next_position]][0])
    stakes, worst_exposure = v52.mixed_stakes(attempts)
    correct_indexes = [i for i, item in enumerate(attempts) if int(item["predicted_label"]) == int(item["label"])]
    success = bool(correct_indexes)
    complete = len(attempts) == MAX_ATTEMPTS
    first = attempts[0]
    return {
        "signal_id": f"{first['symbol']}_{first['horizon_minutes']}_{first['event_time'].isoformat()}", "event_time": first["event_time"], "symbol": first["symbol"], "horizon_minutes": int(first["horizon_minutes"]),
        "odds_initial": float(base.ODDS[int(first["horizon_minutes"])]), "direction": first["direction"], "p_up": float(first["p_up"]), "p_correct": float(first["p_correct"]), "label": int(first["label"]),
        "first_correct": int(int(first["predicted_label"]) == int(first["label"])), "first_attempt_equal_stake_pnl": float(base.ODDS[int(first["horizon_minutes"])] if int(first["predicted_label"]) == int(first["label"]) else -1.0),
        "route_rule": f"{mode}_after_{trigger}_losses", "route_complete": int(complete), "available_attempts": len(attempts), "campaign_success_within_5_total_attempts": int(success) if complete else None, "campaign_loss_after_5_total_attempts": int(not success) if complete else None,
        "attempts_used": correct_indexes[0] + 1 if success else len(attempts), "topups_used": correct_indexes[0] if success else len(attempts) - 1, "recovery_stake_campaign_pnl": (1.0 if success else -worst_exposure) if complete else None, "max_exposure_if_all_5_attempts_wrong": worst_exposure if complete else None,
        "route_symbols": ";".join(str(item["symbol"]) for item in attempts), "route_horizons": ";".join(str(int(item["horizon_minutes"])) for item in attempts), "route_directions": ";".join(str(item["direction"]) for item in attempts), "route_p_corrects": ";".join(f"{float(item['p_correct']):.6f}" for item in attempts), "route_attempt_stakes": ";".join(f"{stake:.6f}" for stake in stakes),
        "initial_future_return": float(first["future_return"]), "model_name": first["model_name"], "final_attempt_changed": int(overridden),
    }


def evaluate(context: dict, mode: str, trigger: int, days: int) -> tuple[dict, pd.DataFrame]:
    routes = pd.DataFrame([route(initial, context, mode, trigger) for initial in context["initials"]])
    complete = routes[routes["route_complete"].eq(1)]
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {"selected_signals": len(routes), "signals_per_day": len(routes) / max(days, 1), "complete_campaigns": len(complete), "complete_campaigns_per_day": len(complete) / max(days, 1), "failed_campaigns": failures, "recovery_accuracy": 1.0 - failures / max(len(complete), 1), "first_accuracy": float(complete["first_correct"].mean()) if len(complete) else np.nan, "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if len(complete) else 0.0}, routes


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
    val_context = v40.build_context(validation, BASE_MODE, BASE_THRESHOLD); oos_context = v40.build_context(oos, BASE_MODE, BASE_THRESHOLD)
    rows = []; policies = {}
    for mode in MODES:
        for trigger in TRIGGERS:
            val_stats, _ = evaluate(val_context, mode, trigger, validation_days); oos_stats, _ = evaluate(oos_context, mode, trigger, oos_days)
            name = f"v54_{mode}_after_{trigger}_losses"
            row = {"model": name, "route_mode": mode, "trigger_losses": trigger, "validation_signals_per_day": val_stats["signals_per_day"], "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"], "validation_failures": val_stats["failed_campaigns"], "validation_recovery_accuracy": val_stats["recovery_accuracy"], "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"], "oos_signals_per_day": oos_stats["signals_per_day"], "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"], "oos_failures": oos_stats["failed_campaigns"], "oos_recovery_accuracy": oos_stats["recovery_accuracy"], "oos_first_accuracy": oos_stats["first_accuracy"], "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"]}
            rows.append(row); policies[name] = {**row, "selection_set": "validation only", "base_mode": BASE_MODE, "base_threshold": BASE_THRESHOLD, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows); target = comparison[comparison["validation_signals_per_day"].ge(TARGET_PER_DAY)]; zero = target[target["validation_failures"].eq(0)]; chosen = (zero if not zero.empty else target).sort_values(["validation_failures", "validation_signals_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"], ascending=[True, False, False, False]).iloc[0]
    chosen_name = str(chosen["model"]); _, selected_oos = evaluate(oos_context, str(chosen["route_mode"]), int(chosen["trigger_losses"]), oos_days); selected_oos.insert(0, "policy", chosen_name); selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v54.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int); comparison.to_csv(RESULTS_DIR / "final_attempt_opposite_candidate_feasibility_v54.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v54.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V54.md").write_text("\n".join(["# 第五笔反向候选 V54", "", "前四笔均错时，在第五笔结算时刻优先选已有反向候选；无反向候选时分别测试保持失败或反转方向。规则只在validation选择，严格总尝试为初始1次+最多4次补仓，共5次。", "", comparison.to_markdown(index=False, floatfmt=".4f"), "", "逐信号OOS审计保存在signal_audit_selected_v54.csv。",]) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_signals_per_day": float(chosen["oos_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
