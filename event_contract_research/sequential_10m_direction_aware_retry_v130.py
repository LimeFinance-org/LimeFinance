#!/usr/bin/env python3
"""V130: direction-aware retry candidate selection.

V93's initial signal, causal model, same-direction gate, symbol/time
thresholds, and five-total-attempt state machine are frozen.  This probe only
changes how a retry candidate is selected when a route asks for a same or
opposite direction: the candidate is selected from rows whose model direction
already matches the requested target direction.  This avoids the ambiguity in
older flip routes that selected the highest-confidence candidate first and
then flipped its execution direction.

Only a small, predeclared route family and four retry thresholds are tested.
Selection uses both chronological validation halves; old OOS and the recent
extension are independent guards.  A candidate is never promoted merely for
improving the short recent window.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v130"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)

# Each action is evaluated only after the previous attempt was wrong.
# `current` keeps the original V93 behavior.  The target_* actions first
# restrict the retry pool to the requested model direction, then choose the
# highest p_correct row in that pool.  The 12 routes were declared before any
# old-OOS/recent result was inspected.
ACTIONS = (
    "current",
    "opposite_previous",
    "opposite_initial",
    "same_previous",
    "same_initial",
)
ROUTES = (
    ("current", "current", "current", "current"),
    ("opposite_previous", "opposite_previous", "opposite_previous", "opposite_previous"),
    ("opposite_initial", "opposite_initial", "opposite_initial", "opposite_initial"),
    ("current", "opposite_previous", "current", "opposite_previous"),
    ("current", "opposite_previous", "opposite_previous", "opposite_previous"),
    ("current", "opposite_initial", "current", "opposite_initial"),
    ("current", "opposite_initial", "opposite_initial", "opposite_initial"),
    ("current", "same_previous", "current", "same_previous"),
    ("current", "same_initial", "current", "same_initial"),
    ("opposite_previous", "current", "opposite_previous", "current"),
    ("opposite_initial", "current", "opposite_initial", "current"),
    ("current", "current", "opposite_initial", "opposite_initial"),
)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    return validation, old_oos, _load_recent()


def _split_validation(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    return v92._split_validation(frame)


def _prepare(frame: pd.DataFrame, retry_threshold: float) -> dict:
    prepared = v92._prepare(frame, POLICY)
    context = prepared["context"]
    score = prepared["scores"]
    base_pred = prepared["base_preds"]
    gate = context.gate_mask(MODEL_NAME, GATE)
    eligible = gate & np.isfinite(score) & (score >= float(retry_threshold))
    prepared["retry_eligible"] = eligible
    prepared["retry_threshold"] = float(retry_threshold)
    return prepared


def _best_row(prepared: dict, time_index: int, target_direction: int | None) -> int:
    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    eligible = prepared["retry_eligible"][lo:hi].copy()
    if target_direction is not None:
        eligible &= prepared["base_preds"][lo:hi].eq(int(target_direction)) if isinstance(prepared["base_preds"], pd.Series) else (prepared["base_preds"][lo:hi] == int(target_direction))
    relative = np.flatnonzero(eligible)
    if len(relative) == 0:
        return -1
    scores = prepared["scores"][lo:hi]
    return lo + int(relative[np.argmax(scores[relative])])


def _target_for_action(action: str, current: int, initial: int, previous: int) -> int | None:
    if action == "current":
        return None
    if action == "opposite_previous":
        return 1 - int(previous)
    if action == "opposite_initial":
        return 1 - int(initial)
    if action == "same_previous":
        return int(previous)
    if action == "same_initial":
        return int(initial)
    raise ValueError(action)


def _simulate(
    prepared: dict,
    route: tuple[str, str, str, str],
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            executed = int(prepared["base_preds"][row_index]) if row_index >= 0 else 0
            action = "initial"
        else:
            attempts = active["attempts"]
            action = route[len(attempts) - 1]
            current_row = _best_row(prepared, time_index, None)
            current_direction = int(prepared["base_preds"][current_row]) if current_row >= 0 else int(attempts[-1]["executed"])
            target = _target_for_action(
                action,
                current_direction,
                int(active["initial_direction"]),
                int(attempts[-1]["executed"]),
            )
            row_index = _best_row(prepared, time_index, target)
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])

        if row_index < 0:
            continue
        score = float(prepared["scores"][row_index])
        p_up = float(prepared["p_up"][row_index])
        label = int(prepared["labels"][row_index])
        base_direction = int(prepared["base_preds"][row_index])
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": score,
                "initial_base": base_direction,
                "initial_direction": executed,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": base_direction,
                "executed": executed,
                "label": label,
                "score": score,
                "p_up": p_up,
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            success = bool(correct)
            if with_routes:
                routes.append(v70._route_record(active, success, True))
            complete += 1
            successes += int(success)
            failures += int(not success)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if success else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / max(prepared["days"], 1)),
        "orders": int(orders),
        "orders_per_day": float(orders / max(prepared["days"], 1)),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / max(prepared["days"], 1)),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
    }
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame()


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _policy_name(route: tuple[str, ...]) -> str:
    return "/".join(route)


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent = _load_frames()
    validation_first, validation_second = _split_validation(validation)
    rows: list[dict] = []
    route_by_name = {_policy_name(route): route for route in ROUTES}
    for retry_threshold in RETRY_THRESHOLDS:
        for route in ROUTES:
            name = _policy_name(route)
            first, _ = _simulate(_prepare(validation_first, retry_threshold), route)
            second, _ = _simulate(_prepare(validation_second, retry_threshold), route)
            full, _ = _simulate(_prepare(validation, retry_threshold), route)
            old, _ = _simulate(_prepare(old_oos, retry_threshold), route)
            recent_stats, _ = _simulate(_prepare(recent, retry_threshold), route)
            rows.append(
                {
                    "retry_threshold": float(retry_threshold),
                    "route": name,
                    **_prefix("validation_first", first),
                    **_prefix("validation_second", second),
                    **_prefix("validation_full", full),
                    **_prefix("old_oos", old),
                    **_prefix("recent", recent_stats),
                }
            )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    chosen_route = route_by_name[str(chosen["route"])]
    baseline = frontier[
        frontier["retry_threshold"].eq(0.54) & frontier["route"].eq(_policy_name(ROUTES[0]))
    ].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
    )
    promoted = chosen if guard else baseline
    old_audit = _simulate(_prepare(old_oos, float(promoted["retry_threshold"])), route_by_name[str(promoted["route"])], True)[1]
    recent_audit = _simulate(_prepare(recent, float(promoted["retry_threshold"])), route_by_name[str(promoted["route"])], True)[1]
    old_audit.insert(0, "policy", f"v130_{promoted['route']}")
    recent_audit.insert(0, "policy", f"v130_{promoted['route']}")
    old_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_old_oos_v130.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_recent_v130.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["route"].eq(chosen["route"])
    ).astype(int)
    frontier["promoted"] = (
        frontier["retry_threshold"].eq(promoted["retry_threshold"])
        & frontier["route"].eq(promoted["route"])
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "direction_aware_retry_frontier_v130.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m方向感知补仓候选选择 V130",
        "",
        "V130冻结V93初始规则、因果模型、BTC/ETH同向门控和最多5笔状态机；仅改变补仓候选的方向筛选顺序。反向/同向动作先筛选模型方向，再在目标方向中选最高p_correct候选。",
        "选择只使用validation前后两段；旧OOS和最新独立窗口用于容量与失败保护。",
        "",
        f"validation选择：retry=`{float(chosen['retry_threshold']):.2f}`，route=`{chosen['route']}`；独立保护：`{'PASS' if guard else 'FAIL'}`；实际保留retry=`{float(promoted['retry_threshold']):.2f}`，route=`{promoted['route']}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿见 `direction_aware_retry_frontier_v130.csv`；逐战役审计见 `signal_audit_promoted_old_oos_v130.csv` 和 `signal_audit_promoted_recent_v130.csv`。",
        "",
        "如果方向感知路线没有同时通过历史与最新窗口保护，则回退V93 current/current/current/current基线，不把局部反向收益当成泛化能力。",
    ]
    (RESULTS_DIR / "REPORT_V130.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v130.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_policy": POLICY,
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "routes": [list(route) for route in ROUTES],
                "validation_selected_retry_threshold": float(chosen["retry_threshold"]),
                "validation_selected_route": str(chosen["route"]),
                "independent_guard": guard,
                "promoted_retry_threshold": float(promoted["retry_threshold"]),
                "promoted_route": str(promoted["route"]),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "validation_selected_retry_threshold": float(chosen["retry_threshold"]),
                "validation_selected_route": str(chosen["route"]),
                "independent_guard": guard,
                "promoted_retry_threshold": float(promoted["retry_threshold"]),
                "promoted_route": str(promoted["route"]),
                "old_oos_failed_campaigns": int(promoted["old_oos_failed_campaigns"]),
                "old_oos_initial_signals_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "recent_failed_campaigns": int(promoted["recent_failed_campaigns"]),
                "recent_initial_signals_per_day": float(promoted["recent_initial_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
