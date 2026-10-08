#!/usr/bin/env python3
"""V187: nested score-conditioned retry-direction policies.

V167's initial selector, fallback and candidate route are frozen.  After a
settled loss, each of the four retry positions chooses from a fixed action
set: keep the current model direction, flip only when it matches the previous
direction, or flip when the current candidate score is below one of four
predeclared caps.  The 6^4 policy family is selected on the earliest quarter
of validation_first and audited on four chronological holdouts.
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

import probe_v182_retry_state_policy as v182  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v187"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
ACTIONS = (
    "current",
    "flip_same_previous",
    "flip_if_score_lt_0.56",
    "flip_if_score_lt_0.58",
    "flip_if_score_lt_0.60",
    "flip_if_score_lt_0.62",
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


def _name(policy: tuple[str, ...]) -> str:
    return "/".join(policy)


def _execute_direction(
    action: str, current: int, previous: int, score: float
) -> int:
    if action == "current":
        return int(current)
    if action == "flip_same_previous":
        return 1 - int(current) if int(current) == int(previous) else int(current)
    cap = float(action.rsplit("_", 1)[-1])
    return 1 - int(current) if float(score) < cap else int(current)


def _simulate_prepared(
    prepared: dict, policy: tuple[str, ...], with_routes: bool = False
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
            executed = _execute_direction(
                policy[attempt_index - 1],
                current,
                int(previous["executed"]),
                float(prepared["scores"][row_index]),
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
                routes.append(v182.v70._route_record(active, bool(correct), True))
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
            routes.append(v182.v70._route_record(active, None, False))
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


def _stats(prefix: str, values: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in values.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    prepared = {
        name: v167.v166._prepare_with_fallback(frame)
        for name, frame in segments.items()
    }
    baseline_policy = ("current",) * (MAX_ATTEMPTS - 1)
    baseline = {
        name: _simulate_prepared(prepared[name], baseline_policy)[0]
        for name in SEGMENT_NAMES
    }

    rows: list[dict] = []
    for index, policy in enumerate(POLICIES, start=1):
        row = {"policy": _name(policy)}
        for segment in SEGMENT_NAMES:
            row.update(
                _stats(
                    segment,
                    _simulate_prepared(prepared[segment], policy)[0],
                )
            )
        row["nested_capacity_ok"] = int(
            row["validation_first_early_initial_signals_per_day"]
            >= TARGET_INITIAL_PER_DAY
        )
        row["holdout_capacity_ok"] = int(
            all(
                row[f"{segment}_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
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
    chosen = pool.sort_values(
        [
            "validation_first_early_failed_campaigns",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
            "validation_first_early_recovery_stake_pnl",
        ],
        ascending=[True, False, False, False],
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
        RESULTS_DIR / "score_conditioned_retry_frontier_v187.csv",
        index=False,
        encoding="utf-8-sig",
    )

    comparison_rows = []
    for label, policy in (
        ("baseline_v167", baseline_policy),
        ("selected_v187", selected_policy),
    ):
        row = {"configuration": label}
        for segment in SEGMENT_NAMES:
            row.update(
                _stats(
                    segment,
                    _simulate_prepared(prepared[segment], policy)[0],
                )
            )
        comparison_rows.append(row)
    comparison = pd.DataFrame(comparison_rows)
    comparison.to_csv(
        RESULTS_DIR / "comparison_v187.csv", index=False, encoding="utf-8-sig"
    )

    for segment in SEGMENT_NAMES:
        _, audit = _simulate_prepared(
            prepared[segment], selected_policy, with_routes=True
        )
        audit.insert(0, "policy", _name(selected_policy))
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v187.csv",
            index=False,
            encoding="utf-8-sig",
        )

    top = frontier[frontier["nested_capacity_ok"].eq(1)].sort_values(
        ["validation_first_early_failed_campaigns", "validation_first_early_first_accuracy"],
        ascending=[True, False],
    ).head(12)
    report = [
        "# 严格10m置信度条件翻转补仓探针 V187",
        "",
        "V167首单、首单回退、当前方向候选和反向回退全部冻结；只在上一笔结算亏损后，按当前候选分数使用预先声明的翻转条件。候选族为6^4=1296条策略，只在validation_first_early选择。",
        f"嵌套选择：`{_name(selected_policy)}`；留出容量：`{bool(chosen['holdout_capacity_ok'])}`；失败/未完成不增加：`{bool(chosen['holdout_no_worse'])}`；严格改善：`{bool(chosen['holdout_strict_improvement'])}`。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "嵌套验证段容量合格策略中按最少失败排序的前12条：",
        "",
        top.to_markdown(index=False, floatfmt=".4f"),
        "",
        "最早验证段的局部失败改善不能替代旧OOS和近期窗口保护；该探针未通过时不改变V167。",
    ]
    (RESULTS_DIR / "REPORT_V187.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    metadata = {
        "horizon_minutes": 10,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "actions": list(ACTIONS),
        "policy_count": len(POLICIES),
        "nested_selection_segment": "validation_first_early",
        "selected_policy": _name(selected_policy),
        "holdout_capacity_ok": bool(chosen["holdout_capacity_ok"]),
        "holdout_no_worse": bool(chosen["holdout_no_worse"]),
        "holdout_strict_improvement": bool(chosen["holdout_strict_improvement"]),
        "outer_guard": guard,
        "promoted_policy": promoted,
    }
    (RESULTS_DIR / "run_metadata_v187.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"status": "PASS", **metadata}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
