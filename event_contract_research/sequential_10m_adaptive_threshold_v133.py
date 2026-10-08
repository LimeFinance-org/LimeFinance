#!/usr/bin/env python3
"""V133: causal hit-rate state threshold adjustment.

V93's causal probabilities, initial symbol/time schedule, same-direction
gate, current-direction retries, and five-attempt controller are frozen.  A
small predeclared rule family may raise the *initial* threshold when a
lagged, global model hit-rate is low.  The current event's label is excluded
by shifting the hit-rate state one event timestamp.  This is a diagnostic for
regime risk, not a recent-window tuning exercise.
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

import sequential_10m_direction_aware_retry_v130 as v130  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v133"
TARGET_INITIAL_PER_DAY = v130.TARGET_INITIAL_PER_DAY
MAX_ATTEMPTS = 5
MODEL_NAME = v130.MODEL_NAME
GATE = v130.GATE
RETRY_THRESHOLD = 0.54

# All settings are declared before any OOS/recent result is read.  `low_rate`
# is the trailing accuracy below which the initial threshold is raised;
# `high_delta` is an optional small capacity-replenishment control.
VARIANTS = (
    {"name": "fixed_v93", "window": None, "low_rate": None, "low_delta": 0.0, "high_rate": None, "high_delta": 0.0},
    {"name": "w12_low50_plus002", "window": 12, "low_rate": 0.50, "low_delta": 0.02, "high_rate": None, "high_delta": 0.0},
    {"name": "w24_low50_plus002", "window": 24, "low_rate": 0.50, "low_delta": 0.02, "high_rate": None, "high_delta": 0.0},
    {"name": "w48_low50_plus002", "window": 48, "low_rate": 0.50, "low_delta": 0.02, "high_rate": None, "high_delta": 0.0},
    {"name": "w24_low52_plus002", "window": 24, "low_rate": 0.52, "low_delta": 0.02, "high_rate": None, "high_delta": 0.0},
    {"name": "w24_low50_plus003", "window": 24, "low_rate": 0.50, "low_delta": 0.03, "high_rate": None, "high_delta": 0.0},
    {"name": "w24_low50_plus002_high56_minus001", "window": 24, "low_rate": 0.50, "low_delta": 0.02, "high_rate": 0.56, "high_delta": -0.01},
    {"name": "w48_low50_plus002_high56_minus001", "window": 48, "low_rate": 0.50, "low_delta": 0.02, "high_rate": 0.56, "high_delta": -0.01},
)


def _state_rate(frame: pd.DataFrame, window: int | None) -> pd.DataFrame:
    output = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True).copy()
    if window is None:
        output["lagged_hit_rate"] = np.nan
        return output
    prediction = output["predicted_label__blend_candidate"].astype(int).to_numpy()
    label = output["label"].astype(int).to_numpy()
    output["_correct_for_state"] = (prediction == label).astype(float)
    by_time = output.groupby("event_time", sort=True)["_correct_for_state"].mean()
    minimum = max(3, int(window // 3))
    rolling = by_time.shift(1).rolling(int(window), min_periods=minimum).mean()
    output["lagged_hit_rate"] = output["event_time"].map(rolling).to_numpy()
    return output.drop(columns=["_correct_for_state"])


def _initial_candidates(frame: pd.DataFrame, variant: dict) -> np.ndarray:
    if variant["window"] is None:
        return v130.v92._prepare(frame, v130.POLICY)["initial_candidates"]
    context = v130.v92.v58.FastContext(frame)
    score = frame["p_correct__blend_candidate"].astype(float).to_numpy()
    base_pred = frame["predicted_label__blend_candidate"].astype(int).to_numpy()
    gate = context.gate_mask(MODEL_NAME, GATE)
    symbols = context.symbols
    rate = frame["lagged_hit_rate"].astype(float).to_numpy()
    base_thresholds = v130.v92.POLICIES[4]["initial_thresholds"]
    adjustments = tuple(v130.v92.POLICIES[4]["adjustments"])
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    output = np.full(context.n_times, -1, dtype=np.int32)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        thresholds = np.asarray(
            [float(base_thresholds[str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) == int(hour_blocks[time_index]):
                thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        state_value = rate[lo] if hi > lo else np.nan
        if np.isfinite(state_value):
            if variant["low_rate"] is not None and state_value < float(variant["low_rate"]):
                thresholds += float(variant["low_delta"])
            if variant["high_rate"] is not None and state_value >= float(variant["high_rate"]):
                thresholds += float(variant["high_delta"])
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= thresholds)
        )
        if len(eligible):
            output[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return output


def _prepare(frame: pd.DataFrame, variant: dict) -> dict:
    prepared = v130.v92._prepare(frame, v130.POLICY)
    prepared["initial_candidates"] = _initial_candidates(frame, variant)
    return prepared


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent = v130._load_frames()
    validation_start = validation["event_time"].min()
    old_start = old_oos["event_time"].min()
    recent_start = recent["event_time"].min()
    validation_state = {variant["name"]: _state_rate(validation, variant["window"]) for variant in VARIANTS}
    old_context = pd.concat([validation, old_oos], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    recent_context = pd.concat([validation, old_oos, recent], ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    old_state = {variant["name"]: _state_rate(old_context, variant["window"]) for variant in VARIANTS}
    recent_state = {variant["name"]: _state_rate(recent_context, variant["window"]) for variant in VARIANTS}
    validation_first, validation_second = v130._split_validation(validation)
    rows: list[dict] = []
    for variant in VARIANTS:
        name = variant["name"]
        val_state = validation_state[name]
        first_state = val_state[val_state["event_time"] < validation_second["event_time"].min()].reset_index(drop=True)
        second_state = val_state[val_state["event_time"] >= validation_second["event_time"].min()].reset_index(drop=True)
        old_eval = old_state[name][old_state[name]["event_time"] >= old_start].reset_index(drop=True)
        recent_eval = recent_state[name][recent_state[name]["event_time"] >= recent_start].reset_index(drop=True)
        first, _ = v130.v70._simulate(_prepare(first_state, variant), ("current",) * 4)
        second, _ = v130.v70._simulate(_prepare(second_state, variant), ("current",) * 4)
        full, _ = v130.v70._simulate(_prepare(val_state, variant), ("current",) * 4)
        old, _ = v130.v70._simulate(_prepare(old_eval, variant), ("current",) * 4)
        recent_stats, _ = v130.v70._simulate(_prepare(recent_eval, variant), ("current",) * 4)
        rows.append(
            {
                "variant": name,
                "window": variant["window"],
                "low_rate": variant["low_rate"],
                "low_delta": variant["low_delta"],
                "high_rate": variant["high_rate"],
                "high_delta": variant["high_delta"],
                **_prefix("validation_first", first),
                **_prefix("validation_second", second),
                **_prefix("validation_full", full),
                **_prefix("old_oos", old),
                **_prefix("recent", recent_stats),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["variant"].eq("fixed_v93")].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
    )
    promoted = chosen if guard else baseline
    promoted_variant = next(item for item in VARIANTS if item["name"] == str(promoted["variant"]))
    old_eval = old_state[str(promoted["variant"])][old_state[str(promoted["variant"])] ["event_time"] >= old_start].reset_index(drop=True)
    recent_eval = recent_state[str(promoted["variant"])][recent_state[str(promoted["variant"])] ["event_time"] >= recent_start].reset_index(drop=True)
    old_audit = v130.v70._simulate(_prepare(old_eval, promoted_variant), ("current",) * 4, with_routes=True)[1]
    recent_audit = v130.v70._simulate(_prepare(recent_eval, promoted_variant), ("current",) * 4, with_routes=True)[1]
    old_audit.insert(0, "policy", f"v133_{promoted['variant']}")
    recent_audit.insert(0, "policy", f"v133_{promoted['variant']}")
    old_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_old_oos_v133.csv", index=False, encoding="utf-8-sig")
    recent_audit.to_csv(RESULTS_DIR / "signal_audit_promoted_recent_v133.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier["variant"].eq(chosen["variant"]).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted["variant"]).astype(int)
    frontier.to_csv(RESULTS_DIR / "adaptive_threshold_frontier_v133.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m滞后命中率自适应初始门槛 V133",
        "",
        "V133冻结V93模型、同向门控、分资产/UTC初始门槛、补仓门槛、当前方向和最多5笔状态机；只在滞后全局命中率偏低时抬高初始门槛。当前标签先移出滚动状态，避免前视。",
        "选择只使用validation前后两段；旧OOS和最新窗口仅作保护。",
        "",
        f"validation选择：`{chosen['variant']}`；独立保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted['variant']}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿见 `adaptive_threshold_frontier_v133.csv`；逐战役审计见 `signal_audit_promoted_old_oos_v133.csv` 和 `signal_audit_promoted_recent_v133.csv`。",
        "",
        "该规则如果不能同时保留历史与近期容量并不增加五连错，则回退V93，不把局部低命中状态当成稳定可预测状态。",
    ]
    (RESULTS_DIR / "REPORT_V133.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v133.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_policy": v130.POLICY,
                "retry_threshold": RETRY_THRESHOLD,
                "variants": list(VARIANTS),
                "selection_set": "validation first and second halves",
                "independent_guard": guard,
                "validation_selected_variant": str(chosen["variant"]),
                "promoted_variant": str(promoted["variant"]),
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
                "validation_selected_variant": str(chosen["variant"]),
                "independent_guard": guard,
                "promoted_variant": str(promoted["variant"]),
                "old_oos_failed_campaigns": int(promoted["old_oos_failed_campaigns"]),
                "old_oos_initial_signals_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "recent_failed_campaigns": int(promoted["recent_failed_campaigns"]),
                "recent_initial_signals_per_day": float(promoted["recent_initial_signals_per_day"]),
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
