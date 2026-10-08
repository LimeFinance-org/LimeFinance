#!/usr/bin/env python3
"""V209: prior finite retry-state actions on the frozen V189 route.

V182 previously audited a finite state-action class on the older V167 route.
V209 does not enlarge that action class.  It replays the same six actions on
the current V189 route (same initial selector, margin-protected cross-asset
retry, fallback and five-total-attempt controller) to check whether the
route change makes ``previous`` or ``initial`` materially useful.

The action at each retry position sees only the current causal candidate
direction, the first executed direction and the immediately previous
executed direction.  No future label, future score, or timestamp-specific
rule is used.
"""

from __future__ import annotations

import itertools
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
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v209"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06

# This is the exact finite action vocabulary used by the earlier V182 probe.
# Keeping the class fixed makes this a route-transfer audit rather than a new
# search over arbitrary state rules.
ACTIONS = (
    "current",
    "previous",
    "flip_previous",
    "initial",
    "flip_initial",
    "flip_current_if_same_previous",
)
POLICIES = tuple(itertools.product(ACTIONS, repeat=MAX_ATTEMPTS - 1))


def _direction(action: str, current: int, initial: int, previous: int) -> int:
    if action == "current":
        return int(current)
    if action == "previous":
        return int(previous)
    if action == "flip_previous":
        return 1 - int(previous)
    if action == "initial":
        return int(initial)
    if action == "flip_initial":
        return 1 - int(initial)
    if action == "flip_current_if_same_previous":
        return 1 - int(current) if int(current) == int(previous) else int(current)
    raise ValueError(action)


def _simulate_prepared(prepared: dict, policy: tuple[str, ...]) -> dict:
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    context = prepared["context"]
    retry_actions = tuple(
        "alternate_margin"
        if index in set(RETRY_CONFIG["positions"])
        else "current"
        for index in range(MAX_ATTEMPTS - 1)
    )

    active: dict | None = None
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
            current = int(prepared["base_preds"][row_index])
            executed = _direction(
                policy[action_index],
                current,
                int(active["initial_direction"]),
                int(attempts[-1]["executed"]),
            )

        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(prepared["scores"][row_index]),
                "initial_base": int(prepared["base_preds"][row_index]),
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
                "executed": int(executed),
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
    }


def _name(policy: tuple[str, ...]) -> str:
    return "/".join(policy)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()
    prepared = {
        name: v173.v166._prepare_with_fallback(frame)
        for name, frame in frames.items()
    }

    inner_rows: list[dict] = []
    for index, policy in enumerate(POLICIES):
        stats = _simulate_prepared(prepared["validation_first_early"], policy)
        inner_rows.append(
            {
                "policy_index": index,
                "policy": _name(policy),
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
            "policy_index",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_policy = tuple(str(selected["policy"]).split("/"))
    selected_name = _name(selected_policy)
    control_policy = ("current",) * (MAX_ATTEMPTS - 1)

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate_prepared(prepared[holdout], selected_policy)
        baseline = _simulate_prepared(prepared[holdout], control_policy)
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
            }
        )
    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(
        outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    no_worse = bool(
        (
            outer["candidate_failed_campaigns"]
            <= outer["baseline_v189_failed_campaigns"]
        ).all()
        and (
            outer["candidate_incomplete_campaigns"]
            <= outer["baseline_v189_incomplete_campaigns"]
        ).all()
    )
    strict = bool(
        (
            outer["candidate_failed_campaigns"]
            < outer["baseline_v189_failed_campaigns"]
        ).any()
        or (
            outer["candidate_incomplete_campaigns"]
            < outer["baseline_v189_incomplete_campaigns"]
        ).any()
    )
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())

    inner["selected_on_early_validation"] = inner["policy"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(
        RESULTS_DIR / "nested_selection_frontier_v209.csv",
        index=False,
        encoding="utf-8-sig",
    )
    outer.to_csv(
        RESULTS_DIR / "nested_outer_comparison_v209.csv",
        index=False,
        encoding="utf-8-sig",
    )

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "action_vocabulary": list(ACTIONS),
        "policy_count": len(POLICIES),
        "selection_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_policy": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v209.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )

    top = inner[
        inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].sort_values(
        ["stats_failed_campaigns", "stats_first_accuracy", "policy_index"],
        ascending=[True, False, True],
    ).head(12)
    report = [
        "# 严格10m V189有限状态补仓动作探针 V209",
        "",
        "V209把V182已声明的六种状态动作原样迁移到V189路线；首单、跨资产margin、回退、等待结算、单槽一单和最多5次总尝试冻结。动作只读取当前候选、首单方向和上一笔已结算方向。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；外层四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        "",
        "容量合格内层策略中按失败数排序的前12条：",
        "",
        top.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整1296策略前沿见 `nested_selection_frontier_v209.csv`；留出比较见 `nested_outer_comparison_v209.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V209.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": selected_name,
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
