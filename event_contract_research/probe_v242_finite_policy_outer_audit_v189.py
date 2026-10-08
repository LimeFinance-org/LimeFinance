#!/usr/bin/env python3
"""V242: full outer audit of the predeclared V189 finite retry policy class.

V209 selected one of 6**4 finite retry-direction policies on the earliest
validation half and then evaluated that one policy on the outer windows.  V242
does not promote any outer winner.  It evaluates every member of the same
fixed 1296-policy class on every outer window, so we can measure the class's
capacity and five-loss lower bound without silently treating an outer winner
as a deployable result.

The initial selector, V189 any_after2/margin=0.06 asset chooser, one-order-per
10m-slot rule, settlement ordering and five-total-attempt controller are all
frozen.  The only changed object is the retry direction action at attempts
2--5, selected from the six causal actions already declared in V209.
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
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import probe_v209_state_policy_v189 as v209  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v242"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
CONTROL_POLICY = ("current",) * (MAX_ATTEMPTS - 1)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _load_prepared() -> dict[str, dict]:
    frames = v201._frames()
    return {
        name: v173.v166._prepare_with_fallback(frame)
        for name, frame in frames.items()
    }


def _policy_name(policy: tuple[str, ...]) -> str:
    return v209._name(policy)


def _select_from_early(inner: pd.DataFrame) -> pd.Series:
    eligible = inner[inner["early_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    return pool.sort_values(
        [
            "early_failed_campaigns",
            "early_incomplete_campaigns",
            "early_first_accuracy",
            "early_initial_signals_per_day",
            "policy_index",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]


def _add_class_flags(frontier: pd.DataFrame) -> pd.DataFrame:
    capacity_cols = [f"{name}_initial_signals_per_day" for name in HOLDOUTS]
    failure_cols = [f"{name}_failed_campaigns" for name in HOLDOUTS]
    incomplete_cols = [f"{name}_incomplete_campaigns" for name in HOLDOUTS]
    first_cols = [f"{name}_first_accuracy" for name in HOLDOUTS]
    frontier = frontier.copy()
    frontier["capacity_ok_all_outer"] = frontier[capacity_cols].ge(TARGET_INITIAL_PER_DAY).all(axis=1)
    frontier["zero_five_loss_all_outer"] = frontier[failure_cols].eq(0).all(axis=1)
    frontier["no_incomplete_all_outer"] = frontier[incomplete_cols].eq(0).all(axis=1)
    frontier["worst_outer_failed_campaigns"] = frontier[failure_cols].max(axis=1)
    frontier["sum_outer_failed_campaigns"] = frontier[failure_cols].sum(axis=1)
    frontier["worst_outer_incomplete_campaigns"] = frontier[incomplete_cols].max(axis=1)
    frontier["min_outer_initial_signals_per_day"] = frontier[capacity_cols].min(axis=1)
    frontier["min_outer_first_accuracy"] = frontier[first_cols].min(axis=1)
    frontier["max_outer_attempts"] = frontier[[f"{name}_max_attempts" for name in HOLDOUTS]].max(axis=1)
    frontier["max_outer_topups"] = frontier[[f"{name}_max_topups" for name in HOLDOUTS]].max(axis=1)
    return frontier


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    prepared = _load_prepared()

    inner_rows: list[dict] = []
    outer_rows: list[dict] = []
    for policy_index, policy in enumerate(v209.POLICIES):
        name = _policy_name(policy)
        early = v209._simulate_prepared(prepared["validation_first_early"], policy)
        inner_rows.append(
            {
                "policy_index": policy_index,
                "policy": name,
                **_prefix("early", early),
            }
        )
        row = {"policy_index": policy_index, "policy": name}
        for holdout in HOLDOUTS:
            row.update(_prefix(holdout, v209._simulate_prepared(prepared[holdout], policy)))
        outer_rows.append(row)
        if (policy_index + 1) % 128 == 0 or policy_index + 1 == len(v209.POLICIES):
            print(f"audited {policy_index + 1}/{len(v209.POLICIES)} policies", flush=True)

    inner = pd.DataFrame(inner_rows)
    outer = _add_class_flags(pd.DataFrame(outer_rows))
    frontier = inner.merge(outer, on=["policy_index", "policy"], how="left")

    selected = _select_from_early(inner)
    selected_index = int(selected["policy_index"])
    frontier["selected_on_earliest_validation"] = frontier["policy_index"].eq(selected_index)
    frontier["control_v189"] = frontier["policy_index"].eq(v209.POLICIES.index(CONTROL_POLICY))

    # These are audits only.  The ranking uses outer labels to expose the
    # class frontier and must never be interpreted as nested deployment.
    robust_pool = frontier[frontier["capacity_ok_all_outer"]].copy()
    if robust_pool.empty:
        robust_pool = frontier.copy()
    robust_best = robust_pool.sort_values(
        [
            "worst_outer_failed_campaigns",
            "sum_outer_failed_campaigns",
            "worst_outer_incomplete_campaigns",
            "min_outer_first_accuracy",
            "min_outer_initial_signals_per_day",
            "policy_index",
        ],
        ascending=[True, True, True, False, False, True],
    ).iloc[0]
    strict_zero_pool = frontier[frontier["zero_five_loss_all_outer"] & frontier["capacity_ok_all_outer"]]

    frontier.to_csv(RESULTS_DIR / "policy_frontier_v242.csv", index=False, encoding="utf-8-sig")
    inner.to_csv(RESULTS_DIR / "earliest_validation_frontier_v242.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "outer_policy_frontier_v242.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame([selected.to_dict(), robust_best.to_dict()]).assign(
        audit_role=["selected_only_on_earliest_validation", "outer_best_descriptive_only"]
    ).to_csv(RESULTS_DIR / "selection_summary_v242.csv", index=False, encoding="utf-8-sig")

    control = frontier[frontier["control_v189"]].iloc[0]
    selected_outer = frontier[frontier["selected_on_earliest_validation"]].iloc[0]
    metadata = {
        "version": "V242",
        "policy_class_size": len(v209.POLICIES),
        "policy_actions": list(v209.ACTIONS),
        "selection_rule": "earliest validation only; capacity >= 40 initial signals/day, then failures, incomplete, first accuracy, capacity, policy index",
        "outer_best_rule": "descriptive audit only; never promoted",
        "base_route": "V189 any_after2 margin 0.06",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_policy_on_earliest_validation": str(selected["policy"]),
        "outer_best_descriptive_policy": str(robust_best["policy"]),
        "capacity_qualified_outer_policy_count": int(frontier["capacity_ok_all_outer"].sum()),
        "zero_five_and_capacity_outer_policy_count": int(len(strict_zero_pool)),
        "selected_outer_worst_failures": int(selected_outer["worst_outer_failed_campaigns"]),
        "control_outer_worst_failures": int(control["worst_outer_failed_campaigns"]),
        "selected_outer_zero_five": bool(selected_outer["zero_five_loss_all_outer"]),
        "control_outer_zero_five": bool(control["zero_five_loss_all_outer"]),
        "identity_note": "No new on-chain address mapping is used; this is an execution-policy audit on the corrected V189 route.",
    }
    (RESULTS_DIR / "run_metadata_v242.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    report = [
        "# 严格10m有限补仓策略全外推审计 V242",
        "",
        "V242完整跑完V209预先声明的6^4=1296个补仓方向动作组合。首单、V189 `any_after2`/margin=0.06、单个10m槽一单、等待上一笔结算和最多5次总尝试均冻结。",
        "",
        f"最早验证段按规则选出的策略：`{selected['policy']}`。外推最稳健策略只作描述性审计：`{robust_best['policy']}`，没有将外推标签用于上线选择。",
        "",
        f"外推中满足所有窗口至少40个初始信号/天的策略数：{int(frontier['capacity_ok_all_outer'].sum())}；同时满足四段五错全零的策略数：{len(strict_zero_pool)}。",
        "",
        "## 关键结论",
        "",
        "- 这一步是有限策略类的容量审计，不是继续从外推结果挑一个新版本；这样可以避免把四个外推窗口过拟合成规则。",
        f"- 最早验证选中的 `{selected['policy']}` 外推最坏五错战役数为 {int(selected_outer['worst_outer_failed_campaigns'])}；V189基线为 {int(control['worst_outer_failed_campaigns'])}。",
        f"- 满足容量且四段五错全零的外推候选数为 {len(strict_zero_pool)}。若该数为0，则在当前固定首单与有限补仓动作类内，没有证据支持“5次内100%且每天至少40个”的稳健承诺。",
        "- `outer_policy_frontier_v242.csv` 中用到了外推标签，仅用于报告策略类上限和检查稳定性，不能把其中外推最优行当作未见数据验证。",
        "",
        "## 文件",
        "",
        "- `earliest_validation_frontier_v242.csv`：1296个策略在最早验证段的结果。",
        "- `outer_policy_frontier_v242.csv`：1296个策略在四个外推窗口的完整结果。",
        "- `policy_frontier_v242.csv`：内段与外推合并前沿。",
        "- `selection_summary_v242.csv`：最早验证选择与外推描述性最佳的对照。",
        "",
        "该版本不替换V189基线；任何后续升级都必须重新按时间顺序嵌套选择，并在未参与选择的新窗口验证。",
    ]
    (RESULTS_DIR / "REPORT_V242.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(metadata, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
