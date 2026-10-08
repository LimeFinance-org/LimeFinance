#!/usr/bin/env python3
"""Feasibility search for a no-lookahead ensemble of the candidate models."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v8"
MODELS = [
    "logistic_pooled",
    "logistic_group",
    "histgb_pooled",
    "histgb_group",
    "lgbm_pooled",
    "lgbm_group",
]


def make_ensemble(frames: dict[str, pd.DataFrame], min_agreement: float) -> pd.DataFrame:
    first = next(iter(frames.values())).copy()
    id_columns = ["event_time", "symbol", "horizon_minutes"]
    probability_columns = []
    for model_name, frame in frames.items():
        values = frame[id_columns + ["p_up"]].rename(columns={"p_up": f"p_up__{model_name}"})
        first = first.merge(values, on=id_columns, how="inner", suffixes=("", "_duplicate"))
        probability_columns.append(f"p_up__{model_name}")
    p_matrix = first[probability_columns]
    mean_p = p_matrix.mean(axis=1)
    votes_up = (p_matrix >= 0.5).sum(axis=1)
    vote_count = len(probability_columns)
    agreement = np.maximum(votes_up, vote_count - votes_up) / vote_count
    predicted_label = (votes_up >= (vote_count / 2)).astype(int)
    first["ensemble_agreement"] = agreement
    first["ensemble_votes_up"] = votes_up
    first["p_up"] = mean_p
    first["p_correct"] = np.maximum(mean_p, 1.0 - mean_p)
    first["predicted_label"] = predicted_label
    first["direction"] = np.where(predicted_label.eq(1), "UP", "DOWN")
    first["model_name"] = f"ensemble_{int(min_agreement * 100)}pct_agreement"
    return first[first["ensemble_agreement"] >= min_agreement].copy()


def evaluate_variant(
    name: str,
    validation: pd.DataFrame,
    oos: pd.DataFrame,
    validation_days: int,
    oos_days: int,
) -> tuple[dict, dict, dict]:
    validation, oos = v3.v2.add_buckets(validation, oos)
    options = v6.options_with_extended_thresholds(validation, validation_days)
    target_count = int(np.ceil(v6.TARGET_PER_DAY * validation_days))
    count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
    zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
    min_stats = v6.policy_stats(min_policy, validation, oos, validation_days, oos_days)
    min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
    if zero_policy:
        zero_stats = v6.policy_stats(zero_policy, validation, oos, validation_days, oos_days)
        zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0]
    else:
        zero_oos = None
    row = {
        "variant": name,
        "validation_min_failure_signals": count,
        "validation_min_failure_signals_per_day": count / max(validation_days, 1),
        "validation_min_failures_at_40_per_day": failures,
        "validation_max_zero_failure_signals": zero_count,
        "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
        "validation_zero_reaches_40_per_day": zero_count >= target_count,
        "oos_min_policy_signals": int(min_oos["selected_signals"]),
        "oos_min_policy_signals_per_day": float(min_oos["signals_per_day"]),
        "oos_min_policy_failures": int(min_oos["failed_campaigns"]),
        "oos_min_policy_recovery_accuracy": float(min_oos["recovery_accuracy"]),
        "oos_zero_policy_signals": int(zero_oos["selected_signals"]) if zero_oos is not None else 0,
        "oos_zero_policy_signals_per_day": float(zero_oos["signals_per_day"]) if zero_oos is not None else 0.0,
        "oos_zero_policy_failures": int(zero_oos["failed_campaigns"]) if zero_oos is not None else 0,
        "oos_zero_policy_recovery_accuracy": float(zero_oos["recovery_accuracy"]) if zero_oos is not None else np.nan,
    }
    policies = {
        "min_failure_policy": {f"{s}_{h}": t for (s, h), t in min_policy.items()},
        "zero_failure_policy": {f"{s}_{h}": t for (s, h), t in zero_policy.items()},
    }
    return row, policies, {"validation": validation, "oos": oos}


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    validation_frames = {}
    oos_frames = {}
    for model_name in MODELS:
        print(json.dumps({"model": model_name, "status": "fit"}), flush=True)
        validation_frames[model_name] = v3.v2.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.train_end,
            eval_start=split.train_end,
            eval_end=split.validation_end,
        )
        oos_frames[model_name] = v3.v2.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.validation_end,
            eval_start=split.validation_end,
            eval_end=None,
        )

    rows = []
    policies = {}
    for name, agreement in [
        ("all_models_no_gate", 0.5),
        ("agreement_at_least_4_of_6", 4 / 6),
        ("agreement_at_least_5_of_6", 5 / 6),
        ("agreement_all_6", 1.0),
    ]:
        validation = make_ensemble(validation_frames, agreement)
        oos = make_ensemble(oos_frames, agreement)
        row, policy, frames = evaluate_variant(
            name, validation, oos, validation_days, oos_days
        )
        rows.append(row)
        policies[name] = policy
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "ensemble_feasibility_v8.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v8.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 五笔内100%与40/天约束的模型集成可行性 V8",
        "",
        "集成使用六个候选模型的同一时刻方向投票和平均概率；所有模型分别在时间切分上训练，阈值组合只用 validation 选择。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "`validation_max_zero_failure_signals_per_day` 是集成在 validation 上五笔零失败的最大容量；如果仍低于40，则增加模型一致性不能同时满足100%和40/天。",
        "如果 OOS 的零失败策略容量进一步下降，说明100%不能跨时间泛化。",
    ]
    (RESULTS_DIR / "REPORT_V8.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
