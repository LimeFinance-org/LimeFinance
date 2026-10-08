#!/usr/bin/env python3
"""V226: small score-conditioned retry-direction frontier on V189.

The failure audit shows that some five-loss campaigns keep the same model
direction while the realized labels move the other way.  V226 tests a narrow
causal response: after a settled loss, flip the current candidate direction
only when its current p_correct score is below one of four fixed caps.  The
candidate class contains the all-retry schedule, one-position schedules and
the already-declared same-previous negative control.  No future label or
failure timestamp is read.

The V189 initial selector, any_after2/margin=0.06 asset chooser, one-order per
slot rule, settlement wait and five-total-attempt controller are frozen.
Selection is made on validation_first's earliest sub-segment only; four later
windows are holdouts.  This is deliberately a small frontier, not a search
over arbitrary per-timestamp rules.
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


RESULTS_DIR = MODULE_DIR / "results_v226"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
CAPS = (0.56, 0.58, 0.60, 0.62)


def _cap_action(cap: float) -> str:
    return f"flip_if_score_lt_{cap:.2f}"


def _name(policy: tuple[str, ...]) -> str:
    return "/".join(policy)


def _policy_class() -> tuple[tuple[str, ...], ...]:
    control = ("current",) * 4
    policies: list[tuple[str, ...]] = [control]
    for cap in CAPS:
        action = _cap_action(cap)
        policies.append((action,) * 4)
        for position in range(4):
            value = list(control)
            value[position] = action
            policies.append(tuple(value))
    # A fixed negative control that uses the previous executed direction only
    # when the current candidate repeats it.
    for position in range(4):
        value = list(control)
        value[position] = "flip_same_previous"
        policies.append(tuple(value))
    return tuple(dict.fromkeys(policies))


POLICIES = _policy_class()


def _direction(
    action: str,
    current: int,
    initial: int,
    previous: int,
    score: float,
) -> int:
    if action == "current":
        return int(current)
    if action == "flip_same_previous":
        return 1 - int(current) if int(current) == int(previous) else int(current)
    if action.startswith("flip_if_score_lt_"):
        cap = float(action.rsplit("_", 1)[-1])
        return 1 - int(current) if float(score) < cap else int(current)
    raise ValueError(action)


def _simulate_prepared(prepared: dict, policy: tuple[str, ...]) -> dict:
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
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
            position = len(attempts) - 1
            previous = attempts[-1]
            row_index = chooser(
                prepared,
                time_index,
                retry_actions[position],
                int(previous["executed"]),
                str(previous["symbol"]),
            )
            if row_index < 0:
                continue
            current = int(prepared["base_preds"][row_index])
            executed = _direction(
                policy[position],
                current,
                int(active["initial_direction"]),
                int(previous["executed"]),
                float(prepared["scores"][row_index]),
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

    days = max(int(prepared["days"]), 1)
    return {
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
    selected_name = str(selected["policy"])
    selected_policy = tuple(selected_name.split("/"))
    control_policy = ("current",) * 4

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
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all())
    no_worse = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (outer["candidate_incomplete_campaigns"] <= outer["baseline_v189_incomplete_campaigns"]).all()
    )
    strict = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (outer["candidate_incomplete_campaigns"] < outer["baseline_v189_incomplete_campaigns"]).any()
    )
    zero_five_loss = bool(outer["candidate_failed_campaigns"].eq(0).all())
    guard = bool(capacity_ok and no_worse and strict)
    promote = bool(guard and zero_five_loss)

    inner["selected_on_early_validation"] = inner["policy"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v226.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v226.csv", index=False, encoding="utf-8-sig")

    top = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].sort_values(
        ["stats_failed_campaigns", "stats_first_accuracy", "policy_index"],
        ascending=[True, False, True],
    ).head(12)
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "caps": list(CAPS),
        "policy_count": len(POLICIES),
        "selection_segment": "validation_first_early",
        "selection_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_policy": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v226.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m低分补仓反向前沿 V226",
        "",
        "V226冻结V189首单、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只在补仓当前候选分数低于固定cap时反向。候选为全补仓位、单个补仓位及一个同前笔方向反向的负控制。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五笔全错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        "容量合格内层前12条：",
        "",
        top.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_early_frontier_v226.csv`；外层比较见 `nested_outer_comparison_v226.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V226.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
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
