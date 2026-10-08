#!/usr/bin/env python3
"""V135: causal attempt-specific base-direction rate flip.

V93's candidate selection, model probabilities, same-direction gate, UTC
threshold schedule, and single-thread five-attempt controller remain frozen.
This probe changes only execution direction after a loss: for one predeclared
attempt number, flip the current model direction when the *base model* has
been wrong more often than right in the last N already-observed attempts of
that same ordinal position.

The state is updated only after an order's label is known.  It records whether
the unmodified model direction was correct, so the rule does not contaminate
its own state with the optional flip.  Segment evaluation carries the causal
history across validation/OOS boundaries while resetting any active campaign
at a boundary, matching the independent-window audit convention.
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


RESULTS_DIR = MODULE_DIR / "results_v135"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# Attempt ordinals are zero-based: 1 means the second order, 2 the third,
# etc.  The small family is declared before any validation/OOS result is read.
# The 0.50 boundary asks only whether the recent base direction is below
# random; no target is tuned after seeing a holdout.
MIN_OBSERVATIONS = 12
VARIANTS = (
    {"name": "baseline_current", "attempt_index": None, "window": None, "threshold": None},
    *(
        {
            "name": f"flip_attempt_{attempt_index + 2}_w{window}_lt50",
            "attempt_index": attempt_index,
            "window": window,
            "threshold": 0.50,
        }
        for attempt_index in range(1, MAX_ATTEMPTS)
        for window in (24, 48)
    ),
)


def _clone_history(history: list[list[int]] | None) -> list[list[int]]:
    if history is None:
        return [[] for _ in range(MAX_ATTEMPTS)]
    if len(history) != MAX_ATTEMPTS:
        raise ValueError("attempt history must have five ordinal buckets")
    return [list(values) for values in history]


def _simulate(
    prepared: dict,
    variant: dict,
    *,
    history: list[list[int]] | None = None,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame, list[list[int]]]:
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    labels = prepared["labels"]
    p_up = prepared["p_up"]
    initial_candidates = prepared["initial_candidates"]
    retry_candidates = prepared["retry_candidates"]
    state = _clone_history(history)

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
        current_base = int(base_preds[row_index])
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(scores[row_index]),
                "initial_base": current_base,
                "initial_direction": current_base,
                "attempts": [],
            }

        attempts = active["attempts"]
        attempt_index = len(attempts)
        execute_flip = False
        if (
            variant["attempt_index"] is not None
            and attempt_index == int(variant["attempt_index"])
        ):
            prior = state[attempt_index][-int(variant["window"]):]
            if len(prior) >= MIN_OBSERVATIONS and float(np.mean(prior)) < float(variant["threshold"]):
                execute_flip = True
        executed = 1 - current_base if execute_flip else current_base

        label = int(labels[row_index])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(v70.base.ODDS[10])
        base_correct = int(current_base == label)
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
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
        state[attempt_index].append(base_correct)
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
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame(), state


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


def _run_variant(
    variant: dict,
    validation: pd.DataFrame,
    old_oos: pd.DataFrame,
    recent: pd.DataFrame,
) -> tuple[dict, dict[str, pd.DataFrame]]:
    validation_first, validation_second = v92._split_validation(validation)
    prepared_first = _prepare(validation_first)
    prepared_second = _prepare(validation_second)
    prepared_validation = _prepare(validation)
    prepared_old = _prepare(old_oos)
    prepared_recent = _prepare(recent)

    first, audit_first, state = _simulate(prepared_first, variant, with_routes=True)
    second, audit_second, state = _simulate(
        prepared_second, variant, history=state, with_routes=True
    )
    full, _, _ = _simulate(prepared_validation, variant, with_routes=False)

    # Old and recent audits are independent segments but carry only the
    # already-observed state history, not an unfinished campaign.
    old, audit_old, state = _simulate(prepared_old, variant, history=state, with_routes=True)
    recent_stats, audit_recent, _ = _simulate(
        prepared_recent, variant, history=state, with_routes=True
    )
    return (
        {
            "variant": variant["name"],
            "attempt_index": variant["attempt_index"],
            "window": variant["window"],
            "threshold": variant["threshold"],
            "variant_order": VARIANTS.index(variant),
            **_prefix("validation_first", first),
            **_prefix("validation_second", second),
            **_prefix("validation_full", full),
            **_prefix("old_oos", old),
            **_prefix("recent", recent_stats),
        },
        {
            "validation_first": audit_first,
            "validation_second": audit_second,
            "old_oos": audit_old,
            "recent": audit_recent,
        },
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)

    rows: list[dict] = []
    audits: dict[str, dict[str, pd.DataFrame]] = {}
    for variant in VARIANTS:
        row, variant_audits = _run_variant(variant, validation, old_oos, recent)
        rows.append(row)
        audits[variant["name"]] = variant_audits
        print(
            json.dumps(
                {
                    "variant": variant["name"],
                    "old_per_day": row["old_oos_initial_signals_per_day"],
                    "old_failures": row["old_oos_failed_campaigns"],
                    "recent_per_day": row["recent_initial_signals_per_day"],
                    "recent_failures": row["recent_failed_campaigns"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["variant"].eq("baseline_current")].iloc[0]
    guard = (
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
    frontier.to_csv(RESULTS_DIR / "attempt_rate_flip_frontier_v135.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[promoted][set_name].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v135.csv", index=False, encoding="utf-8-sig")

    promoted_row = frontier[frontier["variant"].eq(promoted)].iloc[0]
    report = [
        "# 严格10m补仓序号基础命中率条件反转 V135",
        "",
        "V135冻结V93的候选、门控、时段门槛和5笔状态机；只在某个补仓序号上，用此前已结算的同序号基础模型方向命中率判断是否反转当前方向。状态不使用当前订单标签，信号数量不因该规则变化。",
        "",
        f"validation选择：`{chosen['variant']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`attempt_rate_flip_frontier_v135.csv`；逐战役审计：`signal_audit_old_oos_v135.csv`、`signal_audit_recent_v135.csv`。",
        "",
        "该探针只有在两段容量不低于40/天、旧OOS和最新窗口五连错均不增加且至少一个窗口严格减少时才替换V93；否则保留V93。回测不能保证未来五笔内100%。",
    ]
    (RESULTS_DIR / "REPORT_V135.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v135.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "min_observations": MIN_OBSERVATIONS,
                "variants": list(VARIANTS),
                "selected_on_validation": str(chosen["variant"]),
                "passed_holdout_guard": bool(guard),
                "promoted": promoted,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected": str(chosen["variant"]),
                "guard_pass": bool(guard),
                "promoted": promoted,
                "old_failures": int(promoted_row["old_oos_failed_campaigns"]),
                "recent_failures": int(promoted_row["recent_failed_campaigns"]),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
