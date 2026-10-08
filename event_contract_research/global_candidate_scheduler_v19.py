#!/usr/bin/env python3
"""V19: global candidate scheduler selecting the strongest signal per timestamp."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import intrabar_multires_optimizer_v17 as v17  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v19"
MODELS = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group"]
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def select_global(frame: pd.DataFrame, threshold: float, max_per_timestamp: int) -> pd.DataFrame:
    candidates = frame[frame["p_correct"] >= threshold].copy()
    if candidates.empty:
        return candidates
    # Ties are resolved by longer horizon first, then symbol, only for
    # deterministic output; the direction model itself is unchanged.
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    )
    return candidates.groupby("event_time", sort=False, group_keys=False).head(max_per_timestamp).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def stats(selected: pd.DataFrame, all_events: pd.DataFrame, days: int) -> dict:
    recovery = v3.make_recovery_rows_limit(selected, all_events)
    if recovery.empty:
        return {
            "selected_signals": int(len(selected)),
            "signals_per_day": len(selected) / max(days, 1),
            "first_accuracy": np.nan,
            "first_pnl": 0.0,
            "complete_campaigns": 0,
            "failed_campaigns": 0,
            "recovery_accuracy": np.nan,
            "recovery_stake_pnl": 0.0,
        }
    complete = recovery[recovery["recovery_window_complete"].eq(1)]
    first = v3.v2.first_stats(selected, days)
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {
        "selected_signals": int(len(selected)),
        "signals_per_day": len(selected) / max(days, 1),
        "first_accuracy": first["accuracy"],
        "first_pnl": first["pnl"],
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
    }


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v17.build_dataset_v17()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"status": "fit", "model": model_name}, ensure_ascii=False), flush=True)
        validation = v17.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos = v17.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        for max_per_timestamp in [1, 2]:
            variant = f"{model_name}_top{max_per_timestamp}_per_timestamp"
            candidates = []
            for threshold in THRESHOLDS:
                selected_val = select_global(validation, threshold, max_per_timestamp)
                val_stats = stats(selected_val, validation, validation_days)
                candidates.append({"threshold": float(threshold), **val_stats})
            candidate_frame = pd.DataFrame(candidates)
            target = candidate_frame[candidate_frame["signals_per_day"] >= TARGET_PER_DAY]
            if target.empty:
                chosen = candidate_frame.iloc[0]
            else:
                zero = target[target["failed_campaigns"].eq(0)]
                pool = zero if not zero.empty else target
                chosen = pool.sort_values(
                    ["failed_campaigns", "recovery_accuracy", "first_pnl", "selected_signals"],
                    ascending=[True, False, False, False],
                ).iloc[0]
            chosen_threshold = float(chosen["threshold"])
            selected_val = select_global(validation, chosen_threshold, max_per_timestamp)
            selected_oos = select_global(oos, chosen_threshold, max_per_timestamp)
            val_stats = stats(selected_val, validation, validation_days)
            oos_stats = stats(selected_oos, oos, oos_days)
            row = {
                "variant": variant,
                "chosen_threshold": chosen_threshold,
                "validation_min_failure_signals_per_day": val_stats["signals_per_day"],
                "validation_min_failures_at_40_per_day": val_stats["failed_campaigns"],
                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                "oos_signals_per_day": oos_stats["signals_per_day"],
                "oos_failed_campaigns": oos_stats["failed_campaigns"],
                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_first_accuracy": oos_stats["first_accuracy"],
                "oos_first_pnl": oos_stats["first_pnl"],
            }
            rows.append(row)
            policies[variant] = {"threshold": chosen_threshold, "max_per_timestamp": max_per_timestamp}
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "global_scheduler_feasibility_v19.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v19.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "models": MODELS,
        "max_per_timestamp": [1, 2],
        "thresholds": list(THRESHOLDS),
        "max_total_attempts": MAX_ATTEMPTS,
        "selection_set": "validation only",
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v19.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 全局时间点候选调度 V19",
        "",
        "每个事件时间最多保留置信度最高的1/2个币种-周期候选，再用validation冻结全局置信度阈值；最多5次总尝试。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V19.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
