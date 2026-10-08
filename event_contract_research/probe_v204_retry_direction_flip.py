#!/usr/bin/env python3
"""V204: small, causal retry-direction-flip route audit.

The V189 failures are persistent same-direction campaigns: all five selected
rows can keep the same model direction while the realized labels stay
opposite.  V204 tests only whether a generic reversal after settled losses
helps.  The V189 initial selector, asset-switch margin, fallback, settlement
ordering and five-total-attempt controller remain frozen.  A fixed tiny route
set decides at which retry attempt the executed direction is inverted; route
selection uses only the earliest validation sub-segment.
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


RESULTS_DIR = MODULE_DIR / "results_v204"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = v201.HOLDOUTS

# Zero-based retry action positions: 0 is total attempt 2, 1 is attempt 3,
# etc.  The route names are intentionally explicit to make the hypothesis
# auditable rather than silently searching individual timestamps.
ROUTES = {
    "control_no_flip": frozenset(),
    "flip_attempt_2": frozenset({0}),
    "flip_attempt_3": frozenset({1}),
    "flip_attempt_4": frozenset({2}),
    "flip_attempt_5": frozenset({3}),
    "flip_attempt_3_onward": frozenset({1, 2, 3}),
}


def _simulate(frame: pd.DataFrame, flip_positions: frozenset[int]) -> dict:
    """Replay V189 and invert only the declared retry action positions."""
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    route = tuple(
        "alternate_margin" if index in set(RETRY_CONFIG["positions"]) else "current"
        for index in range(MAX_ATTEMPTS - 1)
    )
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = 0
    alternate_orders = 0

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            action = route[action_index]
            row_index = chooser(
                prepared,
                time_index,
                action,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
            if action_index in flip_positions:
                executed = 1 - executed
            if action.startswith("alternate"):
                alternate_orders += int(
                    str(context.symbols[row_index]) != str(attempts[-1]["symbol"])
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
        "alternate_orders": int(alternate_orders),
    }


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()

    inner_rows: list[dict] = []
    for name, positions in ROUTES.items():
        stats = _simulate(frames["validation_first_early"], positions)
        inner_rows.append({"candidate": name, **_prefix("stats", stats)})
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(frames[holdout], ROUTES[selected_name])
        baseline = _simulate(frames[holdout], ROUTES["control_no_flip"])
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
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v204.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v204.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "direction_flip": "only at the selected fixed retry positions",
        "route_candidates": {name: sorted(positions) for name, positions in ROUTES.items()},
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
    (RESULTS_DIR / "run_metadata_v204.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m 补仓反向执行探针 V204",
        "",
        "V204冻结V189首单、资产切换margin、回退、等待结算和最多5次总尝试，只在预先声明的补仓位置反向执行；候选路由只用validation_first_early选择。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"外层四段容量≥40/天：`{'PASS' if capacity_ok else 'FAIL'}`；外层五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        inner.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整选择与外层结果见 `nested_selection_frontier_v204.csv` 和 `nested_outer_comparison_v204.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V204.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
