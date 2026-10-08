#!/usr/bin/env python3
"""V175: nested chronological test for the V173/V174 asset route.

The candidate family is fixed before the nested audit: four simple retry
routes and three score thresholds. The earliest half of validation_first is
used only to select one configuration. The later half of validation_first,
validation_second, old OOS and recent are untouched holdouts. The selected
configuration must preserve V167 capacity and not increase failure or
incomplete counts on every holdout.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import probe_v173_asset_diversity_retry as v173  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v175"
THRESHOLDS = (0.60, 0.61, 0.62)
ROUTE_NAMES = (
    "baseline_v167",
    "current_then_alternate",
    "current_then_alternate_eth",
    "current_then_alternate_btc",
)
HOLDOUTS = (
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
TARGET_INITIAL_PER_DAY = 40.0


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _set_threshold(value: float) -> None:
    v166.FALLBACK_MIN_SCORE = float(value)
    v166.FALLBACK_MIN_MARGIN = 0.08


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    base = v173._load_segments()
    early, late = v173.v92._split_validation(base["validation_first"])
    holdout_frames = {
        "validation_first_late": late,
        "validation_second": base["validation_second"],
        "old_oos": base["old_oos"],
        "recent": base["recent"],
    }
    original_score = v166.FALLBACK_MIN_SCORE
    original_margin = v166.FALLBACK_MIN_MARGIN
    inner_rows: list[dict] = []
    outer_rows: list[dict] = []
    try:
        for route_name in ROUTE_NAMES:
            for threshold in THRESHOLDS:
                _set_threshold(threshold)
                inner_stats, _ = v173._simulate(
                    early, v173.ROUTES[route_name]
                )
                inner_rows.append(
                    {
                        "route": route_name,
                        "fallback_min_score": threshold,
                        **_prefix("selection", inner_stats),
                    }
                )
        inner = pd.DataFrame(inner_rows)
        eligible = inner[
            inner["selection_initial_signals_per_day"].ge(
                TARGET_INITIAL_PER_DAY
            )
        ].copy()
        pool = eligible if not eligible.empty else inner.copy()
        selected = pool.sort_values(
            [
                "selection_failed_campaigns",
                "selection_incomplete_campaigns",
                "selection_first_accuracy",
                "selection_initial_signals_per_day",
            ],
            ascending=[True, True, False, False],
        ).iloc[0]
        selected_route = str(selected["route"])
        selected_threshold = float(selected["fallback_min_score"])

        for name, frame in holdout_frames.items():
            _set_threshold(0.62)
            baseline_stats, _ = v173._simulate(
                frame, v173.ROUTES["baseline_v167"]
            )
            _set_threshold(selected_threshold)
            candidate_stats, _ = v173._simulate(
                frame, v173.ROUTES[selected_route]
            )
            outer_rows.append(
                {
                    "route": selected_route,
                    "fallback_min_score": selected_threshold,
                    "holdout": name,
                    **_prefix("candidate", candidate_stats),
                    **_prefix("baseline", baseline_stats),
                }
            )
    finally:
        v166.FALLBACK_MIN_SCORE = original_score
        v166.FALLBACK_MIN_MARGIN = original_margin

    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(
        outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    no_worse = bool(
        (
            outer["candidate_failed_campaigns"]
            <= outer["baseline_failed_campaigns"]
        ).all()
        and (
            outer["candidate_incomplete_campaigns"]
            <= outer["baseline_incomplete_campaigns"]
        ).all()
    )
    strict = bool(
        (
            (outer["candidate_failed_campaigns"] < outer["baseline_failed_campaigns"])
            | (
                outer["candidate_incomplete_campaigns"]
                < outer["baseline_incomplete_campaigns"]
            )
        ).any()
    )
    guard = bool(capacity_ok and no_worse and strict)
    inner["selected"] = (
        inner["route"].eq(selected_route)
        & inner["fallback_min_score"].eq(selected_threshold)
    ).astype(int)
    inner.to_csv(
        RESULTS_DIR / "nested_selection_frontier_v175.csv",
        index=False,
        encoding="utf-8-sig",
    )
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["promoted"] = int(guard)
    outer.to_csv(
        RESULTS_DIR / "nested_holdout_comparison_v175.csv",
        index=False,
        encoding="utf-8-sig",
    )
    report = [
        "# 嵌套时间验证的跨资产补仓探针 V175",
        "",
        "候选族固定为4条低复杂度补仓路线×3个单资产首单回退门槛；只用validation_first的更早半段选择，validation_first后半段、validation_second、旧OOS和最新窗口完全留出。",
        f"选择结果：route=`{selected_route}`，fallback_min_score=`{selected_threshold:.2f}`；选择段可行组合数：`{len(eligible)}`。",
        f"留出容量：`{capacity_ok}`；留出失败/未完成不增加：`{no_worse}`；留出严格改善：`{strict}`；外层保护：`{'PASS' if guard else 'FAIL'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "只有嵌套留出保护PASS才允许替换V167；否则V174的全样本正结果只作为探索记录，不作为可执行优化。",
    ]
    (RESULTS_DIR / "REPORT_V175.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(f"selected={selected_route} threshold={selected_threshold:.2f}")
    print(outer.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
