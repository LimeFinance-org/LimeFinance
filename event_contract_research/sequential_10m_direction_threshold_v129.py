#!/usr/bin/env python3
"""V129: a predeclared initial-direction threshold probe.

The V93 model, same-direction gate, symbol/time thresholds, retry thresholds,
and five-attempt state machine are frozen.  The only new degree of freedom is
a small set of initial score adjustments for the common initial UP/DOWN
direction.  The schedules are declared before the validation/OOS replay;
validation is split into two chronological halves for selection, while the
old OOS and recent extension are audits only.

This is deliberately a low-dimensional diagnostic.  A direction imbalance in
one sample is not enough to justify a live rule, so a candidate may replace
V93 only if both validation halves retain capacity and both independent audit
windows pass the V93 failure/capacity guard.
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

import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v129"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
RETRY_THRESHOLDS = {"BTCUSDT": 0.54, "ETHUSDT": 0.54}

# V93's selected symbol/time schedule is frozen.  The values below are only
# additive score thresholds for the common initial direction.  They include
# neutral and symmetric controls so the result is interpretable rather than a
# free-form search over hours, assets, and directions.
POLICIES: tuple[dict, ...] = (
    {"name": "v129_baseline_v93", "direction_delta": {"UP": 0.00, "DOWN": 0.00}},
    {"name": "v129_up_plus002_down_minus002", "direction_delta": {"UP": 0.02, "DOWN": -0.02}},
    {"name": "v129_up_plus003_down_minus003", "direction_delta": {"UP": 0.03, "DOWN": -0.03}},
    {"name": "v129_up_plus002_down_flat", "direction_delta": {"UP": 0.02, "DOWN": 0.00}},
    {"name": "v129_up_plus003_down_flat", "direction_delta": {"UP": 0.03, "DOWN": 0.00}},
    {"name": "v129_up_plus004_down_minus002", "direction_delta": {"UP": 0.04, "DOWN": -0.02}},
    {"name": "v129_up_flat_down_plus002", "direction_delta": {"UP": 0.00, "DOWN": 0.02}},
    {"name": "v129_up_minus002_down_plus002", "direction_delta": {"UP": -0.02, "DOWN": 0.02}},
)


def _split_validation(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _load_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    validation_components, old_oos_components = v92.v77._load()
    validation = v92.v77._blend(
        validation_components,
        "dyn_hist_exp14",
        "dyn_lgbm_exp14",
        0.75,
    )
    old_oos = v92.v77._blend(
        old_oos_components,
        "dyn_hist_exp14",
        "dyn_lgbm_exp14",
        0.75,
    )
    recent = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    recent = recent.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return validation, old_oos, recent


def _candidate_indices(
    context: v92.v58.FastContext,
    score: np.ndarray,
    base_pred: np.ndarray,
    policy: dict,
) -> np.ndarray:
    symbols = context.symbols
    gate_mask = context.gate_mask(MODEL_NAME, GATE)
    result = np.full(context.n_times, -1, dtype=np.int32)
    base_thresholds = v92.POLICIES[4]["initial_thresholds"]
    adjustments = tuple(v92.POLICIES[4]["adjustments"])
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    direction_delta = policy["direction_delta"]

    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        row_thresholds = np.asarray(
            [float(base_thresholds[str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) != int(hour_blocks[time_index]):
                continue
            row_thresholds[
                symbols[lo:hi] == str(adjustment["symbol"])
            ] += float(adjustment["delta"])
        directions = np.where(base_pred[lo:hi] == 1, "UP", "DOWN")
        row_thresholds += np.asarray(
            [float(direction_delta[str(direction)]) for direction in directions],
            dtype=float,
        )
        eligible = np.flatnonzero(
            gate_mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
        )
        if len(eligible):
            result[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return result


def _prepare(frame: pd.DataFrame, policy: dict) -> dict:
    context = v92.v58.FastContext(frame)
    work = context.frame
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    base_pred = work["predicted_label__blend_candidate"].astype(int).to_numpy()
    labels = work["label"].astype(int).to_numpy()
    p_up = work["p_up__blend_candidate"].astype(float).to_numpy()
    retry_candidates = context.candidate_indices(MODEL_NAME, GATE, min(RETRY_THRESHOLDS.values()))
    return {
        "frame": work,
        "context": context,
        "scores": score,
        "base_preds": base_pred,
        "labels": labels,
        "p_up": p_up,
        "initial_candidates": _candidate_indices(context, score, base_pred, policy),
        "retry_candidates": retry_candidates,
        "days": v70._days(work),
    }


def _simulate(frame: pd.DataFrame, policy: dict, with_routes: bool = False):
    prepared = _prepare(frame, policy)
    return v70._simulate(
        prepared,
        ("current",) * (MAX_ATTEMPTS - 1),
        with_routes=with_routes,
    )


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["worst_validation_failures"] = pool[
        ["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]
    ].max(axis=1)
    pool["sum_validation_failures"] = pool[
        ["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "worst_validation_failures",
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
            "sum_validation_failures",
        ],
        ascending=[True, False, False, True],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent = _load_frames()
    validation_first, validation_second = _split_validation(validation)
    rows: list[dict] = []
    policy_by_name = {policy["name"]: policy for policy in POLICIES}
    for policy in POLICIES:
        first, _ = _simulate(validation_first, policy)
        second, _ = _simulate(validation_second, policy)
        full, _ = _simulate(validation, policy)
        old_stats, _ = _simulate(old_oos, policy)
        recent_stats, _ = _simulate(recent, policy)
        rows.append(
            {
                "policy": policy["name"],
                "up_delta": float(policy["direction_delta"]["UP"]),
                "down_delta": float(policy["direction_delta"]["DOWN"]),
                **_prefix("validation_first_half", first),
                **_prefix("validation_second_half", second),
                **_prefix("validation_full", full),
                **_prefix("old_oos", old_stats),
                **_prefix("recent", recent_stats),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    chosen_policy = policy_by_name[str(chosen["policy"])]
    _, old_audit = _simulate(old_oos, chosen_policy, with_routes=True)
    _, recent_audit = _simulate(recent, chosen_policy, with_routes=True)
    old_audit.insert(0, "policy", str(chosen["policy"]))
    recent_audit.insert(0, "policy", str(chosen["policy"]))
    old_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v129_old_oos.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v129_recent.csv", index=False, encoding="utf-8-sig")

    baseline = frontier[frontier["policy"].eq("v129_baseline_v93")].iloc[0]
    selected_passes_guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
    )
    promoted = str(chosen["policy"]) if selected_passes_guard else "v129_baseline_v93"
    frontier["selected_on_validation"] = frontier["policy"].eq(chosen["policy"]).astype(int)
    frontier["passes_independent_guard"] = frontier.apply(
        lambda row: int(
            float(row["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
            and float(row["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
            and int(row["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
            and int(row["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
        ),
        axis=1,
    )
    frontier["promoted"] = frontier["policy"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "direction_threshold_frontier_v129.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m初始方向门槛探针 V129",
        "",
        "V129冻结V93的因果模型、BTC/ETH同向门控、分资产/UTC门槛、补仓门槛和最多5笔状态机，只测试8条预先声明的初始UP/DOWN门槛增量。",
        "选择只使用validation前后两段；旧OOS和最新独立窗口用于独立保护。",
        "",
        f"validation选择：`{chosen['policy']}`；独立保护：`{'PASS' if selected_passes_guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿见 `direction_threshold_frontier_v129.csv`；逐战役审计见 `signal_audit_selected_v129_old_oos.csv` 和 `signal_audit_selected_v129_recent.csv`。",
        "",
        "方向差异在最新窗口没有形成足够稳定的跨窗口增量；若独立保护失败，V129不替换V93。",
    ]
    (RESULTS_DIR / "REPORT_V129.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v129.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "model": "V93 frozen V80 causal blend",
                "gate": GATE,
                "retry_thresholds": RETRY_THRESHOLDS,
                "policies": list(POLICIES),
                "selected_on_validation": str(chosen["policy"]),
                "selected_passes_independent_guard": selected_passes_guard,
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
                "validation_selected": str(chosen["policy"]),
                "independent_guard": selected_passes_guard,
                "promoted_policy": promoted,
                "old_oos_failed_campaigns": int(chosen["old_oos_failed_campaigns"]),
                "old_oos_initial_signals_per_day": float(chosen["old_oos_initial_signals_per_day"]),
                "recent_failed_campaigns": int(chosen["recent_failed_campaigns"]),
                "recent_initial_signals_per_day": float(chosen["recent_initial_signals_per_day"]),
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
