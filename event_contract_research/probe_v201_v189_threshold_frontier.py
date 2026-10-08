#!/usr/bin/env python3
"""V201: precision-capacity frontier with the frozen V189 route.

This is a direct feasibility audit rather than a new predictive model.  The
V189 ``any_after2`` retry route, margin, fallback, settlement ordering and
five-total-attempt controller are frozen.  Only the two initial p_correct
thresholds are varied on a small predeclared grid.  The purpose is to locate
the best honest single-signal accuracy that still has at least 40 initial
campaigns/day, and to check whether that region can have zero five-loss
campaigns.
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
import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v201"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
BTC_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58)
ETH_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58)


def _frames() -> dict[str, pd.DataFrame]:
    base = v173._load_segments()
    early, late = v92._split_validation(base["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": base["validation_second"],
        "old_oos": base["old_oos"],
        "recent": base["recent"],
    }


def _policy(btc: float, eth: float) -> dict:
    policy = dict(v162.POLICY)
    policy["initial_thresholds"] = {"BTCUSDT": float(btc), "ETHUSDT": float(eth)}
    return policy


def _prepare(frame: pd.DataFrame, btc: float, eth: float) -> dict:
    prepared = v92._prepare(frame, _policy(btc, eth))
    initial, fallback_times = v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate(frame: pd.DataFrame, btc: float, eth: float) -> dict:
    config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _prepare(current, btc, eth)
    try:
        stats, _ = v189._simulate(frame, config, 0.06)
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _frames()
    rows: list[dict] = []
    for btc in BTC_THRESHOLDS:
        for eth in ETH_THRESHOLDS:
            row = {"btc_threshold": btc, "eth_threshold": eth}
            for segment, frame in frames.items():
                row.update(_prefix(segment, _simulate(frame, btc, eth)))
            rows.append(row)
    frontier = pd.DataFrame(rows)
    capacity_columns = [f"{name}_initial_signals_per_day" for name in HOLDOUTS]
    failure_columns = [f"{name}_failed_campaigns" for name in HOLDOUTS]
    frontier["capacity_ok_all_holdouts"] = frontier[capacity_columns].ge(TARGET_INITIAL_PER_DAY).all(axis=1).astype(int)
    frontier["zero_five_loss_all_holdouts"] = frontier[failure_columns].eq(0).all(axis=1).astype(int)
    frontier["worst_failed_campaigns"] = frontier[failure_columns].max(axis=1)
    frontier["sum_failed_campaigns"] = frontier[failure_columns].sum(axis=1)
    frontier["min_initial_signals_per_day"] = frontier[capacity_columns].min(axis=1)
    frontier["min_first_accuracy"] = frontier[[f"{name}_first_accuracy" for name in HOLDOUTS]].min(axis=1)
    frontier["max_first_accuracy"] = frontier[[f"{name}_first_accuracy" for name in HOLDOUTS]].max(axis=1)
    current = frontier[(frontier["btc_threshold"].eq(0.54)) & (frontier["eth_threshold"].eq(0.52))].iloc[0]
    feasible = frontier[frontier["capacity_ok_all_holdouts"].eq(1)].copy()
    selected = feasible.sort_values(
        ["worst_failed_campaigns", "sum_failed_campaigns", "min_first_accuracy", "min_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0] if not feasible.empty else frontier.sort_values(
        ["worst_failed_campaigns", "sum_failed_campaigns", "min_initial_signals_per_day"],
        ascending=[True, True, False],
    ).iloc[0]
    frontier["selected_on_frontier"] = (
        frontier["btc_threshold"].eq(float(selected["btc_threshold"]))
        & frontier["eth_threshold"].eq(float(selected["eth_threshold"]))
    ).astype(int)
    frontier["current_v189"] = (
        frontier["btc_threshold"].eq(0.54) & frontier["eth_threshold"].eq(0.52)
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "threshold_frontier_v201.csv", index=False, encoding="utf-8-sig")
    summary = pd.DataFrame(
        [
            {"candidate": "selected_capacity_frontier", **selected.to_dict()},
            {"candidate": "current_v189", **current.to_dict()},
        ]
    )
    summary.to_csv(RESULTS_DIR / "selected_summary_v201.csv", index=False, encoding="utf-8-sig")
    zero_capacity_count = int(frontier["capacity_ok_all_holdouts"].eq(1).sum())
    zero_both_count = int(
        frontier["capacity_ok_all_holdouts"].eq(1).astype(bool)
        .where(frontier["zero_five_loss_all_holdouts"].eq(1), False)
        .sum()
    )
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "base_route": "V189 any_after2 margin 0.06",
        "btc_thresholds": list(BTC_THRESHOLDS),
        "eth_thresholds": list(ETH_THRESHOLDS),
        "capacity_feasible_count": zero_capacity_count,
        "capacity_and_zero_failure_count": zero_both_count,
        "selected": {"btc_threshold": float(selected["btc_threshold"]), "eth_threshold": float(selected["eth_threshold"])},
    }
    (RESULTS_DIR / "run_metadata_v201.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report = [
        "# 严格10m V189精度—容量门槛前沿 V201",
        "",
        "只改变BTCUSDT/ETHUSDT初始p_correct门槛；V189补仓路线、等待结算、单槽一单和最多5次总尝试全部冻结。",
        f"所有四个留出窗口容量≥40/天的组合数：`{zero_capacity_count}`；同时四段五笔全错为0的组合数：`{zero_both_count}`。",
        f"前沿选择：BTC=`{float(selected['btc_threshold']):.2f}`，ETH=`{float(selected['eth_threshold']):.2f}`；该前沿用于定位可行上限，不自动替换V189。",
        "",
        summary.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整网格见 `threshold_frontier_v201.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V201.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "capacity_feasible_count": zero_capacity_count,
                "capacity_and_zero_failure_count": zero_both_count,
                "selected": {"btc_threshold": float(selected["btc_threshold"]), "eth_threshold": float(selected["eth_threshold"])},
                "current": {"btc_threshold": 0.54, "eth_threshold": 0.52, "worst_failures": int(current["worst_failed_campaigns"])},
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
