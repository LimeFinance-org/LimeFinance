#!/usr/bin/env python3
"""V132: short causal delay after a losing attempt.

The V93 initial candidate and current-direction retry are frozen.  After a
wrong attempt, a predeclared schedule may skip one or two future 10m slots
before looking for the next eligible retry.  This tests whether immediate
serial errors are caused by short-horizon autocorrelation.  It does not use
the recent window for selection and keeps at most five total attempts.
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

import sequential_10m_direction_aware_retry_v130 as v130  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v132"
TARGET_INITIAL_PER_DAY = v130.TARGET_INITIAL_PER_DAY
RETRY_THRESHOLD = 0.54
MAX_ATTEMPTS = 5

# Values are the number of subsequent 10m slots skipped after attempts 1--4
# lose.  The list is declared before the independent audits are inspected.
DELAY_SCHEDULES = {
    "none": (0, 0, 0, 0),
    "one_after_first": (1, 0, 0, 0),
    "one_after_first_two": (1, 1, 0, 0),
    "one_after_every_loss": (1, 1, 1, 1),
    "two_after_first": (2, 0, 0, 0),
    "two_after_first_two": (2, 2, 0, 0),
    "two_after_every_loss": (2, 2, 2, 2),
    "one_two_after_first_two": (1, 2, 0, 0),
    "one_every_other": (1, 0, 1, 0),
}


def _prepare(frame: pd.DataFrame) -> dict:
    return v130._prepare(frame, RETRY_THRESHOLD)


def _simulate(prepared: dict, delays: tuple[int, int, int, int], with_routes: bool = False):
    context = prepared["context"]
    active: dict | None = None
    delay_remaining = 0
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = skipped = 0

    for time_index in range(context.n_times):
        if active is not None and delay_remaining > 0:
            delay_remaining -= 1
            skipped += 1
            continue
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
        else:
            row_index = v130._best_row(prepared, time_index, None)
        if row_index < 0:
            continue

        base_direction = int(prepared["base_preds"][row_index])
        executed = base_direction
        score = float(prepared["scores"][row_index])
        p_up = float(prepared["p_up"][row_index])
        label = int(prepared["labels"][row_index])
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
                routes.append(v130.v70._route_record(active, success, True))
            complete += 1
            successes += int(success)
            failures += int(not success)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if success else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            if not correct:
                delay_remaining = int(delays[min(attempt_index, len(delays) - 1)])
            else:
                delay_remaining = 0
            active = None
        else:
            # Keep the campaign active, but do not submit the next top-up
            # until the declared number of future 10m slots has passed.
            delay_remaining = int(delays[min(attempt_index, len(delays) - 1)])

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v130.v70._route_record(active, None, False))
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
        "delay_skipped_slots": int(skipped),
    }
    return stats, pd.DataFrame(routes) if with_routes else pd.DataFrame()


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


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
    validation, old_oos, recent = v130._load_frames()
    validation_first, validation_second = v130._split_validation(validation)
    rows: list[dict] = []
    for name, delays in DELAY_SCHEDULES.items():
        first, _ = _simulate(_prepare(validation_first), delays)
        second, _ = _simulate(_prepare(validation_second), delays)
        full, _ = _simulate(_prepare(validation), delays)
        old, _ = _simulate(_prepare(old_oos), delays)
        recent_stats, _ = _simulate(_prepare(recent), delays)
        rows.append(
            {
                "schedule": name,
                "delays_after_attempts_1_to_4": ",".join(str(value) for value in delays),
                **_prefix("validation_first", first),
                **_prefix("validation_second", second),
                **_prefix("validation_full", full),
                **_prefix("old_oos", old),
                **_prefix("recent", recent_stats),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["schedule"].eq("none")].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
    )
    promoted = chosen if guard else baseline
    delays = DELAY_SCHEDULES[str(promoted["schedule"])]
    old_audit = _simulate(_prepare(old_oos), delays, True)[1]
    recent_audit = _simulate(_prepare(recent), delays, True)[1]
    old_audit.insert(0, "policy", f"v132_{promoted['schedule']}")
    recent_audit.insert(0, "policy", f"v132_{promoted['schedule']}")
    old_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_old_oos_v132.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_recent_v132.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier["schedule"].eq(chosen["schedule"]).astype(int)
    frontier["promoted"] = frontier["schedule"].eq(promoted["schedule"]).astype(int)
    frontier.to_csv(RESULTS_DIR / "retry_delay_frontier_v132.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m补仓短延迟探针 V132",
        "",
        "V132冻结V93初始规则、当前模型方向、同向门控、补仓门槛和最多5笔状态机；首笔错误后只测试预先声明的1--2个10m槽位等待方案。",
        "选择只使用validation前后两段；旧OOS和最新窗口只作保护。",
        "",
        f"validation选择：`{chosen['schedule']}`；独立保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted['schedule']}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿见 `retry_delay_frontier_v132.csv`；逐战役审计见 `signal_audit_promoted_old_oos_v132.csv` 和 `signal_audit_promoted_recent_v132.csv`。",
        "",
        "延迟若降低失败但使初始战役容量跌破40/天，或旧OOS/近期窗口恶化，则不替换V93。",
    ]
    (RESULTS_DIR / "REPORT_V132.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v132.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_policy": v130.POLICY,
                "retry_threshold": RETRY_THRESHOLD,
                "delay_schedules": {name: list(values) for name, values in DELAY_SCHEDULES.items()},
                "validation_selected_schedule": str(chosen["schedule"]),
                "independent_guard": guard,
                "promoted_schedule": str(promoted["schedule"]),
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
                "validation_selected_schedule": str(chosen["schedule"]),
                "independent_guard": guard,
                "promoted_schedule": str(promoted["schedule"]),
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
