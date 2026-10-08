#!/usr/bin/env python3
"""V97: score-conditioned causal retry actions for the frozen V93 route.

V96 showed that unconditional retry flips can help one short regime while
hurting the older OOS period.  V97 only flips a retry when the current model
direction is still aligned with a known prior executed direction and the
current p_correct exceeds a predeclared confidence cutoff.  The cutoff is
shared by all attempts within one candidate rule and is selected only on the
historical validation halves.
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

import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import optimize_v3 as v3  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v97"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
ODDS = float(v3.base.ODDS[10])

SCORE_CUTOFFS = (0.56, 0.58, 0.60, 0.62, 0.64, 0.66)
ACTION_KINDS = ("current", "same_initial", "same_previous")

POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _direction(kind: str, current: int, initial: int, previous: int, score: float, cutoff: float) -> int:
    if kind == "current":
        return int(current)
    if kind == "same_initial":
        return 1 - int(current) if int(current) == int(initial) and score >= cutoff else int(current)
    if kind == "same_previous":
        return 1 - int(current) if int(current) == int(previous) and score >= cutoff else int(current)
    raise ValueError(kind)


def _simulate(prepared: dict, action_policy: tuple[str, str, str, str], cutoff: float, with_routes: bool = False):
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    labels = prepared["labels"]
    p_up = prepared["p_up"]
    initial_candidates = prepared["initial_candidates"]
    retry_candidates = prepared["retry_candidates"]

    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    complete_count = 0
    successes = 0
    failures = 0
    first_correct_total = 0
    attempts_total = 0
    pnl = 0.0
    max_attempts = 0
    max_topups = 0
    incomplete_count = 0

    for t in range(context.n_times):
        row_index = retry_candidates[t] if active is not None else initial_candidates[t]
        if row_index < 0:
            continue
        current_base = int(base_preds[row_index])
        if active is None:
            active = {
                "initial_time": context.times[t],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": float(scores[row_index]),
                "initial_base": current_base,
                "initial_direction": current_base,
                "attempts": [],
            }

        attempts = active["attempts"]
        attempt_index = len(attempts)
        if attempt_index == 0:
            executed = current_base
        else:
            executed = _direction(
                action_policy[attempt_index - 1],
                current_base,
                int(active["initial_direction"]),
                int(attempts[-1]["executed"]),
                float(scores[row_index]),
                cutoff,
            )
        label = int(labels[row_index])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / ODDS
        correct = int(executed == label)
        attempts.append(
            {
                "time": context.times[t],
                "symbol": str(context.symbols[row_index]),
                "base": current_base,
                "executed": int(executed),
                "label": label,
                "score": float(scores[row_index]),
                "p_up": float(p_up[row_index]),
                "stake": float(stake),
                "correct": correct,
            }
        )
        orders += 1
        if correct or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
                routes.append(v70._route_record(active, bool(correct), True))
            complete_count += 1
            successes += int(bool(correct))
            failures += int(not bool(correct))
            first_correct_total += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete_count += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    audit = pd.DataFrame(routes) if with_routes else pd.DataFrame()
    stats = {
        "initial_signals": int(complete_count + incomplete_count),
        "initial_signals_per_day": float((complete_count + incomplete_count) / prepared["days"]),
        "orders": int(orders),
        "orders_per_day": float(orders / prepared["days"]),
        "complete_campaigns": int(complete_count),
        "complete_campaigns_per_day": float(complete_count / prepared["days"]),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete_count, 1)),
        "first_accuracy": float(first_correct_total / complete_count) if complete_count else np.nan,
        "average_attempts": float(attempts_total / complete_count) if complete_count else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete_count),
    }
    return stats, audit


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _selection_key(row: dict) -> tuple:
    return (
        int(max(row["validation_first_failed_campaigns"], row["validation_second_failed_campaigns"])),
        int(row["validation_first_failed_campaigns"] + row["validation_second_failed_campaigns"]),
        -float(row["validation_full_first_accuracy"]),
        -float(row["validation_full_initial_signals_per_day"]),
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    validation_first, validation_second = _split(validation)
    recent = _load_recent()
    prepared = {
        "validation_first": _prepare(validation_first),
        "validation_second": _prepare(validation_second),
        "validation_full": _prepare(validation),
        "old_oos": _prepare(old_oos),
        "recent_full": _prepare(recent),
    }

    rows: list[dict] = []
    for cutoff in SCORE_CUTOFFS:
        for kinds in itertools.product(ACTION_KINDS, repeat=4):
            action_policy = tuple(f"{kind}_ge_{cutoff:.2f}" for kind in kinds)
            row = {
                "cutoff": cutoff,
                "policy": "a2_" + "_".join(action_policy),
                "action_attempt_2": action_policy[0],
                "action_attempt_3": action_policy[1],
                "action_attempt_4": action_policy[2],
                "action_attempt_5": action_policy[3],
            }
            for name, prepared_frame in prepared.items():
                stats, _ = _simulate(prepared_frame, kinds, cutoff)
                row.update(_prefix(name, stats))
            rows.append(row)

    baseline_actions = ("current", "current", "current", "current")
    baseline = {}
    for name, prepared_frame in prepared.items():
        baseline.update(_prefix(name, _simulate(prepared_frame, baseline_actions, 0.0)[0]))
    baseline_row = {"cutoff": np.nan, "policy": "a2_current_current_current_current", **baseline}
    rows.append(baseline_row)

    chosen = min(rows[:-1], key=_selection_key)
    chosen_name = str(chosen["policy"])
    cutoff = float(chosen["cutoff"])
    chosen_kinds = tuple(str(chosen[f"action_attempt_{i}"]).rsplit("_ge_", 1)[0] for i in range(2, 6))
    _, recent_audit = _simulate(prepared["recent_full"], chosen_kinds, cutoff, with_routes=True)
    recent_audit.insert(0, "policy", chosen_name)
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v97_recent.csv", index=False, encoding="utf-8-sig")
    _, old_oos_audit = _simulate(prepared["old_oos"], chosen_kinds, cutoff, with_routes=True)
    old_oos_audit.insert(0, "policy", chosen_name)
    old_oos_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v97_old_oos.csv", index=False, encoding="utf-8-sig")

    frontier = pd.DataFrame(rows)
    frontier["selected_on_old_validation"] = frontier["policy"].eq(chosen_name).astype(int)
    frontier["baseline_v93_current_route"] = frontier["policy"].eq("a2_current_current_current_current").astype(int)
    frontier = frontier.sort_values(
        ["selected_on_old_validation", "recent_full_failed_campaigns", "recent_full_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "score_conditioned_retry_frontier_v97.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V97.md").write_text(
        "\n".join(
            [
                "# 仅10m置信度条件补仓扫描 V97",
                "",
                "固定V93信号路由，只在当前模型方向与首单/上一笔方向一致且p_correct达到共享阈值时反转；动作只使用已结算状态和当前候选分数。",
                "历史validation前后两段选择，旧OOS与8月独立窗口审计。",
                "",
                f"选中动作：`{chosen_name}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "基线是 `a2_current_current_current_current`；完整前沿见 `score_conditioned_retry_frontier_v97.csv`。",
                "",
                "这仍是历史回测，不能把五笔内100%命中当作未来保证。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v97.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "candidate_policy": POLICY,
                "score_cutoffs": list(SCORE_CUTOFFS),
                "action_space": list(ACTION_KINDS),
                "selection_set": "frozen historical validation first and second halves",
                "audit_set": "frozen historical OOS and independent recent window",
                "selected_policy": chosen_name,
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
                "selected_policy": chosen_name,
                "validation_first_failures": int(chosen["validation_first_failed_campaigns"]),
                "validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
                "old_oos_failures": int(chosen["old_oos_failed_campaigns"]),
                "recent_failures": int(chosen["recent_full_failed_campaigns"]),
                "recent_initial_per_day": float(chosen["recent_full_initial_signals_per_day"]),
                "recent_recovery_accuracy": float(chosen["recent_full_recovery_accuracy"]),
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
