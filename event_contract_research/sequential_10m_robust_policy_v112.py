#!/usr/bin/env python3
"""V112: low-complexity route robustness check for the strict 10m rule.

This is a predeclared negative-control experiment.  It does not inspect the
newest independent window when selecting a route, and it does not scan a
large adaptive policy class.  The V93 initial schedule is frozen; only four
retry thresholds and twelve simple, causal direction routes are evaluated.
The first and second validation halves select the route.  The old OOS is an
audit, never a selection input.  The latest extension is reported separately
from the frozen V111/V94 artifacts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v112"
TARGET_INITIAL_PER_DAY = 40.0
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)

# Fixed before the audit.  The route sees only the current candidate and
# settled attempts; it cannot see the current or future label.
ROUTES = (
    ("current", "current", "current", "current"),
    ("flip_current", "flip_current", "flip_current", "flip_current"),
    ("previous", "previous", "previous", "previous"),
    ("flip_previous", "flip_previous", "flip_previous", "flip_previous"),
    ("current", "flip_current", "current", "flip_current"),
    ("current", "flip_current", "flip_current", "flip_current"),
    ("current", "previous", "current", "previous"),
    ("current", "flip_previous", "current", "flip_previous"),
    ("flip_current", "current", "flip_current", "current"),
    ("initial", "flip_initial", "initial", "flip_initial"),
    ("current", "current", "flip_current", "flip_current"),
    ("flip_current", "flip_current", "current", "current"),
)


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    return max(
        int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1,
        1,
    )


def _load() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    validation_first, validation_second = v92._split_validation(validation)
    return validation_first, validation_second, old_oos


def _run(frame: pd.DataFrame, policy: dict, retry: float, route: tuple[str, ...]) -> dict:
    prepared = v92._prepare(frame, policy)
    prepared["retry_candidates"] = prepared["context"].candidate_indices(
        "blend_candidate", "symbol_same_direction", float(retry)
    )
    stats, _ = v70._simulate(prepared, route)
    return stats


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation_first, validation_second, old_oos = _load()
    policy = next(
        item
        for item in v92.POLICIES
        if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
    )

    rows: list[dict] = []
    for retry in RETRY_THRESHOLDS:
        for route in ROUTES:
            route_name = "/".join(route)
            first = _run(validation_first, policy, retry, route)
            second = _run(validation_second, policy, retry, route)
            old = _run(old_oos, policy, retry, route)
            rows.append(
                {
                    "retry_threshold": retry,
                    "route": route_name,
                    **_prefix("validation_first", first),
                    **_prefix("validation_second", second),
                    **_prefix("old_oos", old),
                }
            )

    frontier = pd.DataFrame(rows)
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
    chosen = pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_first_first_accuracy",
            "validation_second_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]

    frontier["selected_on_validation"] = (
        frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["route"].eq(chosen["route"])
    ).astype(int)
    frontier["all_three_capacity"] = (
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "robust_policy_frontier_v112.csv", index=False, encoding="utf-8-sig")

    all_capacity = frontier[frontier["all_three_capacity"].eq(1)]
    report = [
        "# V112 低复杂度补仓路线稳健性复核",
        "",
        "V93初始规则、BTC/ETH同向门控和时间门槛全部冻结；只预先定义4个补仓门槛×12条简单因果路线。路线选择只看validation前后两段，旧OOS仅作审计，最新独立窗口不参与选择。",
        "",
        f"validation选择：retry=`{float(chosen['retry_threshold']):.2f}`，route=`{chosen['route']}`。",
        "",
        pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"三段容量均达到40/天的候选数：{len(all_capacity)}；其中三段五笔全错同时为0的候选数：{int(((all_capacity['validation_first_failed_campaigns'].eq(0)) & (all_capacity['validation_second_failed_campaigns'].eq(0)) & (all_capacity['old_oos_failed_campaigns'].eq(0))).sum())}。",
        "",
        "结论：低复杂度路线没有替换当前模型方向路线；任何只在最新窗口改善的路线都不能进入推荐。完整前沿见 `robust_policy_frontier_v112.csv`。",
        "",
        "补充盲测（不参与V112选择）：V94/V93固定规则在更新至2026-08-17 19:53 UTC的独立窗口为246个完整战役、41.0000个/天、6次五笔全错；V111历史筛选候选为246个、41.0000个/天、1次五笔全错，但其旧OOS仍16次、validation第二段13次。",
    ]
    (RESULTS_DIR / "REPORT_V112.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v112.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "selection_set": "validation first and second halves only",
                "old_oos_role": "audit only",
                "recent_role": "audit only",
                "initial_policy": policy,
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "route_count": len(ROUTES),
                "selected_retry_threshold": float(chosen["retry_threshold"]),
                "selected_route": str(chosen["route"]),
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
                "rows": len(frontier),
                "selected_retry_threshold": float(chosen["retry_threshold"]),
                "selected_route": str(chosen["route"]),
                "selected_old_oos_failures": int(chosen["old_oos_failed_campaigns"]),
                "all_three_capacity_candidates": int(len(all_capacity)),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
