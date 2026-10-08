#!/usr/bin/env python3
"""V42: validation-only per-symbol/per-horizon threshold allocation.

The rolling global-5/6 route has failures concentrated in particular
symbol/horizon groups. V42 searches a small causal threshold vector for
BTC/ETH x 10m/30m/60m. Thresholds are chosen only on validation; the chosen
vector is then frozen for OOS. A fast cached route evaluator keeps the search
auditable while retaining the strict five-total-attempt definition.
"""

from __future__ import annotations

import json
import random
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
import rolling_model_optimizer_v37 as v37  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v42"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
GROUPS = tuple((symbol, horizon) for symbol in base.SYMBOLS for horizon in (10, 30, 60))
OPTIONS = (0.56, 0.58, 0.60, 0.62, 0.64, 0.66)
BASE_VECTOR = tuple(0.60 for _ in GROUPS)
RANDOM_TRIALS = 100


def context_for_vector(frame: pd.DataFrame, vector: tuple[float, ...]) -> dict:
    eligible = v34.apply_mode(frame, "global_5of6")
    thresholds = {(symbol, horizon): threshold for (symbol, horizon), threshold in zip(GROUPS, vector)}
    masks = [
        eligible["symbol"].eq(symbol)
        & eligible["horizon_minutes"].eq(horizon)
        & eligible["p_correct"].ge(thresholds[(symbol, horizon)])
        for symbol, horizon in GROUPS
    ]
    keep = masks[0]
    for mask in masks[1:]:
        keep = keep | mask
    candidates = eligible[keep].copy()
    rows = [v40._row_dict(row) for _, row in candidates.iterrows()]
    rows.sort(key=lambda row: (row["event_time"], -row["p_correct"], -row["horizon_minutes"], row["symbol"]))
    by_time: dict[pd.Timestamp, list[dict]] = {}
    for row in rows:
        by_time.setdefault(row["event_time"], []).append(row)
    times = sorted(by_time)
    initials = [by_time[timestamp][0] for timestamp in times]
    return {"initials": initials, "by_time": by_time, "times": times}


def validation_stats(frame: pd.DataFrame, vector: tuple[float, ...], days: int):
    context = context_for_vector(frame, vector)
    stats, _ = v40.evaluate_contexts(context, context, "model", days)
    return stats


def objective(stats: dict) -> tuple:
    feasible = stats["complete_campaigns_per_day"] >= TARGET_PER_DAY
    return (
        0 if feasible else 1,
        stats["failed_campaigns"],
        -stats["complete_campaigns_per_day"],
        -stats["recovery_accuracy"],
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "fit", "model": "v35_lgbm_pooled_rolling_start"}), flush=True)
    validation = v37.predict_window(events, features, "lgbm_pooled", split.train_end, split.train_end, split.validation_end)
    oos = v37.predict_window(events, features, "lgbm_pooled", split.validation_end, split.validation_end, None)

    cache: dict[tuple[float, ...], dict] = {}

    def get_val(vector: tuple[float, ...]) -> dict:
        vector = tuple(float(value) for value in vector)
        if vector not in cache:
            cache[vector] = validation_stats(validation, vector, validation_days)
        return cache[vector]

    vector = BASE_VECTOR
    for pass_index in range(3):
        changed = False
        for group_index, group in enumerate(GROUPS):
            candidates = []
            for option in OPTIONS:
                trial = list(vector)
                trial[group_index] = option
                trial_tuple = tuple(trial)
                candidates.append((objective(get_val(trial_tuple)), trial_tuple))
            chosen_objective, chosen_vector = min(candidates, key=lambda item: item[0])
            if chosen_vector != vector:
                changed = True
                vector = chosen_vector
                print(json.dumps({"status": "coordinate_update", "pass": pass_index + 1, "group": group, "vector": vector, "validation": get_val(vector)}, ensure_ascii=False), flush=True)
        if not changed:
            break

    rng = random.Random(42)
    trial_vectors = [vector]
    trial_vectors.extend(tuple(rng.choice(OPTIONS) for _ in GROUPS) for _ in range(RANDOM_TRIALS))
    # Include one-at-a-time perturbations around both the base and coordinate
    # solution, which tests the local capacity/error frontier explicitly.
    for source in (BASE_VECTOR, vector):
        for group_index in range(len(GROUPS)):
            for option in OPTIONS:
                trial = list(source)
                trial[group_index] = option
                trial_vectors.append(tuple(trial))
    best_vector = min(set(trial_vectors), key=lambda candidate: objective(get_val(candidate)))
    best_validation = get_val(best_vector)
    best_oos_context = context_for_vector(oos, best_vector)
    best_oos, best_routes = v40.evaluate_contexts(best_oos_context, best_oos_context, "model", oos_days, with_routes=True)
    best_name = "v42_group_threshold_vector"
    audit = pd.DataFrame(best_routes)
    audit.insert(0, "policy", best_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v42.csv", index=False, encoding="utf-8-sig")

    rows = [{
        "model": best_name,
        **{f"threshold_{symbol}_{horizon}": threshold for (symbol, horizon), threshold in zip(GROUPS, best_vector)},
        "validation_complete_campaigns_per_day": best_validation["complete_campaigns_per_day"],
        "validation_selected_signals_per_day": best_validation["signals_per_day"],
        "validation_failures": best_validation["failed_campaigns"],
        "validation_recovery_accuracy": best_validation["recovery_accuracy"],
        "validation_recovery_stake_pnl": best_validation["recovery_stake_pnl"],
        "oos_complete_campaigns_per_day": best_oos["complete_campaigns_per_day"],
        "oos_selected_signals_per_day": best_oos["signals_per_day"],
        "oos_failures": best_oos["failed_campaigns"],
        "oos_recovery_accuracy": best_oos["recovery_accuracy"],
        "oos_first_accuracy": best_oos["first_accuracy"],
        "oos_recovery_stake_pnl": best_oos["recovery_stake_pnl"],
    }]
    # Save the comparison frontier so the chosen vector is not a hidden manual
    # selection. It contains every validation-tested vector and its objective.
    frontier_rows = []
    for candidate in sorted(set(trial_vectors)):
        stats = get_val(candidate)
        frontier_rows.append({
            "vector": ",".join(f"{value:.2f}" for value in candidate),
            "objective": str(objective(stats)),
            "complete_campaigns_per_day": stats["complete_campaigns_per_day"],
            "signals_per_day": stats["signals_per_day"],
            "failed_campaigns": stats["failed_campaigns"],
            "recovery_accuracy": stats["recovery_accuracy"],
        })
    frontier = pd.DataFrame(frontier_rows).sort_values(["failed_campaigns", "complete_campaigns_per_day"], ascending=[True, False])
    frontier.to_csv(RESULTS_DIR / "group_threshold_frontier_v42.csv", index=False, encoding="utf-8-sig")
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "group_threshold_feasibility_v42.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "run_metadata_v42.json").write_text(json.dumps({"groups": [f"{symbol}_{horizon}" for symbol, horizon in GROUPS], "options": list(OPTIONS), "random_trials": RANDOM_TRIALS, "selected_vector": list(best_vector), "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "validation": best_validation, "oos": best_oos}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# BTC/ETH × 周期分组阈值 V42",
        "",
        "全局5/6一致性保持不变；只在validation上搜索六个BTC/ETH×10m/30m/60m分组阈值，冻结后检验OOS。搜索包含坐标更新、随机向量和单组扰动，未使用OOS选择。",
        "",
        f"验证冻结阈值向量：{dict(zip((f'{symbol}_{horizon}' for symbol, horizon in GROUPS), best_vector))}",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "总尝试严格为初始1次+最多4次补仓，共5次；逐信号OOS审计保存在signal_audit_selected_v42.csv。",
        "如果OOS仍有全错周期，不能把分组阈值解释为五笔100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V42.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_vector": list(best_vector), "validation_failures": int(best_validation["failed_campaigns"]), "oos_failures": int(best_oos["failed_campaigns"]), "oos_recovery_accuracy": float(best_oos["recovery_accuracy"]), "oos_selected_signals_per_day": float(best_oos["signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
