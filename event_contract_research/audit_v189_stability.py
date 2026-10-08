#!/usr/bin/env python3
"""Reproduce V189's full-window and all-candidate holdout audit.

This is separate from the V189 selector so the selection rule remains fixed
and the broader stability table cannot silently become a new tuning step.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v189_asset_switch_margin as v189  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v189"
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
FULL_SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
SELECTED_NAME = "any_after2_m0.06"


def _config_and_margin(name: str) -> tuple[dict, float]:
    base_name, margin_text = name.rsplit("_m", 1)
    config = next(item for item in v189.CONFIGS if item["name"] == base_name)
    return config, float(margin_text)


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _integrity_checks(audit_frames: dict[str, pd.DataFrame]) -> dict[str, object]:
    """Verify the execution constraints from the emitted campaign rows."""

    all_slots: list[pd.Timestamp] = []
    max_attempts = 0
    max_topups = 0
    monotone_10m = True
    attempt_counts_ok = True
    for audit in audit_frames.values():
        if audit.empty:
            continue
        max_attempts = max(max_attempts, int(audit["attempts_used"].max()))
        max_topups = max(max_topups, int(audit["topups_used"].max()))
        attempt_counts_ok = attempt_counts_ok and bool(
            audit["attempts_used"].between(1, 5).all()
            and audit["topups_used"].between(0, 4).all()
            and (audit["topups_used"] == audit["attempts_used"] - 1).all()
        )
        for raw_times in audit["route_times"].fillna(""):
            times = [
                pd.to_datetime(item, utc=True)
                for item in str(raw_times).split(";")
                if item
            ]
            all_slots.extend(times)
            if len(times) > 1:
                deltas = pd.Series(times).diff().dropna().dt.total_seconds()
                monotone_10m = monotone_10m and bool(
                    (deltas >= 600).all() and (deltas % 600 == 0).all()
                )
    slot_series = pd.Series(all_slots, dtype="datetime64[ns, UTC]")
    one_order_per_slot = not slot_series.duplicated().any()
    return {
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "attempt_count_limits_ok": bool(attempt_counts_ok),
        "route_times_monotone_on_10m_grid": bool(monotone_10m),
        "one_order_per_10m_slot": bool(one_order_per_slot),
        "integrity_pass": bool(
            max_attempts <= 5
            and max_topups <= 4
            and attempt_counts_ok
            and monotone_10m
            and one_order_per_slot
        ),
    }


def _signal_accuracy_summary(audit_frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Create descriptive, post-hoc single-signal accuracy buckets."""

    rows: list[pd.DataFrame] = []
    labels = ("<0.55", "0.55-0.60", "0.60-0.65", "0.65-0.70", ">=0.70")
    bins = [-float("inf"), 0.55, 0.60, 0.65, 0.70, float("inf")]
    for segment, audit in audit_frames.items():
        if audit.empty:
            continue
        frame = audit[["initial_symbol", "initial_p_correct", "first_correct"]].copy()
        frame["segment"] = segment
        frame["score_bucket"] = pd.cut(
            frame["initial_p_correct"], bins=bins, labels=labels, right=False
        )
        grouped = (
            frame.groupby(["segment", "initial_symbol", "score_bucket"], observed=False)
            .agg(
                signals=("first_correct", "size"),
                first_correct=("first_correct", "sum"),
                avg_initial_p_correct=("initial_p_correct", "mean"),
            )
            .reset_index()
        )
        grouped["first_accuracy"] = grouped["first_correct"] / grouped["signals"]
        rows.append(grouped)
    if not rows:
        return pd.DataFrame(
            columns=[
                "segment",
                "initial_symbol",
                "score_bucket",
                "signals",
                "first_correct",
                "avg_initial_p_correct",
                "first_accuracy",
            ]
        )
    return pd.concat(rows, ignore_index=True)


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v189.v173._load_segments()
    validation_first_late = v189.v173.v92._split_validation(
        segments["validation_first"]
    )[1]
    holdout_frames = {
        "validation_first_late": validation_first_late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }

    baseline_config, baseline_margin = _config_and_margin("baseline_v167_m0.00")
    frontier_rows: list[dict] = []
    for config in v189.CONFIGS:
        for margin in v189.MARGINS:
            name = v189._config_name(config, margin)
            row = {"candidate": name, "mode": config["mode"], "margin": margin}
            for holdout, frame in holdout_frames.items():
                stats, _ = v189._simulate(frame, config, margin)
                row.update(
                    {
                        f"{holdout}_fail": stats["failed_campaigns"],
                        f"{holdout}_cap": stats["initial_signals_per_day"],
                        f"{holdout}_first": stats["first_accuracy"],
                        f"{holdout}_pnl": stats["recovery_stake_pnl"],
                        f"{holdout}_alt": stats.get("alternate_orders", 0),
                    }
                )
            frontier_rows.append(row)

    frontier = pd.DataFrame(frontier_rows)
    baseline_row = frontier[frontier["candidate"].eq("baseline_v167_m0.00")].iloc[0]
    for holdout in HOLDOUTS:
        frontier[f"{holdout}_no_worse"] = (
            frontier[f"{holdout}_fail"].le(baseline_row[f"{holdout}_fail"])
            & frontier[f"{holdout}_cap"].ge(v189.TARGET_INITIAL_PER_DAY)
        ).astype(int)
    frontier["all_holdout_guard"] = frontier[
        [f"{holdout}_no_worse" for holdout in HOLDOUTS]
    ].all(axis=1).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "holdout_frontier_v189.csv", index=False, encoding="utf-8-sig"
    )

    selected_config, selected_margin = _config_and_margin(SELECTED_NAME)
    full_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for segment in FULL_SEGMENTS:
        baseline_stats, _ = v189._simulate(
            segments[segment], baseline_config, baseline_margin
        )
        selected_stats, selected_audit = v189._simulate(
            segments[segment], selected_config, selected_margin
        )
        selected_audit.insert(0, "configuration", SELECTED_NAME)
        selected_audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v189.csv",
            index=False,
            encoding="utf-8-sig",
        )
        audits[segment] = selected_audit
        full_rows.append(
            {
                "segment": segment,
                "candidate": SELECTED_NAME,
                **_prefixed("candidate", selected_stats),
                **_prefixed("baseline", baseline_stats),
            }
        )
    full = pd.DataFrame(full_rows)
    full.to_csv(
        RESULTS_DIR / "full_window_comparison_v189.csv",
        index=False,
        encoding="utf-8-sig",
    )
    integrity = _integrity_checks(audits)
    signal_summary = _signal_accuracy_summary(audits)
    signal_summary.to_csv(
        RESULTS_DIR / "signal_accuracy_summary_v189.csv",
        index=False,
        encoding="utf-8-sig",
    )
    integrity_status = "PASS" if integrity["integrity_pass"] else "FAIL"
    duplicate_slot_status = not integrity["one_order_per_10m_slot"]

    summary = full[
        [
            "segment",
            "candidate_initial_signals_per_day",
            "candidate_first_accuracy",
            "candidate_failed_campaigns",
            "candidate_recovery_accuracy",
            "candidate_recovery_stake_pnl",
            "candidate_max_attempts",
            "candidate_max_topups",
            "candidate_incomplete_campaigns",
            "baseline_initial_signals_per_day",
            "baseline_first_accuracy",
            "baseline_failed_campaigns",
        ]
    ]
    report_path = RESULTS_DIR / "STABILITY_AUDIT_V189.md"
    report_path.write_text(
        "\n".join(
            [
                "# V189 稳定性审计",
                "",
                "V189 选择结果固定为 `any_after2_m0.06`；本文件不重新选择参数，只复核 42 个预声明候选的四个留出窗口和选中候选的完整窗口。",
                "",
                f"四个留出窗口中满足容量且失败不增加的候选数：`{int(frontier['all_holdout_guard'].sum())}`；其中基线也计入该数字。",
                "",
                summary.to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整候选留出前沿：`holdout_frontier_v189.csv`；完整窗口比较：`full_window_comparison_v189.csv`；逐战役审计：`signal_audit_*_v189.csv`；单信号分档汇总：`signal_accuracy_summary_v189.csv`。",
                "",
                f"执行约束机器校验：`{integrity_status}`；最大 attempts=`{integrity['max_attempts']}`，最大 topups=`{integrity['max_topups']}`，单 10m 槽位重复下单=`{duplicate_slot_status}`。",
                "",
                "该候选仍有五笔全错战役，不能宣称五笔内100%或未来保证。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "stability_metadata_v189.json").write_text(
        json.dumps(
            {
                "selected_candidate": SELECTED_NAME,
                "margins": list(v189.MARGINS),
                "configs": list(v189.CONFIGS),
                "holdouts": list(HOLDOUTS),
                "full_segments": list(FULL_SEGMENTS),
                "all_holdout_guard_count_including_baseline": int(
                    frontier["all_holdout_guard"].sum()
                ),
                "integrity": integrity,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(summary.to_string(index=False), flush=True)
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": SELECTED_NAME,
                "all_holdout_guard_count_including_baseline": int(
                    frontier["all_holdout_guard"].sum()
                ),
                "integrity": integrity,
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
