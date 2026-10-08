#!/usr/bin/env python3
"""V210: opposite-direction, opposite-asset retry candidates on V189.

The frozen V189 route prefers another asset only when its model direction is
the same as the previous executed direction.  V210 tests the complementary
case at a few fixed retry positions: use the other asset only when its model
direction is opposite to the previous direction and its score is within the
same 0.06 margin used by V189.  The initial selector, settlement controller,
one-order-per-slot semantics and five-total-attempt cap are unchanged.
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
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v210"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
RETRY_THRESHOLD = float(v173.v162.RETRY_THRESHOLD)

# Zero-based retry action positions: 0 is total attempt 2, 1 is attempt 3.
ROUTES = {
    "control_v189": {"mode": "none", "positions": frozenset()},
    "opposite_after2": {"mode": "opposite", "positions": frozenset({1, 2, 3})},
    "opposite_after1": {"mode": "opposite", "positions": frozenset({0, 1, 2, 3})},
    "opposite_attempt3": {"mode": "opposite", "positions": frozenset({1})},
    "opposite_attempt4": {"mode": "opposite", "positions": frozenset({2})},
    "opposite_attempt5": {"mode": "opposite", "positions": frozenset({3})},
}


def _choose_opposite(
    prepared: dict,
    time_index: int,
    previous_direction: int,
    previous_symbol: str,
) -> tuple[int, bool]:
    """Choose the best opposite-direction other-asset row with V189 margin."""

    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    base_preds = prepared["base_preds"][lo:hi]
    scores = prepared["scores"][lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    eligible = (
        gate
        & (symbols != previous_symbol)
        & (base_preds == (1 - int(previous_direction)))
        & np.isfinite(scores)
        & (scores >= RETRY_THRESHOLD)
    )
    choices = np.flatnonzero(eligible)
    current_chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    current = current_chooser(
        prepared,
        time_index,
        "current",
        previous_direction,
        previous_symbol,
    )
    if len(choices) == 0:
        return current, False

    alternate_local = int(choices[np.argmax(scores[choices])])
    alternate = lo + alternate_local
    alternate_score = float(scores[alternate_local])
    current_score = (
        float(scores[current - lo]) if lo <= current < hi else float("-inf")
    )
    if alternate_score + RETRY_MARGIN >= current_score:
        return alternate, True
    return current, False


def _simulate(frame: pd.DataFrame, route: dict) -> dict:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    current_chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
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
    opposite_orders = opposite_selected = 0

    for time_index in range(context.n_times):
        used_opposite = False
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            previous_direction = int(attempts[-1]["executed"])
            previous_symbol = str(attempts[-1]["symbol"])
            if (
                route["mode"] == "opposite"
                and action_index in route["positions"]
            ):
                row_index, used_opposite = _choose_opposite(
                    prepared,
                    time_index,
                    previous_direction,
                    previous_symbol,
                )
                opposite_selected += int(used_opposite)
            else:
                row_index = current_chooser(
                    prepared,
                    time_index,
                    retry_actions[action_index],
                    previous_direction,
                    previous_symbol,
                )
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
            opposite_orders += int(used_opposite)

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
        "opposite_orders": int(opposite_orders),
        "opposite_selected": int(opposite_selected),
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()

    inner_rows: list[dict] = []
    for name, route in ROUTES.items():
        stats = _simulate(frames["validation_first_early"], route)
        inner_rows.append({"candidate": name, **_prefix("stats", stats)})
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
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(frames[holdout], ROUTES[selected_name])
        baseline = _simulate(frames[holdout], ROUTES["control_v189"])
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

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v210.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v210.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "opposite_asset_retry_margin": RETRY_MARGIN,
        "retry_threshold": RETRY_THRESHOLD,
        "route_candidates": {
            name: {"mode": route["mode"], "positions": sorted(route["positions"])}
            for name, route in ROUTES.items()
        },
        "selection_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v210.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m 跨资产反向方向补仓探针 V210",
        "",
        "V210冻结V189首单、同向资产切换、分数margin、回退、等待结算、单槽一单和最多5次总尝试；只在预先声明的补仓位置尝试另一资产的反向模型方向。反向候选分数仍须不低于0.54，且不比V189当前候选低超过0.06。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；外层四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        "",
        inner.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整选择与外层结果见 `nested_selection_frontier_v210.csv` 和 `nested_outer_comparison_v210.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V210.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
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
