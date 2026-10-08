#!/usr/bin/env python3
"""V96: scan causal retry-direction state policies on the V93 route.

The candidate signal, gate, and thresholds are frozen to the V93 quality-first
policy.  Only the direction of attempts 2--5 is varied.  Every action uses
the current candidate direction plus information available after the previous
settled loss; no future label is used.  The scan includes a fresh independent
recent window as a holdout rather than selecting on it.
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


RESULTS_DIR = MODULE_DIR / "results_v96"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0

# These actions are all causal.  The two conditional actions are included by
# v70._action_direction and only inspect the current model direction, the
# first executed direction, and the previous executed direction.
ACTIONS = (
    "current",
    "flip_current",
    "previous",
    "flip_previous",
    "initial",
    "flip_initial",
    "flip_current_if_same_initial",
    "flip_current_if_same_previous",
)
POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _load_recent() -> pd.DataFrame:
    path = MODULE_DIR / "results_v94" / "predictions_recent_v94.csv"
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _prepared(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _simulate(prepared: dict, policy: tuple[str, str, str, str], with_routes: bool = False):
    return v70._simulate(prepared, policy, with_routes=with_routes)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _selection_key(row: pd.Series) -> tuple:
    # Old validation is divided into two independent halves.  The worst half
    # is primary because one bad regime is enough to produce a five-loss run.
    # Capacity is fixed by the V93 candidate route, but remains a tie-break and
    # is retained as an audit column.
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
        "validation_first": _prepared(validation_first),
        "validation_second": _prepared(validation_second),
        "validation_full": _prepared(validation),
        "old_oos": _prepared(old_oos),
        "recent_full": _prepared(recent),
    }

    rows: list[dict] = []
    all_policies = list(itertools.product(ACTIONS, repeat=4))
    for index, action_policy in enumerate(all_policies, start=1):
        row = {
            "policy": "a2_" + "_".join(action_policy),
            "action_attempt_2": action_policy[0],
            "action_attempt_3": action_policy[1],
            "action_attempt_4": action_policy[2],
            "action_attempt_5": action_policy[3],
        }
        for name, prepared_frame in prepared.items():
            stats, _ = _simulate(prepared_frame, action_policy)
            row.update(_prefix(name, stats))
        rows.append(row)
        if index % 1000 == 0:
            print(json.dumps({"status": "scan_progress", "done": index}), flush=True)

    frontier = pd.DataFrame(rows)
    chosen = min(rows, key=_selection_key)
    chosen_name = str(chosen["policy"])
    chosen_policy = tuple(chosen[f"action_attempt_{i}"] for i in range(2, 6))

    _, recent_audit = _simulate(prepared["recent_full"], chosen_policy, with_routes=True)
    recent_audit.insert(0, "policy", chosen_name)
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v96_recent.csv", index=False, encoding="utf-8-sig")

    _, old_oos_audit = _simulate(prepared["old_oos"], chosen_policy, with_routes=True)
    old_oos_audit.insert(0, "policy", chosen_name)
    old_oos_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v96_old_oos.csv", index=False, encoding="utf-8-sig")

    baseline_name = "a2_current_current_current_current"
    frontier["selected_on_old_validation"] = frontier["policy"].eq(chosen_name).astype(int)
    frontier["baseline_v93_current_route"] = frontier["policy"].eq(baseline_name).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_old_validation", "recent_full_failed_campaigns", "recent_full_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(RESULTS_DIR / "retry_state_policy_frontier_v96.csv", index=False, encoding="utf-8-sig")

    chosen_record = pd.DataFrame([chosen])
    report = [
        "# 仅10m补仓状态动作扫描 V96",
        "",
        "信号候选、同向门控、初始门槛、补仓门槛固定为V93；只改变第2--5笔方向。每一笔都在上一笔结果已知后执行，最多5笔总尝试。",
        "选择仅使用冻结历史validation前后两段；最新独立窗口只作审计。",
        "",
        f"validation选择动作：`{chosen_name}`。",
        "",
        chosen_record.to_markdown(index=False, floatfmt=".4f"),
        "",
        "V93基线动作：`a2_current_current_current_current`。",
        "完整前沿见 `retry_state_policy_frontier_v96.csv`；逐战役审计见两个 `signal_audit_selected_v96_*.csv`。",
        "",
        "该扫描不能证明未来五笔内100%命中；如果最新窗口仍出现五连错，不能把历史验证结果当作安全保证。",
    ]
    (RESULTS_DIR / "REPORT_V96.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v96.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "candidate_policy": POLICY,
                "action_space": list(ACTIONS),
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
                "old_oos_initial_per_day": float(chosen["old_oos_initial_signals_per_day"]),
                "recent_failures": int(chosen["recent_full_failed_campaigns"]),
                "recent_initial_per_day": float(chosen["recent_full_initial_signals_per_day"]),
                "recent_first_accuracy": float(chosen["recent_full_first_accuracy"]),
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
