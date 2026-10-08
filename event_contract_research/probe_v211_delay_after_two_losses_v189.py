#!/usr/bin/env python3
"""V211: one-slot delay after a second or later loss on V189.

V132 tested delays on the older V93 route.  V211 transfers only a tiny
predeclared delay family to the current V189 route: the V189 cross-asset
chooser is frozen, and a campaign may skip one future 10m slot after the
second, third or fourth wrong attempt.  The delay is applied only after a
loss and never creates a second order in a slot.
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

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v211"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06

# Entries correspond to the completed attempts 1--4.  All non-control
# schedules wait only after at least two losses, so the first retry remains
# immediate and the signal-capacity effect is kept small and predeclared.
SCHEDULES = {
    "control_v189": (0, 0, 0, 0),
    "delay_after_second": (0, 1, 0, 0),
    "delay_after_third": (0, 0, 1, 0),
    "delay_after_fourth": (0, 0, 0, 1),
    "delay_after_second_third": (0, 1, 1, 0),
    "delay_after_third_fourth": (0, 0, 1, 1),
}


def _simulate(frame: pd.DataFrame, delays: tuple[int, ...]) -> dict:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    retry_actions = tuple(
        "alternate_margin"
        if index in set(RETRY_CONFIG["positions"])
        else "current"
        for index in range(MAX_ATTEMPTS - 1)
    )
    active: dict | None = None
    delay_remaining = 0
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
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            row_index = chooser(
                prepared,
                time_index,
                retry_actions[action_index],
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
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
                "p_up": float(prepared["p_up"][row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1

        if correct or len(attempts) >= MAX_ATTEMPTS:
            complete += 1
            successes += int(correct)
            failures += int(not correct)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None
            delay_remaining = 0
        else:
            delay_remaining = int(delays[min(attempt_index, len(delays) - 1)])

    if active is not None and active["attempts"]:
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = prepared["days"]
    return {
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
        "delay_skipped_slots": int(skipped),
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()

    inner_rows: list[dict] = []
    for schedule, delays in SCHEDULES.items():
        stats = _simulate(frames["validation_first_early"], delays)
        inner_rows.append(
            {
                "schedule": schedule,
                "delays_after_attempts_1_to_4": ",".join(map(str, delays)),
                **_prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_name = str(selected["schedule"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(frames[holdout], SCHEDULES[selected_name])
        baseline = _simulate(frames[holdout], SCHEDULES["control_v189"])
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
            }
        )
    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all())
    no_worse = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (outer["candidate_incomplete_campaigns"] <= outer["baseline_v189_incomplete_campaigns"]).all()
    )
    strict = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (outer["candidate_incomplete_campaigns"] < outer["baseline_v189_incomplete_campaigns"]).any()
    )
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())

    inner["selected_on_early_validation"] = inner["schedule"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v211.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v211.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "schedules": {name: list(delays) for name, delays in SCHEDULES.items()},
        "selection_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_schedule": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v211.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m V189两次失败后等待探针 V211",
        "",
        "V211冻结V189首单、跨资产补仓路线、分数margin、回退和最多5次总尝试；仅在已经连续错至少2次后，按预先声明的序列跳过1个10m槽位。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；外层四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        "",
        inner.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整选择与外层结果见 `nested_selection_frontier_v211.csv` 和 `nested_outer_comparison_v211.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V211.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_schedule": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189",
                "outer": outer.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
