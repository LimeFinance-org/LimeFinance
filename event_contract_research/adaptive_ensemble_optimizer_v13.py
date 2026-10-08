#!/usr/bin/env python3
"""V13: adaptive retries driven by a six-model direction ensemble."""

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
RESULTS_DIR = MODULE_DIR / "results_v13"
MODELS = [
    "logistic_pooled", "logistic_group", "histgb_pooled", "histgb_group",
    "lgbm_pooled", "lgbm_group",
]
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))


def make_ensemble(frames: dict[str, pd.DataFrame], variant: str, min_agreement: float = 0.5) -> pd.DataFrame:
    first = next(iter(frames.values())).copy()
    ids = ["event_time", "symbol", "horizon_minutes"]
    probability_columns = []
    for model_name, frame in frames.items():
        values = frame[ids + ["p_up"]].rename(columns={"p_up": f"p_up__{model_name}"})
        first = first.merge(values, on=ids, how="inner", suffixes=("", "_duplicate"))
        probability_columns.append(f"p_up__{model_name}")
    matrix = first[probability_columns]
    confidence = np.maximum(matrix, 1.0 - matrix)
    votes_up = (matrix >= 0.5).sum(axis=1)
    vote_count = len(probability_columns)
    agreement = np.maximum(votes_up, vote_count - votes_up) / vote_count
    if variant == "mean_vote":
        p_up = matrix.mean(axis=1)
        predicted_label = (votes_up >= vote_count / 2).astype(int)
    elif variant == "median_vote":
        p_up = matrix.median(axis=1)
        predicted_label = (p_up >= 0.5).astype(int)
    elif variant == "best_confidence":
        best = confidence.to_numpy().argmax(axis=1)
        values = matrix.to_numpy()[np.arange(len(matrix)), best]
        p_up = pd.Series(values, index=first.index)
        predicted_label = (p_up >= 0.5).astype(int)
    else:
        raise ValueError(variant)
    first["ensemble_agreement"] = agreement
    first["ensemble_votes_up"] = votes_up
    first["p_up"] = np.asarray(p_up)
    first["p_correct"] = np.maximum(first["p_up"], 1.0 - first["p_up"])
    first["predicted_label"] = predicted_label
    first["direction"] = np.where(first["predicted_label"].eq(1), "UP", "DOWN")
    first["model_name"] = f"adaptive_{variant}"
    return first[first["ensemble_agreement"] >= min_agreement].copy()


def adaptive_recovery_rows(signals: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    rows = []
    all_grouped = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in all_events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    signal_grouped = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in signals.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, signal_frame in signal_grouped.items():
        symbol, horizon = key
        frame = all_grouped[key]
        positions = {timestamp: i for i, timestamp in enumerate(frame["event_time"])}
        odds = float(base.ODDS[horizon])
        for _, signal in signal_frame.iterrows():
            position = positions.get(signal["event_time"])
            if position is None:
                continue
            remaining = len(frame) - position
            available = min(MAX_ATTEMPTS, remaining)
            complete = remaining >= MAX_ATTEMPTS
            success = False
            first_correct = False
            attempts_used = available
            equal_pnl = 0.0
            directions = []
            for offset in range(available):
                attempt = frame.iloc[position + offset]
                direction = int(attempt["predicted_label"])
                actual = int(attempt["label"])
                directions.append("UP" if direction else "DOWN")
                correct = direction == actual
                equal_pnl += odds if correct else -1.0
                if correct:
                    first_correct = offset == 0
                    success = True
                    attempts_used = offset + 1
                    break
            rows.append(
                {
                    "event_time": signal["event_time"],
                    "symbol": symbol,
                    "horizon_minutes": horizon,
                    "recovery_window_complete": int(complete),
                    "campaign_success_within_5_total_attempts": int(success) if complete else np.nan,
                    "campaign_loss_after_5_total_attempts": int(not success) if complete else np.nan,
                    "first_correct": int(first_correct),
                    "attempts_used": attempts_used,
                    "topups_used": attempts_used - 1,
                    "equal_stake_campaign_pnl": equal_pnl if complete else np.nan,
                    "recovery_stake_campaign_pnl": 1.0 if success else -v3.max_exposure(odds, MAX_ATTEMPTS),
                }
            )
    return pd.DataFrame(rows)


def adaptive_options(validation: pd.DataFrame) -> dict[tuple[str, int], list[dict]]:
    options = {}
    recovery = adaptive_recovery_rows(validation, validation)
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        symbol, horizon = key
        group_recovery = recovery[
            recovery["symbol"].eq(symbol) & recovery["horizon_minutes"].eq(horizon)
        ]
        rows = []
        for threshold in THRESHOLDS:
            selected = group[group["p_correct"] >= threshold]
            first = v3.v2.first_stats(selected, 1)
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
            rows.append(
                {
                    "threshold": float(threshold),
                    "signals": int(first["signals"]),
                    "pnl": float(first["pnl"]),
                    "complete_campaigns": int(len(complete)),
                    "loss_rate": failures / len(complete) if len(complete) else np.nan,
                    "failed_campaigns": failures,
                }
            )
        options[key] = rows
    return options


def apply_policy(frame: pd.DataFrame, policy: dict[tuple[str, int], float]) -> pd.DataFrame:
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        pieces.append(group[group["p_correct"] >= policy.get(key, 1.0)])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else frame.iloc[0:0].copy()


def stats(policy, validation, oos, validation_days, oos_days):
    rows = []
    for name, frame, days in [("validation", validation, validation_days), ("oos", oos, oos_days)]:
        selected = apply_policy(frame, policy)
        recovery = adaptive_recovery_rows(selected, frame)
        complete = recovery[recovery["recovery_window_complete"].eq(1)]
        first = v3.v2.first_stats(selected, days)
        failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
        rows.append(
            {
                "set": name,
                "selected_signals": int(len(selected)),
                "signals_per_day": len(selected) / max(days, 1),
                "first_accuracy": first["accuracy"],
                "first_pnl": first["pnl"],
                "complete_campaigns": int(len(complete)),
                "failed_campaigns": failures,
                "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
                "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
            }
        )
    return pd.DataFrame(rows)


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    validation_frames = {}
    oos_frames = {}
    for model_name in MODELS:
        print(json.dumps({"status": "fit", "model": model_name}), flush=True)
        validation_frames[model_name] = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos_frames[model_name] = v3.v2.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )

    rows = []
    policies = {}
    for variant in ["mean_vote", "median_vote", "best_confidence"]:
        for agreement_name, agreement in [("all", 0.5), ("at_least_5_of_6", 5 / 6), ("all_6", 1.0)]:
            name = f"{variant}_{agreement_name}"
            validation = make_ensemble(validation_frames, variant, agreement)
            oos = make_ensemble(oos_frames, variant, agreement)
            validation, oos = v3.v2.add_buckets(validation, oos)
            options = adaptive_options(validation)
            target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
            count, failures, pnl, min_policy = v6.combine_min_failures(options, target_count)
            zero_count, zero_pnl, zero_policy = v6.max_zero_failure_policy(options)
            min_stats = stats(min_policy, validation, oos, validation_days, oos_days)
            min_oos = min_stats[min_stats["set"].eq("oos")].iloc[0]
            zero_stats = stats(zero_policy, validation, oos, validation_days, oos_days) if zero_policy else pd.DataFrame()
            zero_oos = zero_stats[zero_stats["set"].eq("oos")].iloc[0] if not zero_stats.empty else None
            row = {
                "variant": name,
                "validation_min_failure_signals_per_day": count / max(validation_days, 1),
                "validation_min_failures_at_40_per_day": failures,
                "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
                "validation_zero_reaches_40_per_day": zero_count >= target_count,
                "oos_min_policy_signals_per_day": float(min_oos["signals_per_day"]),
                "oos_min_policy_failures": int(min_oos["failed_campaigns"]),
                "oos_min_policy_recovery_accuracy": float(min_oos["recovery_accuracy"]),
                "oos_zero_policy_signals_per_day": float(zero_oos["signals_per_day"]) if zero_oos is not None else 0.0,
                "oos_zero_policy_failures": int(zero_oos["failed_campaigns"]) if zero_oos is not None else 0,
                "oos_zero_policy_recovery_accuracy": float(zero_oos["recovery_accuracy"]) if zero_oos is not None else np.nan,
            }
            rows.append(row)
            policies[name] = {
                "min_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()},
                "zero_failure_policy": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()},
            }
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "adaptive_ensemble_feasibility_v13.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v13.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "models": MODELS,
        "variants": ["mean_vote", "median_vote", "best_confidence"],
        "selection_set": "validation only",
        "max_total_attempts": MAX_ATTEMPTS,
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v13.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 六模型自适应补仓方向 V13",
        "",
        "初始信号和每次补仓都使用当时可见的六模型集成方向；最多5次总尝试。阈值只用 validation 选择，OOS 仅检验冻结策略。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V13.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
