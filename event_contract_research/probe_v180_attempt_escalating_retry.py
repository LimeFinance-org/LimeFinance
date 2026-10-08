#!/usr/bin/env python3
"""V180: escalating retry confidence on the frozen V167 initial route.

The hypothesis is operational rather than predictive: after each settled
loss, do not accept a weaker candidate than the previous retry.  The initial
V167 selector is frozen, including its capacity fallback and opposite retry
fallback.  Only a small set of monotone, predeclared retry score schedules is
tested.  A missing qualifying candidate means waiting for a later settled
10m slot; it never creates an extra order in the same slot.

Selection uses only the earliest half of validation_first.  The late half,
validation_second, old OOS and recent window are holdouts.  Promotion still
requires >=40 initial signals/day and no increase in five-loss or incomplete
campaigns on every holdout.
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

import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v180"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
OPPOSITE_FALLBACK_MIN = 0.56
SCHEDULES: dict[str, tuple[float, float, float, float]] = {
    "constant_054": (0.54, 0.54, 0.54, 0.54),
    "rising_054_056_058_060": (0.54, 0.56, 0.58, 0.60),
    "rising_054_054_056_058": (0.54, 0.54, 0.56, 0.58),
    "late_054_054_054_058": (0.54, 0.54, 0.54, 0.58),
    "strict_056_056_058_060": (0.56, 0.56, 0.58, 0.60),
}
HOLDOUT_NAMES = (
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (validation, old, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)
    early, late = v92._split_validation(validation_first)
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": validation_second,
        "old_oos": old,
        "recent": recent,
    }


def _choose_retry(
    prepared: dict,
    time_index: int,
    previous_direction: int,
    previous_symbol: str,
    threshold: float,
) -> int:
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    gate = context.gate_mask(v162.MODEL_NAME, v162.GATE)[lo:hi]
    values = scores[lo:hi]
    eligible = gate & np.isfinite(values) & (values >= float(threshold))
    choices = np.flatnonzero(eligible)
    if len(choices):
        return lo + int(choices[np.argmax(values[choices])])

    # Preserve V167's fallback idea: only if no current-direction candidate
    # exists, try the strongest opposite model direction.  The fallback does
    # not get weaker when the schedule escalates.
    fallback_threshold = max(OPPOSITE_FALLBACK_MIN, float(threshold))
    finite = np.flatnonzero(np.isfinite(values))
    if len(finite):
        ordered = finite[np.argsort(values[finite])[::-1]]
        best = int(ordered[0])
        # Match V167 exactly: the globally strongest row must itself be
        # opposite.  Do not replace it with a weaker opposite row.
        if (
            float(values[best]) >= fallback_threshold
            and int(base_preds[lo + best]) != int(previous_direction)
        ):
            return lo + best
    return -1


def _simulate_schedule(
    frame: pd.DataFrame, schedule: tuple[float, float, float, float]
) -> tuple[dict, pd.DataFrame]:
    prepared = v166._prepare_with_fallback(frame)
    context = prepared["context"]
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            threshold = schedule[len(attempts) - 1]
            row_index = _choose_retry(
                prepared,
                time_index,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
                threshold,
            )
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": executed,
                "initial_direction": executed,
                "attempts": [],
            }

        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        label = int(prepared["labels"][row_index])
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": int(prepared["base_preds"][row_index]),
                "executed": executed,
                "label": label,
                "score": float(prepared["scores"][row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            routes.append(v70._route_record(active, bool(correct), True))
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = prepared["days"]
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / max(days, 1)),
        "orders": int(orders),
        "orders_per_day": float(orders / max(days, 1)),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / max(days, 1)),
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
    return stats, pd.DataFrame(routes)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    stats: dict[tuple[str, str], dict] = {}
    audits: dict[tuple[str, str], pd.DataFrame] = {}

    for segment, frame in segments.items():
        baseline, baseline_audit, _ = v167._simulate_candidate(frame)
        stats[(segment, "baseline_v167")] = baseline
        audits[(segment, "baseline_v167")] = baseline_audit
        for name, schedule in SCHEDULES.items():
            candidate, audit = _simulate_schedule(frame, schedule)
            stats[(segment, name)] = candidate
            audits[(segment, name)] = audit

    rows: list[dict] = []
    for segment in segments:
        for name in ("baseline_v167", *SCHEDULES.keys()):
            rows.append({"segment": segment, "schedule": name, **stats[(segment, name)]})
    frontier = pd.DataFrame(rows)
    selection = frontier[
        (frontier["segment"] == "validation_first_early")
        & frontier["schedule"].isin(SCHEDULES.keys())
    ].copy()
    eligible = selection[
        selection["initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else selection
    selected = pool.sort_values(
        ["failed_campaigns", "incomplete_campaigns", "first_accuracy", "initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_schedule = str(selected["schedule"])

    capacity_ok = all(
        stats[(segment, selected_schedule)]["initial_signals_per_day"]
        >= TARGET_INITIAL_PER_DAY
        for segment in HOLDOUT_NAMES
    )
    no_worse = all(
        stats[(segment, selected_schedule)]["failed_campaigns"]
        <= stats[(segment, "baseline_v167")]["failed_campaigns"]
        and stats[(segment, selected_schedule)]["incomplete_campaigns"]
        <= stats[(segment, "baseline_v167")]["incomplete_campaigns"]
        for segment in HOLDOUT_NAMES
    )
    strict_improvement = any(
        stats[(segment, selected_schedule)]["failed_campaigns"]
        < stats[(segment, "baseline_v167")]["failed_campaigns"]
        or stats[(segment, selected_schedule)]["incomplete_campaigns"]
        < stats[(segment, "baseline_v167")]["incomplete_campaigns"]
        for segment in HOLDOUT_NAMES
    )
    guard = bool(capacity_ok and no_worse and strict_improvement)
    promoted = selected_schedule if guard else "baseline_v167"

    frontier["selected_on_nested_early"] = (
        (frontier["segment"] == "validation_first_early")
        & frontier["schedule"].eq(selected_schedule)
    ).astype(int)
    frontier["capacity_ok_holdout"] = int(capacity_ok)
    frontier["no_worse_holdout"] = int(no_worse)
    frontier["strict_improvement_holdout"] = int(strict_improvement)
    frontier["promoted"] = frontier["schedule"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "attempt_escalation_frontier_v180.csv",
        index=False,
        encoding="utf-8-sig",
    )

    for segment in segments:
        audit = audits[(segment, promoted)].copy()
        audit.insert(0, "configuration", promoted)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v180.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        "# 严格10m递增置信度补仓 V180",
        "",
        "V167首单、初始高置信度容量修复、反向回退和五笔状态机冻结；只测试补仓第2至第5笔的最低 p_correct 门槛是否随错误次数递增。没有合格候选时等待后续10m结算槽，不在同一槽加单。",
        f"嵌套选择：`{selected_schedule}`；容量={capacity_ok}；失败/未完成不增加={no_worse}；严格改善={strict_improvement}；外层保护={'PASS' if guard else 'FAIL'}；实际保留=`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选择只看 validation_first 最早半段；其余四个窗口只作留出保护。该实验仍不能把历史审计解释为未来五笔内100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V180.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v180.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "schedules": {key: list(value) for key, value in SCHEDULES.items()},
                "nested_selection": "validation_first_early_only",
                "selected_schedule": selected_schedule,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict_improvement),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "opposite_fallback_min_score": OPPOSITE_FALLBACK_MIN,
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
                "selected_schedule": selected_schedule,
                "capacity_ok_holdout": bool(capacity_ok),
                "no_worse_holdout": bool(no_worse),
                "strict_improvement_holdout": bool(strict_improvement),
                "outer_guard": bool(guard),
                "promoted": promoted,
                "holdout": {
                    segment: {
                        "candidate": stats[(segment, selected_schedule)],
                        "baseline": stats[(segment, "baseline_v167")],
                    }
                    for segment in HOLDOUT_NAMES
                },
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
