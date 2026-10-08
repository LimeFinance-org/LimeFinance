#!/usr/bin/env python3
"""V182: nested low-complexity retry-direction state policies on V167.

V167's initial selector and opposite fallback are frozen.  This probe only
changes the executed direction after a settled loss.  The action set is
declared before evaluation and uses only the current candidate direction,
the first/previous executed direction, and the immediately previous result.

The full four-action product is evaluated on a nested chronological split:
the earliest quarter of validation_first chooses one policy; the later
validation half, validation_second, old OOS and recent are holdouts.  A
candidate is promoted only if every holdout keeps at least 40 initial
campaigns/day, never increases five-loss or incomplete campaigns, and has a
strict five-loss improvement somewhere.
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

import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v182"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5

# Fixed before any holdout is inspected.  The conditional action is the only
# slightly adaptive member: it flips only when the model has not changed
# direction from the previous executed order.
ACTIONS = (
    "current",
    "previous",
    "flip_previous",
    "initial",
    "flip_initial",
    "flip_current_if_same_previous",
)
POLICIES = tuple(itertools.product(ACTIONS, repeat=MAX_ATTEMPTS - 1))
SEGMENT_NAMES = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
HOLDOUT_NAMES = SEGMENT_NAMES[1:]


def _direction(
    action: str,
    current: int,
    initial: int,
    previous: int,
) -> int:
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


def _simulate_prepared(
    prepared: dict,
    policy: tuple[str, str, str, str],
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
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            previous = active["attempts"][-1]
            row_index = v167._choose_with_opposite_fallback(
                prepared,
                time_index,
                "current",
                int(previous["executed"]),
                str(previous["symbol"]),
            )
            if row_index < 0:
                continue
            current = int(prepared["base_preds"][row_index])
            attempt_index = len(active["attempts"])
            executed = _direction(
                policy[attempt_index - 1],
                current,
                int(active["initial_direction"]),
                int(previous["executed"]),
            )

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
                "executed": int(executed),
                "label": label,
                "score": float(prepared["scores"][row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1

        if correct or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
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
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    days = max(int(prepared["days"]), 1)
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / days),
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


def _simulate(
    frame: pd.DataFrame,
    policy: tuple[str, str, str, str],
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    """Convenience wrapper; the frontier reuses prepared contexts."""
    return _simulate_prepared(
        v167.v166._prepare_with_fallback(frame), policy, with_routes
    )


def _load_segments() -> dict[str, pd.DataFrame]:
    base = v167._load_segments()
    early, late = v92._split_validation(base["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": base["validation_second"],
        "old_oos": base["old_oos"],
        "recent": base["recent"],
    }


def _name(policy: tuple[str, str, str, str]) -> str:
    return "/".join(policy)


def _stats_row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    baseline_policy = ("current",) * (MAX_ATTEMPTS - 1)
    prepared_segments = {
        name: v167.v166._prepare_with_fallback(frame)
        for name, frame in segments.items()
    }

    baseline: dict[str, dict] = {}
    for name in segments:
        baseline[name], _ = _simulate_prepared(
            prepared_segments[name], baseline_policy
        )

    rows: list[dict] = []
    for index, policy in enumerate(POLICIES, start=1):
        row = {"policy": _name(policy)}
        for segment in segments:
            stats, _ = _simulate_prepared(prepared_segments[segment], policy)
            row.update(_stats_row(segment, stats))
        row["nested_capacity_ok"] = int(
            row["validation_first_early_initial_signals_per_day"]
            >= TARGET_INITIAL_PER_DAY
        )
        row["holdout_capacity_ok"] = int(
            all(
                row[f"{segment}_initial_signals_per_day"]
                >= TARGET_INITIAL_PER_DAY
                for segment in HOLDOUT_NAMES
            )
        )
        row["holdout_no_worse"] = int(
            all(
                row[f"{segment}_failed_campaigns"]
                <= baseline[segment]["failed_campaigns"]
                and row[f"{segment}_incomplete_campaigns"]
                <= baseline[segment]["incomplete_campaigns"]
                for segment in HOLDOUT_NAMES
            )
        )
        row["holdout_strict_improvement"] = int(
            any(
                row[f"{segment}_failed_campaigns"]
                < baseline[segment]["failed_campaigns"]
                for segment in HOLDOUT_NAMES
            )
        )
        rows.append(row)
        if index % 256 == 0:
            print(json.dumps({"status": "scan", "policies": index}), flush=True)

    frontier = pd.DataFrame(rows)
    eligible = frontier[frontier["nested_capacity_ok"].eq(1)].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["nested_failures"] = pool["validation_first_early_failed_campaigns"]
    pool["nested_sum_failures"] = pool["validation_first_early_failed_campaigns"]
    chosen = pool.sort_values(
        [
            "nested_failures",
            "nested_sum_failures",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_policy = tuple(str(chosen["policy"]).split("/"))
    guard = bool(
        chosen["holdout_capacity_ok"]
        and chosen["holdout_no_worse"]
        and chosen["holdout_strict_improvement"]
    )
    promoted = _name(selected_policy) if guard else _name(baseline_policy)
    frontier["selected_on_nested_early"] = frontier["policy"].eq(
        _name(selected_policy)
    ).astype(int)
    frontier["promoted"] = frontier["policy"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "retry_state_policy_frontier_v182.csv",
        index=False,
        encoding="utf-8-sig",
    )

    selected_audits: dict[str, pd.DataFrame] = {}
    for segment in segments:
        _, audit = _simulate_prepared(
            prepared_segments[segment], selected_policy, with_routes=True
        )
        audit.insert(0, "policy", _name(selected_policy))
        selected_audits[segment] = audit
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v182.csv",
            index=False,
            encoding="utf-8-sig",
        )

    compare = []
    for label, policy in (("baseline_v167", baseline_policy), ("selected_v182", selected_policy)):
        row = {"configuration": label}
        for segment in segments:
            stats, _ = _simulate_prepared(prepared_segments[segment], policy)
            row.update(_stats_row(segment, stats))
        compare.append(row)
    comparison = pd.DataFrame(compare)
    comparison.to_csv(
        RESULTS_DIR / "comparison_v182.csv", index=False, encoding="utf-8-sig"
    )

    top = frontier[
        frontier["nested_capacity_ok"].eq(1)
    ].sort_values(
        ["validation_first_early_failed_campaigns", "validation_first_early_first_accuracy"],
        ascending=[True, False],
    ).head(12)
    report = [
        "# 严格10m补仓方向状态策略 V182",
        "",
        "V167首单、V166高置信度首单回退、V167反向补仓回退和单线程状态机全部冻结；只扫描预先声明的四笔补仓方向动作组合。",
        f"嵌套选择：`{_name(selected_policy)}`；留出容量：`{bool(chosen['holdout_capacity_ok'])}`；失败/未完成不增加：`{bool(chosen['holdout_no_worse'])}`；严格改善：`{bool(chosen['holdout_strict_improvement'])}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "嵌套验证段容量合格策略中，按最少失败排序的前12条：",
        "",
        top.to_markdown(index=False, floatfmt=".4f"),
        "",
        "策略集合只使用已结算状态和当前候选方向；结果仍是历史审计，不能宣称未来五笔内100%。",
    ]
    (RESULTS_DIR / "REPORT_V182.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v182.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "actions": list(ACTIONS),
                "policy_count": len(POLICIES),
                "nested_selection_segment": "validation_first_early",
                "selected_policy": _name(selected_policy),
                "outer_guard": guard,
                "promoted_policy": promoted,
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
                "selected_policy": _name(selected_policy),
                "outer_guard": guard,
                "promoted_policy": promoted,
                "policy_count": len(POLICIES),
                "comparison": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
