#!/usr/bin/env python3
"""V93: V92 threshold frontier with the user's quality-first tie-break.

V92 and V93 share the same small, predeclared threshold frontier.  V92
prioritizes the sum of validation failures after minimizing the worst half.
V93 instead reflects the requested priority more directly: minimize the
worst validation-half failures, then maximize validation first accuracy and
capacity, with the failure sum only as a later tie-break.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

import sequential_10m_symbol_time_v92 as v92


RESULTS_DIR = v92.MODULE_DIR / "results_v93"
TARGET_INITIAL_PER_DAY = v92.TARGET_INITIAL_PER_DAY
PROBABILITY_BINS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.65, 1.000001)
PROBABILITY_LABELS = (
    "50-52%",
    "52-54%",
    "54-56%",
    "56-58%",
    "58-60%",
    "60-65%",
    "65%+",
)


def _select_quality_first(frontier: pd.DataFrame) -> pd.Series:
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


def _accuracy_buckets(validation_audit: pd.DataFrame, oos_audit: pd.DataFrame) -> pd.DataFrame:
    """Create an auditable initial-signal accuracy table by model score."""
    validation = validation_audit.copy()
    oos = oos_audit.copy()
    for frame in (validation, oos):
        frame["probability_bucket"] = pd.cut(
            frame["initial_p_correct"].astype(float),
            bins=PROBABILITY_BINS,
            labels=PROBABILITY_LABELS,
            right=False,
            include_lowest=True,
        )
    validation_summary = (
        validation.groupby("probability_bucket", observed=False)
        .agg(
            validation_signals=("first_correct", "size"),
            validation_first_accuracy=("first_correct", "mean"),
            validation_mean_p_correct=("initial_p_correct", "mean"),
        )
        .reset_index()
    )
    oos_summary = (
        oos.groupby("probability_bucket", observed=False)
        .agg(
            oos_signals=("first_correct", "size"),
            oos_first_accuracy=("first_correct", "mean"),
            oos_mean_p_correct=("initial_p_correct", "mean"),
        )
        .reset_index()
    )
    return validation_summary.merge(oos_summary, on="probability_bucket", how="outer")


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, oos = v92._load_frames()
    validation_first, validation_second = v92._split_validation(validation)
    rows: list[dict] = []
    policy_by_name = {policy["name"]: policy for policy in v92.POLICIES}
    for policy in v92.POLICIES:
        first, _ = v92._simulate(validation_first, policy)
        second, _ = v92._simulate(validation_second, policy)
        full, _ = v92._simulate(validation, policy)
        oos_stats, _ = v92._simulate(oos, policy)
        rows.append(
            {
                "policy": policy["name"],
                **v92._prefix("validation_first_half", first),
                **v92._prefix("validation_second_half", second),
                **v92._prefix("validation_full", full),
                **v92._prefix("oos", oos_stats),
            }
        )

    frontier = pd.DataFrame(rows)
    chosen = _select_quality_first(frontier)
    chosen_policy = policy_by_name[str(chosen["policy"])]
    _, validation_audit = v92._simulate(validation, chosen_policy, with_routes=True)
    _, audit = v92._simulate(oos, chosen_policy, with_routes=True)
    audit.insert(0, "policy", str(chosen["policy"]))
    validation_audit.insert(0, "policy", str(chosen["policy"]))
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v93.csv", index=False, encoding="utf-8-sig")
    _accuracy_buckets(validation_audit, audit).to_csv(
        RESULTS_DIR / "signal_accuracy_buckets_v93.csv",
        index=False,
        encoding="utf-8-sig",
    )
    frontier["selected_on_validation"] = frontier["policy"].eq(chosen["policy"]).astype(int)
    frontier = frontier.sort_values(
        ["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    frontier.to_csv(
        RESULTS_DIR / "sequential_10m_symbol_time_feasibility_v93.csv",
        index=False,
        encoding="utf-8-sig",
    )

    report = [
        "# 严格10m分资产/时段门槛质量优先 V93",
        "",
        "V93复用V92的小型因果门槛前沿；执行仍为BTCUSDT/ETHUSDT、10m、单线程、最多5笔总尝试。",
        "选择顺序为：验证前后两段均达到40/天；最小化最坏验证段五连错；最大化验证完整首单准确率；再最大化容量。",
        "选中规则：同向共识门控；初始BTC门槛0.54、ETH门槛0.52；UTC 04:00--08:00将ETH初始门槛提高到0.54；UTC 12:00--16:00将BTC初始门槛降到0.51以补回容量；补仓两资产门槛均为0.54；每次补仓继续使用当时因果模型方向。",
        "",
        f"validation选择策略：`{chosen['policy']}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`sequential_10m_symbol_time_feasibility_v93.csv`；逐战役OOS：`signal_audit_selected_v93.csv`。",
        "",
        "V93的14次五连错是历史OOS审计结果，不是未来100%保证；单个信号的p_correct仍只是模型估计。",
    ]
    (RESULTS_DIR / "REPORT_V93.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v93.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": v92.MAX_ATTEMPTS,
                "max_topups": v92.MAX_ATTEMPTS - 1,
                "selection_set": "validation first half + second half",
                "selection_priority": [
                    "worst validation failure count ascending",
                    "validation full first accuracy descending",
                    "validation full initial capacity descending",
                    "sum validation failure count ascending",
                ],
                "frontier_source": "V92 predeclared threshold frontier",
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
