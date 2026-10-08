#!/usr/bin/env python3
"""V174: capacity guard around the only promising V173 route.

V173's current_then_alternate_eth route reduced old/recent five-loss
campaigns but missed the 40/day old-OOS capacity line by a tiny amount.
V174 predeclares only two lower V166 single-asset fallback score thresholds;
the margin, route, retry threshold and execution semantics remain fixed.
This is a guard test, not a threshold search.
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


RESULTS_DIR = MODULE_DIR / "results_v174"
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
ROUTE_NAME = "current_then_alternate_eth"
SCORE_THRESHOLDS = (0.60, 0.61, 0.62)
FIXED_MARGIN = 0.08
TARGET_INITIAL_PER_DAY = 40.0


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v173._load_segments()
    original_score = v166.FALLBACK_MIN_SCORE
    original_margin = v166.FALLBACK_MIN_MARGIN
    rows: list[dict] = []
    try:
        for score_threshold in SCORE_THRESHOLDS:
            v166.FALLBACK_MIN_SCORE = float(score_threshold)
            v166.FALLBACK_MIN_MARGIN = FIXED_MARGIN
            row = {
                "configuration": f"{ROUTE_NAME}_fallback_{score_threshold:.2f}",
                "fallback_min_score": score_threshold,
                "fallback_min_margin": FIXED_MARGIN,
            }
            for segment in SEGMENTS:
                stats, _ = v173._simulate(
                    segments[segment], v173.ROUTES[ROUTE_NAME]
                )
                row.update(_prefix(segment, stats))
            rows.append(row)
    finally:
        v166.FALLBACK_MIN_SCORE = original_score
        v166.FALLBACK_MIN_MARGIN = original_margin

    # Exact V167 baseline at its frozen .62/.08 fallback rule.
    v166.FALLBACK_MIN_SCORE = 0.62
    v166.FALLBACK_MIN_MARGIN = FIXED_MARGIN
    baseline_row = {
        "configuration": "v167_frozen_baseline",
        "fallback_min_score": 0.62,
        "fallback_min_margin": FIXED_MARGIN,
    }
    for segment in SEGMENTS:
        stats, _ = v173._simulate(
            segments[segment], v173.ROUTES["baseline_v167"]
        )
        baseline_row.update(_prefix(segment, stats))
    rows.append(baseline_row)
    v166.FALLBACK_MIN_SCORE = original_score
    v166.FALLBACK_MIN_MARGIN = original_margin

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["configuration"].eq("v167_frozen_baseline")].iloc[0]
    candidate_mask = frontier["configuration"].ne("v167_frozen_baseline")
    frontier["capacity_ok"] = frontier.apply(
        lambda row: int(
            all(
                row[f"{segment}_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
                for segment in SEGMENTS
            )
        ),
        axis=1,
    )
    frontier["no_worse"] = frontier.apply(
        lambda row: int(
            all(
                row[f"{segment}_{metric}"]
                <= baseline[f"{segment}_{metric}"]
                for segment in SEGMENTS
                for metric in ("failed_campaigns", "incomplete_campaigns")
            )
        ),
        axis=1,
    )
    frontier["strict_improvement"] = frontier.apply(
        lambda row: int(
            any(
                row[f"{segment}_{metric}"]
                < baseline[f"{segment}_{metric}"]
                for segment in SEGMENTS
                for metric in ("failed_campaigns", "incomplete_campaigns")
            )
        ),
        axis=1,
    )
    frontier["promoted"] = (
        candidate_mask
        & frontier["capacity_ok"].eq(1)
        & frontier["no_worse"].eq(1)
        & frontier["strict_improvement"].eq(1)
    ).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "route_capacity_frontier_v174.csv",
        index=False,
        encoding="utf-8-sig",
    )
    promoted = frontier[frontier["promoted"].eq(1)]
    report = [
        "# V173路线容量补回探针 V174",
        "",
        "只复核V173的 `current_then_alternate_eth`：首单和补仓结构固定，只把V166单资产首单回退分数门槛预先限定为0.60/0.61/0.62，差值门槛固定0.08。",
        f"通过四段容量、失败保护且有严格改善的组合数：`{len(promoted)}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "若没有组合同时通过，继续保留V167，不把接近40/天的局部结果当成达标。",
    ]
    (RESULTS_DIR / "REPORT_V174.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(frontier.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
