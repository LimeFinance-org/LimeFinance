#!/usr/bin/env python3
"""V233: settled-direction state actions on the frozen V189 route.

V233 keeps V189's initial selector, post-two-loss cross-asset route and score
margin.  It tests only the executed direction after a settled loss.  The
action can follow or reverse the previous executed direction, use the initial
direction, or use the current model direction; each action is applied on one
predeclared retry-position scope.  The state is known only after settlement,
so no current/future label is used.

This is intentionally a small replication of the earlier state-policy idea
on the newer V189 controller.  The control is included and later windows are
held out from selection.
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


RESULTS_DIR = MODULE_DIR / "results_v233"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")

ACTIONS = ("current", "previous", "flip_previous", "initial", "flip_initial", "flip_current_if_same_previous")
SCOPES = {
    "first_retry": (0,),
    "after_second_loss": (1, 2, 3),
    "all_retries": (0, 1, 2, 3),
}


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v173.v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }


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


def _simulate(
    frame: pd.DataFrame,
    action: str,
    positions: tuple[int, ...],
) -> tuple[dict, pd.DataFrame]:
    prepared = v173.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    chooser = v189._chooser(RETRY_CONFIG, RETRY_MARGIN)
    position_set = set(int(item) for item in positions)
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = max_topups = incomplete = direction_overrides = 0
    v173.v167.LAST_RETRY_FALLBACK_TIMES = set()

    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            if row_index < 0:
                continue
            executed = int(prepared["base_preds"][row_index])
        else:
            attempts = active["attempts"]
            action_index = len(attempts) - 1
            route_action = (
                "alternate_margin"
                if action_index in set(RETRY_CONFIG["positions"])
                else "current"
            )
            row_index = chooser(
                prepared,
                time_index,
                route_action,
                int(attempts[-1]["executed"]),
                str(attempts[-1]["symbol"]),
            )
            if row_index < 0:
                continue
            current = int(prepared["base_preds"][row_index])
            executed = current
            if action_index in position_set:
                executed = _direction(
                    action,
                    current,
                    int(active["initial_direction"]),
                    int(attempts[-1]["executed"]),
                )
                direction_overrides += int(executed != current)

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
                "p_up": float(prepared["p_up"][row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            routes.append(v173.v70._route_record(active, bool(correct), True))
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
        routes.append(v173.v70._route_record(active, None, False))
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
        "direction_overrides": int(direction_overrides),
    }
    return stats, pd.DataFrame(routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    candidates = [("control_v189", "current", ())] + [
        (
            f"{action}_{scope}",
            action,
            tuple(positions),
        )
        for scope, positions in SCOPES.items()
        for action in ACTIONS
        if not (action == "current" and scope != "first_retry")
    ]

    inner_rows: list[dict] = []
    for name, action, positions in candidates:
        stats, _ = _simulate(frames["validation_first_early"], action, positions)
        inner_rows.append(
            {
                "candidate": name,
                "action": action,
                "positions": "/".join(str(int(item) + 2) for item in positions) or "none",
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
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_action = str(selected["action"])
    selected_positions = tuple(
        int(item) - 2 for item in str(selected["positions"]).split("/") if item and item != "none"
    )

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        candidate_stats, audit = _simulate(frames[holdout], selected_action, selected_positions)
        baseline_stats, _ = _simulate(frames[holdout], "current", ())
        audits[holdout] = audit
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate_stats),
                **_prefix("baseline_v189", baseline_stats),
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

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v233.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v233.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v233.csv",
            index=False,
            encoding="utf-8-sig",
        )

    metadata = {
        "actions": list(ACTIONS),
        "scopes": {name: list(values) for name, values in SCOPES.items()},
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_action": selected_action,
        "selected_positions": list(selected_positions),
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v233.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m结算后方向状态探针 V233",
        "",
        "V233冻结V189首单、any_after2/margin=0.06资产切换、单槽一单、等待结算和最多5次总尝试；只有上一笔已经结算错误后，才按预先声明的状态动作（当前、跟随上一笔、反向上一笔、初始方向等）改变执行方向。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_selection_frontier_v233.csv`；外层逐战役比较见 `nested_outer_comparison_v233.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V233.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "selected_action": selected_action,
                "selected_positions": list(selected_positions),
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
