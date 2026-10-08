#!/usr/bin/env python3
"""V40: broaden only the causal retry candidate pool after a loss.

The V35 rolling-start/global-5-of-6 policy has good capacity, but several
five-attempt failures keep the same direction across all attempts. V36 tested
direction rules while keeping the same strict pool, so an opposite candidate
was often unavailable. V40 keeps the initial signal conservative and tests
broader pools only for later attempts.

The next candidate is selected only from predictions and the already-settled
previous outcome. The route remains strict: one initial attempt plus at most
four topups, five total attempts.
"""

from __future__ import annotations

import json
import sys
import warnings
from bisect import bisect_left
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v40"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
INITIAL_MODE = "global_5of6"
INITIAL_THRESHOLDS = (0.58, 0.59, 0.60, 0.61)
RETRY_MODES = ("global_5of6", "global_4of6", "symbol_2of3", "none")
RETRY_THRESHOLDS = (0.50, 0.54, 0.56, 0.58, 0.60, 0.62)
RULES = (
    "model",
    "follow_prev_prediction",
    "flip_prev_prediction",
    "follow_prev_actual",
    "flip_prev_actual",
    "alternate_from_first",
)


def select_pool(frame: pd.DataFrame, mode: str, threshold: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    eligible = v34.apply_mode(frame, mode)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def _row_dict(row: pd.Series) -> dict:
    return {
        "event_time": row["event_time"],
        "symbol": str(row["symbol"]),
        "horizon_minutes": int(row["horizon_minutes"]),
        "p_up": float(row["p_up"]),
        "p_correct": float(row["p_correct"]),
        "predicted_label": int(row["predicted_label"]),
        "direction": str(row["direction"]),
        "label": int(row["label"]),
        "future_return": float(row["future_return"]),
        "model_name": str(row.get("model_name", "")),
    }


def build_context(frame: pd.DataFrame, mode: str, threshold: float) -> dict:
    """Build one pool once; the 576-combination scan reuses these objects."""
    _, candidates = select_pool(frame, mode, threshold)
    rows = [_row_dict(row) for _, row in candidates.iterrows()]
    rows.sort(key=lambda row: (row["event_time"], -row["p_correct"], -row["horizon_minutes"], row["symbol"]))
    by_time: dict[pd.Timestamp, list[dict]] = {}
    for row in rows:
        by_time.setdefault(row["event_time"], []).append(row)
    times = sorted(by_time)
    initials = [group[0] for timestamp in times for group in [by_time[timestamp]]]
    return {"initials": initials, "by_time": by_time, "times": times}


def _choose_candidate(group: list[dict], rule: str, previous_prediction: int, previous_actual: int, first_prediction: int, retry_index: int) -> dict:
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
    if desired is not None:
        for candidate in group:
            if candidate["predicted_label"] == int(desired):
                return candidate
    return group[0]


def _mixed_stakes(attempts: list[dict]) -> tuple[list[float], float]:
    cumulative_loss = 0.0
    stakes = []
    for index, attempt in enumerate(attempts):
        odds = float(base.ODDS[int(attempt["horizon_minutes"])])
        stake = 1.0 if index == 0 else (cumulative_loss + 1.0) / odds
        stakes.append(stake)
        cumulative_loss += stake
    return stakes, cumulative_loss


def _route(initial: dict, retry_context: dict, rule: str) -> dict:
    attempts: list[dict] = []
    current = initial
    first_prediction = int(initial["predicted_label"])
    previous_prediction = first_prediction
    previous_actual = first_prediction
    by_time = retry_context["by_time"]
    times = retry_context["times"]
    for attempt_index in range(MAX_ATTEMPTS):
        attempts.append(current)
        actual = int(current["label"])
        prediction = int(current["predicted_label"])
        if attempt_index == MAX_ATTEMPTS - 1:
            break
        next_time = current["event_time"] + pd.Timedelta(minutes=int(current["horizon_minutes"]))
        next_position = bisect_left(times, next_time)
        if next_position >= len(times):
            break
        previous_prediction = prediction
        previous_actual = actual
        current = _choose_candidate(
            by_time[times[next_position]],
            rule,
            previous_prediction,
            previous_actual,
            first_prediction,
            attempt_index,
        )
    stakes, worst_exposure = _mixed_stakes(attempts)
    correct_indexes = [i for i, attempt in enumerate(attempts) if attempt["predicted_label"] == attempt["label"]]
    success = bool(correct_indexes)
    complete = len(attempts) == MAX_ATTEMPTS
    attempts_used = correct_indexes[0] + 1 if success else len(attempts)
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
        "attempts_used": attempts_used,
        "topups_used": attempts_used - 1,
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


def route_stats_fast(routes: list[dict], days: int) -> dict:
    if not routes:
        return {
            "selected_signals": 0,
            "signals_per_day": 0.0,
            "complete_campaigns": 0,
            "complete_campaigns_per_day": 0.0,
            "failed_campaigns": 0,
            "recovery_accuracy": float("nan"),
            "first_accuracy": float("nan"),
            "recovery_stake_pnl": 0.0,
        }
    complete = [route for route in routes if route["route_complete"] == 1]
    failures = sum(int(route["campaign_loss_after_5_total_attempts"]) for route in complete)
    return {
        "selected_signals": len(routes),
        "signals_per_day": len(routes) / max(days, 1),
        "complete_campaigns": len(complete),
        "complete_campaigns_per_day": len(complete) / max(days, 1),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "first_accuracy": sum(route["first_correct"] for route in complete) / max(len(complete), 1),
        "recovery_stake_pnl": sum(float(route["recovery_stake_campaign_pnl"]) for route in complete),
    }


def evaluate_contexts(initial_context: dict, retry_context: dict, rule: str, days: int, with_routes: bool = False) -> tuple[dict, list[dict]]:
    routes = [_route(initial, retry_context, rule) for initial in initial_context["initials"]]
    stats = {
        **route_stats_fast(routes, days),
    }
    return stats, routes if with_routes else []


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_complete_campaigns_per_day", "validation_failures", "validation_recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        [
            "validation_failures",
            "validation_complete_campaigns_per_day",
            "validation_recovery_accuracy",
            "validation_recovery_stake_pnl",
        ],
        ascending=[True, False, False, False],
    ).iloc[0]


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

    # Cache every gate/threshold context once. The previous implementation
    # rebuilt grouped DataFrames inside every policy, which made the search
    # needlessly slow without changing its causal logic.
    validation_initial_contexts = {
        threshold: build_context(validation, INITIAL_MODE, threshold)
        for threshold in INITIAL_THRESHOLDS
    }
    oos_initial_contexts = {
        threshold: build_context(oos, INITIAL_MODE, threshold)
        for threshold in INITIAL_THRESHOLDS
    }
    validation_retry_contexts = {
        (mode, threshold): build_context(validation, mode, threshold)
        for mode in RETRY_MODES
        for threshold in RETRY_THRESHOLDS
    }
    oos_retry_contexts = {
        (mode, threshold): build_context(oos, mode, threshold)
        for mode in RETRY_MODES
        for threshold in RETRY_THRESHOLDS
    }

    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for initial_threshold in INITIAL_THRESHOLDS:
        for retry_mode in RETRY_MODES:
            for retry_threshold in RETRY_THRESHOLDS:
                for rule in RULES:
                    val_stats, _ = evaluate_contexts(
                        validation_initial_contexts[initial_threshold],
                        validation_retry_contexts[(retry_mode, retry_threshold)],
                        rule,
                        validation_days,
                    )
                    oos_stats, _ = evaluate_contexts(
                        oos_initial_contexts[initial_threshold],
                        oos_retry_contexts[(retry_mode, retry_threshold)],
                        rule,
                        oos_days,
                    )
                    name = f"v40_init{initial_threshold:.2f}_{retry_mode}_p{retry_threshold:.2f}_{rule}"
                    row = {
                        "model": name,
                        "initial_mode": INITIAL_MODE,
                        "initial_threshold": initial_threshold,
                        "retry_mode": retry_mode,
                        "retry_threshold": retry_threshold,
                        "route_rule": rule,
                        "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                        "validation_selected_signals_per_day": val_stats["signals_per_day"],
                        "validation_failures": val_stats["failed_campaigns"],
                        "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                        "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                        "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                        "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                        "oos_failures": oos_stats["failed_campaigns"],
                        "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                        "oos_first_accuracy": oos_stats["first_accuracy"],
                        "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                    }
                    rows.append(row)
                    policies[name] = {
                        "initial_mode": INITIAL_MODE,
                        "initial_threshold": initial_threshold,
                        "retry_mode": retry_mode,
                        "retry_threshold": retry_threshold,
                        "route_rule": rule,
                        "selection_set": "validation only",
                        "max_total_attempts": MAX_ATTEMPTS,
                        "max_topups": MAX_ATTEMPTS - 1,
                        "validation": val_stats,
                        "oos": oos_stats,
                    }

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos_routes = evaluate_contexts(
        oos_initial_contexts[float(chosen["initial_threshold"])],
        oos_retry_contexts[(str(chosen["retry_mode"]), float(chosen["retry_threshold"]))],
        str(chosen["route_rule"]),
        oos_days,
        with_routes=True,
    )
    selected_oos_routes = pd.DataFrame(selected_oos_routes)
    selected_oos_routes.insert(0, "policy", chosen_name)
    selected_oos_routes.to_csv(RESULTS_DIR / "signal_audit_selected_v40.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "retry_pool_feasibility_v40.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v40.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v40.json").write_text(
        json.dumps(
            {
                "rolling_start_every_minutes": 10,
                "initial_mode": INITIAL_MODE,
                "initial_thresholds": list(INITIAL_THRESHOLDS),
                "retry_modes": list(RETRY_MODES),
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "rules": list(RULES),
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation only",
                "selected_policy": chosen_name,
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
        "# 严格首笔 + 扩大补仓候选池 V40",
        "",
        "首笔信号使用全局5/6一致性；只有上一笔结算为错误后，下一笔才允许使用更宽的全局4/6、单币种2/3或无门控候选池。规则和阈值只在validation选择并冻结。",
        "",
        "总尝试严格为初始1次+最多4次补仓，共5次；OOS逐信号审计保存在signal_audit_selected_v40.csv。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "如果OOS仍存在全错周期，不能将该策略解释为五笔100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V40.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_failures": int(chosen["validation_failures"]),
        "oos_failures": int(chosen["oos_failures"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
        "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]),
        "results_dir": str(RESULTS_DIR),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
