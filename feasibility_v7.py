#!/usr/bin/env python3
"""Cross-model feasibility search for five-attempt 100% success at 40/day."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent / "event_contract_research"
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v7"
MODELS = [
    "logistic_pooled",
    "logistic_group",
    "histgb_pooled",
    "histgb_group",
    "lgbm_pooled",
    "lgbm_group",
]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    target_count = int(np.ceil(v6.TARGET_PER_DAY * validation_days))
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"model": model_name, "status": "fit"}), flush=True)
        validation = v3.v2.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.train_end,
            eval_start=split.train_end,
            eval_end=split.validation_end,
        )
        oos = v3.v2.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.validation_end,
            eval_start=split.validation_end,
            eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        options = v6.options_with_extended_thresholds(validation, validation_days)
        count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
        zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
        min_oos = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
        min_oos_row = min_oos[min_oos["set"].eq("oos")].iloc[0]
        if zero_policy:
            zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days)
            zero_oos_row = zero_stats[zero_stats["set"].eq("oos")].iloc[0]
            zero_oos = {
                "signals": int(zero_oos_row["selected_signals"]),
                "signals_per_day": float(zero_oos_row["signals_per_day"]),
                "failed_campaigns": int(zero_oos_row["failed_campaigns"]),
                "recovery_accuracy": float(zero_oos_row["recovery_accuracy"]),
            }
        else:
            zero_oos = {
                "signals": 0,
                "signals_per_day": 0.0,
                "failed_campaigns": 0,
                "recovery_accuracy": np.nan,
            }
        rows.append(
            {
                "model": model_name,
                "validation_min_failure_signals": count,
                "validation_min_failure_signals_per_day": count / max(validation_days, 1),
                "validation_min_failures_at_40_per_day": failures,
                "validation_min_policy_first_pnl": pnl,
                "validation_max_zero_failure_signals": zero_count,
                "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
                "validation_zero_reaches_40_per_day": zero_count >= target_count,
                "oos_min_policy_signals": int(min_oos_row["selected_signals"]),
                "oos_min_policy_signals_per_day": float(min_oos_row["signals_per_day"]),
                "oos_min_policy_failures": int(min_oos_row["failed_campaigns"]),
                "oos_min_policy_recovery_accuracy": float(min_oos_row["recovery_accuracy"]),
                "oos_zero_policy_signals": zero_oos["signals"],
                "oos_zero_policy_signals_per_day": zero_oos["signals_per_day"],
                "oos_zero_policy_failures": zero_oos["failed_campaigns"],
                "oos_zero_policy_recovery_accuracy": zero_oos["recovery_accuracy"],
            }
        )
        policies[model_name] = {
            "min_failure_policy": {f"{s}_{h}": t for (s, h), t in min_policy.items()},
            "zero_failure_policy": {f"{s}_{h}": t for (s, h), t in zero_policy.items()},
        }
        print(json.dumps(rows[-1], ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "model_feasibility_v7.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v7.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 五笔内100%与40/天约束的跨模型可行性 V7",
        "",
        f"阈值搜索范围：p_correct {min(v6.THRESHOLDS):.3f}–{max(v6.THRESHOLDS):.3f}；validation 信号下限：{v6.TARGET_PER_DAY:g}/天。",
        "每个模型、阈值组合都只用 validation 选择，OOS 只验证冻结组合。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "`validation_max_zero_failure_signals_per_day` 是当前模型和阈值族下，validation 五笔零失败的最大容量；如果它低于40，说明该模型族在开发段已经无法同时满足两个要求。",
        "如果 validation 达标但 OOS 失败，说明100%没有跨时间阶段泛化，不能作为实盘保证。",
    ]
    (RESULTS_DIR / "REPORT_V7.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
