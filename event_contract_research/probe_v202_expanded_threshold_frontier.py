#!/usr/bin/env python3
"""Persist the expanded 0.50--0.66 V189 threshold frontier.

V201 saved the lower 0.50--0.58 grid.  V202 stores the same frozen V189
simulation on the expanded 9x9 grid used for the capacity/failure boundary
audit, without changing or promoting an execution rule.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v201_v189_threshold_frontier as v201  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v202"
LEVELS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64, 0.66)
HOLDOUTS = v201.HOLDOUTS


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()
    rows: list[dict] = []
    for btc in LEVELS:
        for eth in LEVELS:
            row = {"btc_threshold": btc, "eth_threshold": eth}
            for segment in HOLDOUTS:
                stats = v201._simulate(frames[segment], btc, eth)
                for key, value in stats.items():
                    row[f"{segment}_{key}"] = value
            rows.append(row)
    frontier = pd.DataFrame(rows)
    cap_cols = [f"{segment}_initial_signals_per_day" for segment in HOLDOUTS]
    fail_cols = [f"{segment}_failed_campaigns" for segment in HOLDOUTS]
    first_cols = [f"{segment}_first_accuracy" for segment in HOLDOUTS]
    frontier["capacity_ok_all_holdouts"] = frontier[cap_cols].ge(40.0).all(axis=1).astype(int)
    frontier["zero_five_loss_all_holdouts"] = frontier[fail_cols].eq(0).all(axis=1).astype(int)
    frontier["worst_failed_campaigns"] = frontier[fail_cols].max(axis=1)
    frontier["sum_failed_campaigns"] = frontier[fail_cols].sum(axis=1)
    frontier["min_initial_signals_per_day"] = frontier[cap_cols].min(axis=1)
    frontier["min_first_accuracy"] = frontier[first_cols].min(axis=1)
    frontier["max_first_accuracy"] = frontier[first_cols].max(axis=1)
    feasible = frontier[frontier["capacity_ok_all_holdouts"].eq(1)].copy()
    selected = feasible.sort_values(
        ["worst_failed_campaigns", "sum_failed_campaigns", "min_first_accuracy", "min_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0] if not feasible.empty else frontier.sort_values(
        ["worst_failed_campaigns", "sum_failed_campaigns", "min_initial_signals_per_day"],
        ascending=[True, True, False],
    ).iloc[0]
    frontier["selected_capacity_frontier"] = (
        frontier["btc_threshold"].eq(float(selected["btc_threshold"]))
        & frontier["eth_threshold"].eq(float(selected["eth_threshold"]))
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "expanded_threshold_frontier_v202.csv", index=False, encoding="utf-8-sig")
    zero_capacity = int(frontier["capacity_ok_all_holdouts"].sum())
    zero_both = int((frontier["capacity_ok_all_holdouts"].eq(1) & frontier["zero_five_loss_all_holdouts"].eq(1)).sum())
    summary = pd.DataFrame([{
        "selected_btc_threshold": float(selected["btc_threshold"]),
        "selected_eth_threshold": float(selected["eth_threshold"]),
        "capacity_feasible_count": zero_capacity,
        "capacity_and_zero_failure_count": zero_both,
        "selected_worst_failed_campaigns": int(selected["worst_failed_campaigns"]),
        "selected_sum_failed_campaigns": int(selected["sum_failed_campaigns"]),
        "selected_min_initial_signals_per_day": float(selected["min_initial_signals_per_day"]),
        "selected_min_first_accuracy": float(selected["min_first_accuracy"]),
    }])
    summary.to_csv(RESULTS_DIR / "expanded_threshold_summary_v202.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "levels": list(LEVELS),
        "grid_rows": len(frontier),
        "capacity_feasible_count": zero_capacity,
        "capacity_and_zero_failure_count": zero_both,
        "selected": summary.iloc[0].to_dict(),
        "promoted": "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v202.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 严格10m V189扩展精度—容量边界 V202",
        "",
        "V202将V201的门槛网格扩展到BTC/ETH各0.50--0.66，共81格；V189补仓路由、单槽一单、等待结算和最多5次总尝试冻结。",
        f"四段容量≥40/天组合数：`{zero_capacity}`；同时四段零五错组合数：`{zero_both}`。",
        f"容量前沿选择BTC=`{float(selected['btc_threshold']):.2f}`、ETH=`{float(selected['eth_threshold']):.2f}`，最坏五错=`{int(selected['worst_failed_campaigns'])}`，不作为执行升级。",
        "",
        summary.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整81格结果见 `expanded_threshold_frontier_v202.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V202.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", **summary.iloc[0].to_dict()}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
