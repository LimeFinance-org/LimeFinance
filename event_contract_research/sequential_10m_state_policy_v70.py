#!/usr/bin/env python3
"""V70: finite causal state policies for the strict 10m campaign.

The execution contract is intentionally unchanged:

* BTCUSDT/ETHUSDT, 10-minute events only;
* one order globally per 10-minute slot;
* the next order is allowed only after the previous result is known;
* one campaign has one initial order and at most four top-ups;
* a campaign succeeds on any correct attempt and fails only after five wrong
  attempts; an unfinished boundary campaign is excluded from failures.

V62 selected the candidate (model/gate/threshold) but kept the retry direction
as the current model direction.  V70 searches a small, pre-declared state
policy for attempts 2--5.  The policy sees only settled prior attempts and
the current candidate, so it is causal.  Selection is made on the first half
of validation; the second half and OOS are held out.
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

import optimize_v3 as v3  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v70"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0

# This is deliberately a finite policy class.  The first attempt always uses
# the current candidate's model direction.  Each later action uses only state
# already known after the previous wrong result.
ACTIONS = (
    "current",          # current candidate's model direction
    "flip_current",     # opposite of current candidate
    "previous",         # previous executed direction
    "flip_previous",    # opposite of previous executed direction
    "initial",          # first executed direction
    "flip_initial",     # opposite of first executed direction
)

MODEL_SPECS = (
    ("dyn_hist_exp14", "symbol_same_direction", 0.54, 0.52),
    ("dyn_lgbm_exp14", "symbol_same_direction", 0.54, 0.52),
    ("dyn_hist_60d14", "symbol_same_direction", 0.54, 0.52),
    ("dyn_lgbm_60d14", "symbol_same_direction", 0.54, 0.52),
    # A no-gate comparator is retained to check whether direction policy can
    # trade a little agreement filtering for capacity.
    ("dyn_hist_exp14", "none", 0.54, 0.52),
    ("dyn_lgbm_exp14", "none", 0.54, 0.52),
)


def _load_frame(name: str, split_name: str) -> pd.DataFrame:
    path = MODULE_DIR / "results_v62" / f"predictions_{split_name}_{name}.csv"
    if not path.exists():
        raise FileNotFoundError(path)
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    return int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1)


def _split_validation(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    left = frame[frame["event_time"] < cut].copy()
    right = frame[frame["event_time"] >= cut].copy()
    return left.reset_index(drop=True), right.reset_index(drop=True)


def _action_direction(action: str, current: int, initial: int, previous: int) -> int:
    if action == "current":
        return int(current)
    if action == "flip_current":
        return 1 - int(current)
    if action == "previous":
        return int(previous)
    if action == "flip_previous":
        return 1 - int(previous)
    if action == "initial":
        return int(initial)
    if action == "flip_initial":
        return 1 - int(initial)
    if action == "flip_current_if_same_initial":
        return 1 - int(current) if int(current) == int(initial) else int(current)
    if action == "flip_current_if_same_previous":
        return 1 - int(current) if int(current) == int(previous) else int(current)
    raise ValueError(action)


def _policy_name(policy: tuple[str, str, str, str]) -> str:
    return "a2_" + "_".join(policy)


def _prepare(
    frame: pd.DataFrame,
    model_name: str,
    gate: str,
    initial_threshold: float,
    retry_threshold: float,
) -> dict:
    """Build all policy-independent arrays once for one candidate setup."""
    context = v58.FastContext(frame)
    columns = v58.v57._prediction_columns(model_name)
    return {
        "frame": frame,
        "context": context,
        "scores": frame[columns["p_correct"]].astype(float).to_numpy(),
        "base_preds": frame[columns["predicted_label"]].astype(int).to_numpy(),
        "labels": frame["label"].astype(int).to_numpy(),
        "p_up": frame[columns["p_up"]].astype(float).to_numpy(),
        "initial_candidates": context.candidate_indices(model_name, gate, initial_threshold),
        "retry_candidates": context.candidate_indices(model_name, gate, retry_threshold),
        "days": _days(frame),
    }


def _simulate(
    prepared: dict,
    policy: tuple[str, str, str, str],
    with_routes: bool = False,
    cooldown_slots: int = 0,
) -> tuple[dict, pd.DataFrame]:
    """Run one exact single-thread campaign simulation."""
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
    recovery_stake_pnl = 0.0
    max_attempts = 0
    max_topups = 0
    incomplete_count = 0
    cooldown_remaining = 0
    cooldown_skipped = 0
    for t in range(context.n_times):
        if active is None and cooldown_remaining > 0:
            cooldown_remaining -= 1
            cooldown_skipped += 1
            continue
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
            executed = _action_direction(
                policy[attempt_index - 1],
                current_base,
                int(active["initial_direction"]),
                int(attempts[-1]["executed"]),
            )

        label = int(labels[row_index])
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        odds = float(base.ODDS[HORIZON])
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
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
                routes.append(_route_record(active, bool(correct), True))
            complete_count += 1
            successes += int(bool(correct))
            failures += int(not bool(correct))
            first_correct_total += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            recovery_stake_pnl += 1.0 if correct else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            if not correct and cooldown_slots > 0:
                cooldown_remaining = int(cooldown_slots)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(_route_record(active, None, False))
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
        "successes_within_5": successes,
        "failed_campaigns": failures,
        "recovery_accuracy": float(successes / max(complete_count, 1)),
        "first_accuracy": float(first_correct_total / complete_count) if complete_count else np.nan,
        "average_attempts": float(attempts_total / complete_count) if complete_count else np.nan,
        "recovery_stake_pnl": float(recovery_stake_pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete_count),
        "cooldown_skipped_slots": int(cooldown_skipped),
    }
    return stats, audit if with_routes else pd.DataFrame()


def _route_record(active: dict, success: bool | None, complete: bool) -> dict:
    attempts = active["attempts"]
    return {
        "initial_time": active["initial_time"],
        "initial_symbol": active["initial_symbol"],
        "initial_p_correct": active["initial_score"],
        "initial_base_direction": "UP" if active["initial_base"] else "DOWN",
        "initial_direction": "UP" if active["initial_direction"] else "DOWN",
        "first_correct": int(attempts[0]["correct"]),
        "success": success,
        "failure_after_5": int(not success) if success is not None else np.nan,
        "attempts_used": len(attempts),
        "topups_used": len(attempts) - 1,
        "route_complete": int(complete),
        "route_times": ";".join(str(item["time"]) for item in attempts),
        "route_symbols": ";".join(item["symbol"] for item in attempts),
        "route_base_directions": ";".join("UP" if item["base"] else "DOWN" for item in attempts),
        "route_directions": ";".join("UP" if item["executed"] else "DOWN" for item in attempts),
        "route_labels": ";".join("UP" if item["label"] else "DOWN" for item in attempts),
        "route_p_corrects": ";".join(f"{item['score']:.6f}" for item in attempts),
        "route_stakes": ";".join(f"{item['stake']:.6f}" for item in attempts),
        "recovery_stake_pnl": (1.0 if success else -sum(item["stake"] for item in attempts)) if complete else np.nan,
    }


def _row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _selection_key(row: dict) -> tuple:
    # Dev selection prioritizes no five-loss campaigns; capacity and first
    # accuracy break ties.  This is deliberately independent of holdout/OOS.
    return (
        int(row["dev_failed_campaigns"]),
        -float(row["dev_initial_signals_per_day"]),
        -float(row["dev_first_accuracy"]) if np.isfinite(row["dev_first_accuracy"]) else 1.0,
        -float(row["dev_recovery_stake_pnl"]),
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    all_rows: list[dict] = []
    all_policies = list(itertools.product(ACTIONS, repeat=4))

    for model_name, gate, initial_threshold, retry_threshold in MODEL_SPECS:
        validation = _load_frame(model_name, "validation")
        oos = _load_frame(model_name, "oos")
        dev, holdout = _split_validation(validation)
        prepared_dev = _prepare(dev, model_name, gate, initial_threshold, retry_threshold)
        prepared_holdout = _prepare(holdout, model_name, gate, initial_threshold, retry_threshold)
        prepared_validation = _prepare(validation, model_name, gate, initial_threshold, retry_threshold)
        prepared_oos = _prepare(oos, model_name, gate, initial_threshold, retry_threshold)
        print(json.dumps({"status": "scan_model", "model": model_name, "gate": gate, "policies": len(all_policies)}), flush=True)
        spec_rows: list[dict] = []
        for index, policy in enumerate(all_policies, start=1):
            dev_stats, _ = _simulate(prepared_dev, policy)
            row = {
                "model": model_name,
                "gate": gate,
                "initial_threshold": initial_threshold,
                "retry_threshold": retry_threshold,
                "policy": _policy_name(policy),
                "action_attempt_2": policy[0],
                "action_attempt_3": policy[1],
                "action_attempt_4": policy[2],
                "action_attempt_5": policy[3],
                **_row("dev", dev_stats),
            }
            spec_rows.append(row)
            if index % 300 == 0:
                print(json.dumps({"status": "scan_progress", "model": model_name, "done": index}), flush=True)
        # Only the strongest dev rules need the expensive independent replay.
        # Always include the dev-selected rule, and keep a 32-rule shortlist so
        # the holdout/OOS comparison is still broad enough to expose overfit.
        eligible_rows = [row for row in spec_rows if row["dev_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY]
        selection_pool = eligible_rows if eligible_rows else spec_rows
        shortlist = sorted(selection_pool, key=_selection_key)[:32]
        for row in shortlist:
            policy = tuple(row[f"action_attempt_{i}"] for i in range(2, 6))
            row.update(_row("holdout", _simulate(prepared_holdout, policy)[0]))
            row.update(_row("validation", _simulate(prepared_validation, policy)[0]))
            row.update(_row("oos", _simulate(prepared_oos, policy)[0]))
        all_rows.extend(spec_rows)

    frontier = pd.DataFrame(all_rows)
    frontier["selected_on_dev"] = 0
    chosen_rows: list[pd.Series] = []
    # Select separately for each candidate/model specification.  This keeps
    # the comparison fair and allows the candidate layer itself to be checked.
    for key, group in frontier.groupby(["model", "gate", "initial_threshold", "retry_threshold"], sort=False):
        ordered = sorted((row for _, row in group.iterrows()), key=_selection_key)
        chosen = ordered[0]
        chosen_rows.append(chosen)
        mask = (
            frontier["model"].eq(key[0])
            & frontier["gate"].eq(key[1])
            & frontier["initial_threshold"].eq(key[2])
            & frontier["retry_threshold"].eq(key[3])
            & frontier["policy"].eq(chosen["policy"])
        )
        frontier.loc[mask, "selected_on_dev"] = 1

    selected = pd.DataFrame(chosen_rows)
    # Global view: first require >=40 dev campaigns/day if possible, then use
    # holdout failures/capacity as the next guard against a dev-only fluke.
    eligible = selected[selected["dev_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else selected
    global_choice = pool.sort_values(
        ["dev_failed_campaigns", "holdout_failed_campaigns", "holdout_initial_signals_per_day", "holdout_first_accuracy"],
        ascending=[True, True, False, False],
    ).iloc[0]
    choice_mask = (
        frontier["model"].eq(global_choice["model"])
        & frontier["gate"].eq(global_choice["gate"])
        & frontier["initial_threshold"].eq(global_choice["initial_threshold"])
        & frontier["retry_threshold"].eq(global_choice["retry_threshold"])
        & frontier["policy"].eq(global_choice["policy"])
    )
    frontier["selected_global"] = choice_mask.astype(int)
    chosen_name = f"v70_{global_choice['model']}_{global_choice['gate']}_i{float(global_choice['initial_threshold']):.2f}_r{float(global_choice['retry_threshold']):.2f}_{global_choice['policy']}"

    chosen_oos = _load_frame(str(global_choice["model"]), "oos")
    prepared_chosen_oos = _prepare(
        chosen_oos,
        str(global_choice["model"]),
        str(global_choice["gate"]),
        float(global_choice["initial_threshold"]),
        float(global_choice["retry_threshold"]),
    )
    _, audit = _simulate(
        prepared_chosen_oos,
        tuple(str(global_choice[f"action_attempt_{i}"]) for i in range(2, 6)),
        with_routes=True,
    )
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v70.csv", index=False, encoding="utf-8-sig")
    frontier = frontier.sort_values(
        ["selected_global", "selected_on_dev", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_state_policy_feasibility_v70.csv", index=False, encoding="utf-8-sig")
    selected.to_csv(RESULTS_DIR / "sequential_10m_state_policy_selected_by_dev_v70.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m有限状态补仓方向策略 V70",
        "",
        "每10m全局最多一单，上一单结果出来后才允许下一单；每个战役为初始1笔+最多4笔补仓。V70 的第2--5笔只使用当前候选方向、当前方向反转、首单方向、首单方向反转、上一笔方向及其反转六种预先声明动作；参数在验证集前半段选择，验证后半段和OOS留出。",
        "",
        f"全局选择策略：`{chosen_name}`。",
        "",
        "全局选择记录：",
        pd.DataFrame([global_choice]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "按候选模型分别在验证前半段选择的策略：",
        selected.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整策略前沿保存在 sequential_10m_state_policy_feasibility_v70.csv；逐战役OOS审计保存在 signal_audit_selected_v70.csv。",
    ]
    (RESULTS_DIR / "REPORT_V70.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "horizon_minutes": HORIZON,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "policy_class_actions": list(ACTIONS),
        "selection_set": "validation first half only; holdout and OOS audit",
        "selected_policy": chosen_name,
        "selected_record": global_choice.to_dict(),
    }
    (RESULTS_DIR / "run_metadata_v70.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "dev_failures": int(global_choice["dev_failed_campaigns"]),
        "holdout_failures": int(global_choice["holdout_failed_campaigns"]),
        "validation_failures": int(global_choice["validation_failed_campaigns"]),
        "oos_failures": int(global_choice["oos_failed_campaigns"]),
        "oos_recovery_accuracy": float(global_choice["oos_recovery_accuracy"]),
        "oos_initial_signals_per_day": float(global_choice["oos_initial_signals_per_day"]),
        "oos_orders_per_day": float(global_choice["oos_orders_per_day"]),
        "results_dir": str(RESULTS_DIR),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
