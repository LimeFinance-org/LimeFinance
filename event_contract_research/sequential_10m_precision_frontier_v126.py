#!/usr/bin/env python3
"""V126: predeclared precision/capacity frontier for the frozen V93 model.

This is not another model search.  It measures the unavoidable trade-off
between stricter confidence thresholds and signal capacity under the exact
V93 execution controller: BTCUSDT/ETHUSDT only, 10m events, one global order
at a time, a settled result before the next order, and at most five total
attempts.  Initial and retry threshold lifts are declared before evaluation.

Validation is split chronologically in two.  The old OOS and newest
independent window are audits only.  A candidate is called ``safe_frontier``
only if both validation halves, old OOS, and recent data all have zero
five-wrong campaigns; this label describes the observed sample, not a future
guarantee.
"""

from __future__ import annotations

import copy
import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v126"
TARGET_INITIAL_PER_DAY = 40.0
INITIAL_LIFTS = (0.00, 0.02, 0.04, 0.06, 0.08, 0.10, 0.12)
RETRY_LIFTS = (0.00, 0.02, 0.04, 0.06, 0.08, 0.10, 0.12)
BASE_POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _compact(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output[
        [
            "event_time",
            "symbol",
            "label",
            "cross_return_diff_48",
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_segments() -> dict[str, pd.DataFrame]:
    validation_components, old_components = v77._load()
    validation = _compact(
        v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
    )
    old_oos = _compact(
        v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
    )
    recent = _compact(
        pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"])
    )
    validation_first, validation_second = v92._split_validation(validation)
    return {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation": validation,
        "old_oos": old_oos,
        "recent": recent,
    }


def _policy(initial_lift: float) -> dict:
    policy = copy.deepcopy(BASE_POLICY)
    policy["name"] = f"v126_i+{initial_lift:.2f}"
    policy["initial_thresholds"] = {
        symbol: float(value) + float(initial_lift)
        for symbol, value in BASE_POLICY["initial_thresholds"].items()
    }
    policy["adjustments"] = [
        {
            **adjustment,
            "delta": float(adjustment["delta"]),
        }
        for adjustment in BASE_POLICY["adjustments"]
    ]
    return policy


def _stats(frame: pd.DataFrame, policy: dict, retry_lift: float) -> dict:
    previous_retry = v92.RETRY_THRESHOLDS
    previous_gate = v92.GATE
    v92.RETRY_THRESHOLDS = {
        "BTCUSDT": 0.54 + float(retry_lift),
        "ETHUSDT": 0.54 + float(retry_lift),
    }
    v92.GATE = "symbol_same_direction"
    try:
        stats, _ = v92._simulate(frame, policy, with_routes=False)
        return stats
    finally:
        v92.RETRY_THRESHOLDS = previous_retry
        v92.GATE = previous_gate


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    rows: list[dict] = []
    for initial_lift in INITIAL_LIFTS:
        policy = _policy(initial_lift)
        for retry_lift in RETRY_LIFTS:
            row = {
                "initial_lift": initial_lift,
                "retry_lift": retry_lift,
                "policy": policy["name"],
            }
            for segment, frame in segments.items():
                stats = _stats(frame, policy, retry_lift)
                prefix = segment
                for key, value in stats.items():
                    row[f"{prefix}_{key}"] = value
            row["validation_capacity_pass"] = int(
                row["validation_first_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
                and row["validation_second_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
            )
            row["all_capacity_pass"] = int(
                all(
                    row[f"{segment}_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
                    for segment in ("validation_first", "validation_second", "old_oos", "recent")
                )
            )
            row["all_zero_failure_observed"] = int(
                all(
                    row[f"{segment}_failed_campaigns"] == 0
                    for segment in ("validation_first", "validation_second", "old_oos", "recent")
                )
            )
            row["safe_frontier"] = int(row["all_capacity_pass"] and row["all_zero_failure_observed"])
            rows.append(row)

    frontier = pd.DataFrame(rows)
    frontier = frontier.sort_values(
        ["safe_frontier", "all_zero_failure_observed", "all_capacity_pass", "recent_failed_campaigns", "old_oos_failed_campaigns", "recent_initial_signals_per_day"],
        ascending=[False, False, False, True, True, False],
    ).reset_index(drop=True)
    frontier.to_csv(RESULTS_DIR / "precision_capacity_frontier_v126.csv", index=False, encoding="utf-8-sig")

    safe = frontier[frontier["safe_frontier"].eq(1)]
    zero_observed = frontier[frontier["all_zero_failure_observed"].eq(1)]
    capacity_zero_observed = zero_observed[zero_observed["all_capacity_pass"].eq(1)]
    highest_capacity_zero = (
        zero_observed.sort_values("recent_initial_signals_per_day", ascending=False).iloc[0]
        if not zero_observed.empty
        else None
    )

    report = [
        "# 严格10m单笔准确率/容量前沿 V126",
        "",
        "V126冻结V93方向模型，只抬高初始和补仓门槛；所有候选均使用同一单线程、等结算、最多5笔控制器。",
        "验证前后两段用于检查容量，旧OOS和最新独立窗口只作审计。`all_zero_failure_observed`是四段样本均无五连错，不代表未来保证。",
        "",
        f"预先声明组合数：{len(frontier)}；四段均零失败：{len(zero_observed)}；四段同时零失败且均达到40/天：{len(capacity_zero_observed)}。",
        "",
        "| 门槛组合 | 初始提升 | 补仓提升 | 旧OOS容量/失败 | 最新容量/失败 | 观察结论 |",
        "|---|---:|---:|---:|---:|---|",
    ]
    if highest_capacity_zero is not None:
        report.append(
            f"| 四段零失败中容量最高 | {highest_capacity_zero['initial_lift']:.2f} | {highest_capacity_zero['retry_lift']:.2f} | "
            f"{highest_capacity_zero['old_oos_initial_signals_per_day']:.4f}/{int(highest_capacity_zero['old_oos_failed_campaigns'])} | "
            f"{highest_capacity_zero['recent_initial_signals_per_day']:.4f}/{int(highest_capacity_zero['recent_failed_campaigns'])} | "
            "仅表示历史样本观察到零失败 |"
        )
    if capacity_zero_observed.empty:
        report.append("| 四段零失败且容量均≥40/天 | — | — | — | — | 当前预先声明前沿不存在 |")
    else:
        row = capacity_zero_observed.sort_values("recent_initial_signals_per_day", ascending=False).iloc[0]
        report.append(
            f"| 四段零失败且容量均≥40/天 | {row['initial_lift']:.2f} | {row['retry_lift']:.2f} | "
            f"{row['old_oos_initial_signals_per_day']:.4f}/{int(row['old_oos_failed_campaigns'])} | "
            f"{row['recent_initial_signals_per_day']:.4f}/{int(row['recent_failed_campaigns'])} | 观察到，但仍需更长独立留出 |"
        )
    report.extend(
        [
            "",
            "完整前沿：`precision_capacity_frontier_v126.csv`。",
            "本轮不改变V93推荐；若要把失败率继续压低，当前数据支持的代价是减少信号，而不是继续堆叠短窗口参数。",
        ]
    )
    (RESULTS_DIR / "REPORT_V126.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v126.json").write_text(
        json.dumps(
            {
                "initial_lifts": INITIAL_LIFTS,
                "retry_lifts": RETRY_LIFTS,
                "base_policy": BASE_POLICY,
                "candidate_count": len(frontier),
                "observed_all_zero_failure_count": int(len(zero_observed)),
                "observed_all_zero_and_capacity_count": int(len(capacity_zero_observed)),
                "safe_frontier_count": int(len(safe)),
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
                "candidate_count": len(frontier),
                "all_zero_failure_observed": int(len(zero_observed)),
                "all_zero_and_capacity": int(len(capacity_zero_observed)),
                "safe_frontier": int(len(safe)),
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
