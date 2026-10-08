#!/usr/bin/env python3
"""V139: causal symbol/base-direction rate flip for the initial order.

The V93 candidate, gate, score thresholds, UTC schedule, retry candidate, and
five-attempt controller are frozen.  Only the executed direction of the
initial order may be reversed when the lagged base-model hit rate for the same
asset and same base direction is below 50% with enough prior observations.

The history tracks the unmodified model direction and is updated after each
settled order.  The current label is therefore excluded from its own rate.
This is deliberately a three-variant probe; it does not alter signal count or
the maximum number of orders.
"""

from __future__ import annotations

import json
import sys
import warnings
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v139"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
MIN_OBSERVATIONS = 12
FLIP_THRESHOLD = 0.50
VARIANTS = (
    {"name": "baseline_current", "window": None},
    {"name": "flip_initial_symdir_w48_lt50", "window": 48},
    {"name": "flip_initial_symdir_w96_lt50", "window": 96},
)


def _clone_state(state: dict[tuple[str, int], list[int]] | None) -> dict[tuple[str, int], list[int]]:
    if state is None:
        return defaultdict(list)
    return defaultdict(list, {key: list(values) for key, values in state.items()})


def _simulate(
    prepared: dict,
    variant: dict,
    *,
    state: dict[tuple[str, int], list[int]] | None = None,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame, dict[tuple[str, int], list[int]]]:
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    labels = prepared["labels"]
    p_up = prepared["p_up"]
    initial_candidates = prepared["initial_candidates"]
    retry_candidates = prepared["retry_candidates"]
    history = _clone_state(state)

    active: dict | None = None
    routes: list[dict] = []
    orders = complete_count = successes = failures = 0
    first_correct_total = attempts_total = 0
    recovery_stake_pnl = 0.0
    max_attempts = max_topups = incomplete_count = 0

    for time_index in range(context.n_times):
        row_index = retry_candidates[time_index] if active is not None else initial_candidates[time_index]
        if row_index < 0:
            continue
        row_index = int(row_index)
        current_base = int(prepared["base_preds"][row_index])
        current_symbol = str(context.symbols[row_index])
        attempts = active["attempts"] if active is not None else []
        attempt_index = len(attempts)
        execute_flip = False
        if attempt_index == 0 and variant["window"] is not None:
            prior = history[(current_symbol, current_base)]
            if len(prior) >= MIN_OBSERVATIONS:
                recent = prior[-int(variant["window"]):]
                if len(recent) >= MIN_OBSERVATIONS and float(np.mean(recent)) < FLIP_THRESHOLD:
                    execute_flip = True
        executed = 1 - current_base if execute_flip else current_base

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": current_symbol,
                "initial_score": float(scores[row_index]),
                "initial_base": current_base,
                "initial_direction": executed,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        label = int(labels[row_index])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(v70.base.ODDS[10])
        base_correct = int(current_base == label)
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": current_symbol,
                "base": current_base,
                "executed": executed,
                "label": label,
                "score": float(scores[row_index]),
                "p_up": float(p_up[row_index]),
                "stake": float(stake),
                "correct": correct,
                "base_correct": base_correct,
                "state_flip": int(execute_flip),
            }
        )
        history[(current_symbol, current_base)].append(base_correct)
        orders += 1

        if correct or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
                routes.append(v70._route_record(active, bool(correct), True))
            complete_count += 1
            successes += int(bool(correct))
            failures += int(not bool(correct))
            first_correct_total += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            recovery_stake_pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete_count += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    stats = {
        "initial_signals": int(complete_count + incomplete_count),
        "initial_signals_per_day": float((complete_count + incomplete_count) / prepared["days"]),
        "orders": int(orders),
        "orders_per_day": float(orders / prepared["days"]),
        "complete_campaigns": int(complete_count),
        "complete_campaigns_per_day": float(complete_count / prepared["days"]),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete_count, 1)),
        "first_accuracy": float(first_correct_total / complete_count) if complete_count else np.nan,
        "average_attempts": float(attempts_total / complete_count) if complete_count else np.nan,
        "recovery_stake_pnl": float(recovery_stake_pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete_count),
        "cooldown_skipped_slots": 0,
    }
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame(), history


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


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
            "validation_full_recovery_stake_pnl",
            "variant_order",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]


def _run_variant(variant: dict, validation: pd.DataFrame, old_oos: pd.DataFrame, recent: pd.DataFrame):
    validation_first, validation_second = v92._split_validation(validation)
    first, audit_first, state = _simulate(_prepare(validation_first), variant, with_routes=True)
    second, audit_second, state = _simulate(_prepare(validation_second), variant, state=state, with_routes=True)
    full, _, _ = _simulate(_prepare(validation), variant)
    old, audit_old, state = _simulate(_prepare(old_oos), variant, state=state, with_routes=True)
    recent_stats, audit_recent, _ = _simulate(_prepare(recent), variant, state=state, with_routes=True)
    row = {
        "variant": variant["name"],
        "window": variant["window"],
        "flip_threshold": FLIP_THRESHOLD,
        "min_observations": MIN_OBSERVATIONS,
        "variant_order": VARIANTS.index(variant),
        **_prefix("validation_first", first),
        **_prefix("validation_second", second),
        **_prefix("validation_full", full),
        **_prefix("old_oos", old),
        **_prefix("recent", recent_stats),
    }
    return row, {
        "validation_first": audit_first,
        "validation_second": audit_second,
        "old_oos": audit_old,
        "recent": audit_recent,
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    rows: list[dict] = []
    audits: dict[str, dict[str, pd.DataFrame]] = {}
    for variant in VARIANTS:
        row, variant_audits = _run_variant(variant, validation, old_oos, recent)
        rows.append(row)
        audits[variant["name"]] = variant_audits
        print(json.dumps({"variant": variant["name"], "old_per_day": row["old_oos_initial_signals_per_day"], "old_failures": row["old_oos_failed_campaigns"], "recent_per_day": row["recent_initial_signals_per_day"], "recent_failures": row["recent_failed_campaigns"]}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["variant"].eq("baseline_current")].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
        and (
            int(chosen["old_oos_failed_campaigns"]) < int(baseline["old_oos_failed_campaigns"])
            or int(chosen["recent_failed_campaigns"]) < int(baseline["recent_failed_campaigns"])
        )
    )
    promoted = str(chosen["variant"]) if guard else "baseline_current"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].eq(promoted).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "initial_symdir_flip_frontier_v139.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[promoted][set_name].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v139.csv", index=False, encoding="utf-8-sig")

    promoted_row = frontier[frontier["variant"].eq(promoted)].iloc[0]
    report = [
        "# 严格10m首单资产×基础方向命中率条件反转 V139",
        "",
        "V139冻结V93候选和全部信号门槛，只在首单执行前用此前已结算的同资产、同基础方向命中率决定是否反转首单；补仓仍沿用当前模型方向，最多5笔。",
        "",
        f"验证选择：`{chosen['variant']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "窗口为48/96个同类历史订单，最低12个观测，反转边界固定为命中率<50%；当前订单标签在决策后才加入状态。",
        "",
        "完整前沿：`initial_symdir_flip_frontier_v139.csv`；逐战役审计：`signal_audit_old_oos_v139.csv`、`signal_audit_recent_v139.csv`。",
        "",
        "只有两段容量均不低于40/天、旧OOS和最新窗口五连错均不增加且至少一个窗口严格减少时才替换V93；否则保留V93。",
    ]
    (RESULTS_DIR / "REPORT_V139.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v139.json").write_text(json.dumps({"policy": POLICY, "flip_threshold": FLIP_THRESHOLD, "min_observations": MIN_OBSERVATIONS, "variants": list(VARIANTS), "selected_on_validation": str(chosen["variant"]), "passed_holdout_guard": guard, "promoted": promoted}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": str(chosen["variant"]), "guard_pass": guard, "promoted": promoted, "old_failures": int(promoted_row["old_oos_failed_campaigns"]), "recent_failures": int(promoted_row["recent_failed_campaigns"])}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
