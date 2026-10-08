#!/usr/bin/env python3
"""V92: a small, validation-frozen BTC/ETH threshold frontier.

The model probabilities are the already-causal V80 blend.  V92 only tests a
small predeclared set of initial-candidate threshold schedules:

* one global threshold reference;
* a BTC/ETH-specific initial threshold;
* a few low-dimensional, four-hour threshold adjustments that preserve
  capacity while making one asset more selective in a validation-observed
  risk block.

Execution semantics are unchanged: only 10m BTCUSDT/ETHUSDT contracts, one
global order per 10m slot, wait for settlement, and at most five total
attempts.  Retry directions remain the current causal model direction.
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

import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v92"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
RETRY_THRESHOLDS = {"BTCUSDT": 0.54, "ETHUSDT": 0.54}


# This is intentionally a small frontier.  Threshold schedules are defined
# before the OOS audit and are selected only from the two validation halves.
POLICIES: tuple[dict, ...] = (
    {
        "name": "v92_v80_reference",
        "initial_thresholds": {"BTCUSDT": 0.52, "ETHUSDT": 0.52},
        "adjustments": (),
    },
    {
        "name": "v92_symbol_threshold_btc054_eth052",
        "initial_thresholds": {"BTCUSDT": 0.54, "ETHUSDT": 0.52},
        "adjustments": (),
    },
    {
        "name": "v92_eth_04_08_raise_btc_16_20_comp",
        "initial_thresholds": {"BTCUSDT": 0.54, "ETHUSDT": 0.52},
        "adjustments": (
            {"hour_block_utc": 1, "symbol": "ETHUSDT", "delta": 0.02},
            {"hour_block_utc": 4, "symbol": "BTCUSDT", "delta": -0.03},
        ),
    },
    {
        "name": "v92_eth_04_08_raise_eth_16_20_comp",
        "initial_thresholds": {"BTCUSDT": 0.54, "ETHUSDT": 0.52},
        "adjustments": (
            {"hour_block_utc": 1, "symbol": "ETHUSDT", "delta": 0.02},
            {"hour_block_utc": 4, "symbol": "ETHUSDT", "delta": -0.02},
        ),
    },
    {
        "name": "v92_eth_04_08_raise_btc_12_16_comp",
        "initial_thresholds": {"BTCUSDT": 0.54, "ETHUSDT": 0.52},
        "adjustments": (
            {"hour_block_utc": 1, "symbol": "ETHUSDT", "delta": 0.02},
            {"hour_block_utc": 3, "symbol": "BTCUSDT", "delta": -0.03},
        ),
    },
    {
        "name": "v92_eth_08_12_raise_eth_12_16_comp",
        "initial_thresholds": {"BTCUSDT": 0.54, "ETHUSDT": 0.52},
        "adjustments": (
            {"hour_block_utc": 2, "symbol": "ETHUSDT", "delta": 0.03},
            {"hour_block_utc": 3, "symbol": "ETHUSDT", "delta": -0.02},
        ),
    },
)


def _split_validation(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _load_frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    validation_components, oos_components = v77._load()
    validation = v77._blend(
        validation_components,
        "dyn_hist_exp14",
        "dyn_lgbm_exp14",
        0.75,
    )
    oos = v77._blend(
        oos_components,
        "dyn_hist_exp14",
        "dyn_lgbm_exp14",
        0.75,
    )
    return validation, oos


def _candidate_indices(
    context: v58.FastContext,
    score: np.ndarray,
    thresholds: dict[str, float],
    adjustments: tuple[dict, ...],
) -> np.ndarray:
    symbols = context.symbols
    gate_mask = context.gate_mask(MODEL_NAME, GATE)
    result = np.full(context.n_times, -1, dtype=np.int32)
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) != int(hour_blocks[time_index]):
                continue
            row_thresholds[
                symbols[lo:hi] == str(adjustment["symbol"])
            ] += float(adjustment["delta"])
        eligible = np.flatnonzero(
            gate_mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
        )
        if len(eligible):
            result[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return result


def _prepare(frame: pd.DataFrame, policy: dict) -> dict:
    context = v58.FastContext(frame)
    work = context.frame
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    base_pred = work["predicted_label__blend_candidate"].astype(int).to_numpy()
    labels = work["label"].astype(int).to_numpy()
    p_up = work["p_up__blend_candidate"].astype(float).to_numpy()
    retry_threshold = min(RETRY_THRESHOLDS.values())
    retry_candidates = context.candidate_indices(MODEL_NAME, GATE, retry_threshold)
    return {
        "frame": work,
        "context": context,
        "scores": score,
        "base_preds": base_pred,
        "labels": labels,
        "p_up": p_up,
        "initial_candidates": _candidate_indices(
            context,
            score,
            policy["initial_thresholds"],
            tuple(policy["adjustments"]),
        ),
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


def _selected(frontier: pd.DataFrame) -> pd.Series:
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
            "sum_validation_failures",
            "validation_full_first_accuracy",
            "validation_full_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, oos = _load_frames()
    validation_first, validation_second = _split_validation(validation)
    rows: list[dict] = []
    policy_by_name = {policy["name"]: policy for policy in POLICIES}
    for policy in POLICIES:
        first, _ = _simulate(validation_first, policy)
        second, _ = _simulate(validation_second, policy)
        full, _ = _simulate(validation, policy)
        oos_stats, _ = _simulate(oos, policy)
        rows.append(
            {
                "policy": policy["name"],
                **_prefix("validation_first_half", first),
                **_prefix("validation_second_half", second),
                **_prefix("validation_full", full),
                **_prefix("oos", oos_stats),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen = _selected(frontier)
    chosen_policy = policy_by_name[str(chosen["policy"])]
    _, audit = _simulate(oos, chosen_policy, with_routes=True)
    audit.insert(0, "policy", str(chosen["policy"]))
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v92.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = frontier["policy"].eq(chosen["policy"]).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(
        RESULTS_DIR / "sequential_10m_symbol_time_feasibility_v92.csv",
        index=False,
        encoding="utf-8-sig",
    )

    report = [
        "# 严格10m分资产/时段门槛前沿 V92",
        "",
        "V92只在V80因果概率融合上调整初始候选门槛；补仓仍使用当前模型方向，最多5笔总尝试。",
        "候选策略由validation前后两段共同筛选，OOS只作审计；时段按UTC每4小时分块。",
        "",
        f"validation选择策略：`{chosen['policy']}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`sequential_10m_symbol_time_feasibility_v92.csv`；逐战役OOS：`signal_audit_selected_v92.csv`。",
        "",
        "该回测只能说明历史样本中的风险折中，不能保证未来每个战役五笔内命中。",
    ]
    (RESULTS_DIR / "REPORT_V92.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v92.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation first half + second half",
                "model": "V80 dyn_hist_exp14 75% + dyn_lgbm_exp14 25%",
                "gate": GATE,
                "retry_thresholds": RETRY_THRESHOLDS,
                "policies": list(POLICIES),
                "selected_policy": str(chosen["policy"]),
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
                "selected_policy": str(chosen["policy"]),
                "validation_first_half_failures": int(chosen["validation_first_half_failed_campaigns"]),
                "validation_second_half_failures": int(chosen["validation_second_half_failed_campaigns"]),
                "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]),
                "oos_orders_per_day": float(chosen["oos_orders_per_day"]),
                "oos_failed_campaigns": int(chosen["oos_failed_campaigns"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_first_accuracy": float(chosen["oos_first_accuracy"]),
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
