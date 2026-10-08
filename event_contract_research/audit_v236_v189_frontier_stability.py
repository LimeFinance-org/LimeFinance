#!/usr/bin/env python3
"""V236: reproducible stability audit of the frozen V189 candidate family.

This is not a new parameter search.  It replays all 42 predeclared V189
asset-switch/margin combinations on the earliest validation diagnostic and
the four chronological outer windows, then records the capacity and five-loss
frontier.  Its purpose is to make the hard boundary reproducible and to stop
reopening the same small family after local improvements.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v236"
TARGET_INITIAL_PER_DAY = 40.0
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
ALL_SEGMENTS = ("validation_first_early", *HOLDOUTS)
BASELINE_NAME = "any_after2_m0.06"


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early.reset_index(drop=True),
        "validation_first_late": late.reset_index(drop=True),
        "validation_second": segments["validation_second"].reset_index(drop=True),
        "old_oos": segments["old_oos"].reset_index(drop=True),
        "recent": segments["recent"].reset_index(drop=True),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    rows: list[dict] = []
    for config in v189.CONFIGS:
        for margin in v189.MARGINS:
            name = f"{config['name']}_m{float(margin):.2f}"
            stats_by_segment = {
                segment: v189._simulate(frames[segment], config, float(margin))[0]
                for segment in ALL_SEGMENTS
            }
            row = {
                "candidate": name,
                "mode": config["mode"],
                "positions": "/".join(str(int(item) + 2) for item in config["positions"]) or "none",
                "margin": float(margin),
            }
            for segment, stats in stats_by_segment.items():
                row[f"{segment}_initial_signals_per_day"] = float(stats["initial_signals_per_day"])
                row[f"{segment}_failed_campaigns"] = int(stats["failed_campaigns"])
                row[f"{segment}_incomplete_campaigns"] = int(stats["incomplete_campaigns"])
                row[f"{segment}_first_accuracy"] = float(stats["first_accuracy"])
            row["min_capacity_all_segments_per_day"] = min(
                row[f"{segment}_initial_signals_per_day"] for segment in ALL_SEGMENTS
            )
            row["max_failed_all_segments"] = max(
                row[f"{segment}_failed_campaigns"] for segment in ALL_SEGMENTS
            )
            row["sum_failed_all_segments"] = sum(
                row[f"{segment}_failed_campaigns"] for segment in ALL_SEGMENTS
            )
            row["max_incomplete_all_segments"] = max(
                row[f"{segment}_incomplete_campaigns"] for segment in ALL_SEGMENTS
            )
            row["outer_min_capacity_per_day"] = min(
                row[f"{segment}_initial_signals_per_day"] for segment in HOLDOUTS
            )
            row["outer_max_failed_campaigns"] = max(
                row[f"{segment}_failed_campaigns"] for segment in HOLDOUTS
            )
            row["outer_sum_failed_campaigns"] = sum(
                row[f"{segment}_failed_campaigns"] for segment in HOLDOUTS
            )
            row["outer_max_incomplete_campaigns"] = max(
                row[f"{segment}_incomplete_campaigns"] for segment in HOLDOUTS
            )
            row["outer_capacity_ok"] = int(
                row["outer_min_capacity_per_day"] >= TARGET_INITIAL_PER_DAY
            )
            row["outer_zero_five_loss"] = int(row["outer_max_failed_campaigns"] == 0)
            row["outer_hard_target_ok"] = int(
                row["outer_capacity_ok"] and row["outer_zero_five_loss"]
            )
            rows.append(row)

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["candidate"].eq(BASELINE_NAME)].iloc[0]
    frontier["outer_no_worse_risk_vs_v189"] = (
        frontier["outer_max_failed_campaigns"] <= float(baseline["outer_max_failed_campaigns"])
    ).astype(int) & (
        frontier["outer_max_incomplete_campaigns"]
        <= float(baseline["outer_max_incomplete_campaigns"])
    ).astype(int)
    frontier["outer_strict_risk_improvement_vs_v189"] = (
        frontier["outer_sum_failed_campaigns"] < float(baseline["outer_sum_failed_campaigns"])
    ).astype(int)
    frontier["selected_v189"] = frontier["candidate"].eq(BASELINE_NAME).astype(int)
    frontier = frontier.sort_values(
        ["outer_hard_target_ok", "outer_capacity_ok", "outer_max_failed_campaigns", "outer_sum_failed_campaigns", "outer_min_capacity_per_day"],
        ascending=[False, False, True, True, False],
    ).reset_index(drop=True)
    frontier.to_csv(
        RESULTS_DIR / "v189_frontier_stability_v236.csv",
        index=False,
        encoding="utf-8-sig",
    )

    capacity_pool = frontier[frontier["outer_capacity_ok"].eq(1)]
    hard_target_count = int(frontier["outer_hard_target_ok"].sum())
    metadata = {
        "candidate_count": int(len(frontier)),
        "all_segments": list(ALL_SEGMENTS),
        "holdouts": list(HOLDOUTS),
        "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
        "base_candidate": BASELINE_NAME,
        "outer_capacity_candidate_count": int(len(capacity_pool)),
        "outer_hard_target_candidate_count": hard_target_count,
        "max_total_attempts": 5,
        "max_topups": 4,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
    }
    (RESULTS_DIR / "run_metadata_v236.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    best = frontier.iloc[0]
    report = [
        "# V189 42项候选族稳定性审计 V236",
        "",
        "V236不新增参数，只复跑V189预先声明的7种资产切换位置/范围与6档分差，共42个候选；validation_first最早半段仅作诊断，validation后半、validation_second、old OOS、recent为外层窗口。",
        f"外层容量≥40/天的候选数：`{len(capacity_pool)}`；外层四段零五错候选数：`{hard_target_count}`；外层前沿首位：`{best['candidate']}`。",
        "",
        frontier[[
            "candidate", "outer_min_capacity_per_day", "outer_max_failed_campaigns",
            "outer_sum_failed_campaigns", "outer_max_incomplete_campaigns",
            "outer_capacity_ok", "outer_zero_five_loss", "outer_hard_target_ok",
        ]].head(20).to_markdown(index=False, floatfmt=".4f"),
        "",
        "该审计只用于确认边界，不把任何短窗口零失败结果升级为实盘规则。",
    ]
    (RESULTS_DIR / "REPORT_V236.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "candidate_count": int(len(frontier)),
                "outer_capacity_candidate_count": int(len(capacity_pool)),
                "outer_hard_target_candidate_count": hard_target_count,
                "best_outer_candidate": str(best["candidate"]),
                "best_outer_min_capacity_per_day": float(best["outer_min_capacity_per_day"]),
                "best_outer_max_failed_campaigns": int(best["outer_max_failed_campaigns"]),
                "best_outer_sum_failed_campaigns": int(best["outer_sum_failed_campaigns"]),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
