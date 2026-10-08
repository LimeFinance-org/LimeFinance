#!/usr/bin/env python3
"""V4: add a no-lookahead historical-state gate to the strict five-attempt policy.

The primary V3 model and group thresholds remain frozen.  This pass tests
whether recently observed outcomes, available before a signal, can avoid
five-wrong campaigns without using future labels.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
ROOT = MODULE_DIR.parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v4"
MAX_ATTEMPTS = 5
MIN_SIGNALS_PER_DAY = 40.0


def add_historical_state(predictions: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Add state features computed only from labels before each event time."""
    output = predictions.copy()
    output["prior_wrong_run"] = 0
    for lookback in [3, 5, 8]:
        output[f"prior_wrong_count_{lookback}"] = 0
        output[f"prior_wrong_rate_{lookback}"] = 0.0

    event_groups = {
        key: frame.sort_values("event_time").reset_index(drop=True)
        for key, frame in events.groupby(["symbol", "horizon_minutes"], sort=False)
    }
    for key, frame in output.groupby(["symbol", "horizon_minutes"], sort=False):
        event_frame = event_groups[key]
        positions = {timestamp: i for i, timestamp in enumerate(event_frame["event_time"])}
        labels = event_frame["label"].astype(int).to_numpy()
        for row_index, row in frame.iterrows():
            position = positions.get(row["event_time"])
            if position is None or position == 0:
                continue
            predicted = int(row["predicted_label"])
            prior = labels[:position]
            run = 0
            for actual in prior[::-1]:
                if int(actual) != predicted:
                    run += 1
                else:
                    break
            output.loc[row_index, "prior_wrong_run"] = run
            for lookback in [3, 5, 8]:
                window = prior[-lookback:]
                wrong_count = int(np.sum(window != predicted))
                output.loc[row_index, f"prior_wrong_count_{lookback}"] = wrong_count
                output.loc[row_index, f"prior_wrong_rate_{lookback}"] = wrong_count / len(window)
    return output


def gate_rules() -> list[tuple[str, callable]]:
    rules: list[tuple[str, callable]] = [("none", lambda frame: np.ones(len(frame), dtype=bool))]
    for run in [1, 2, 3, 4, 5]:
        rules.append(
            (
                f"skip_prior_wrong_run_ge_{run}",
                lambda frame, run=run: frame["prior_wrong_run"].to_numpy() < run,
            )
        )
    for lookback, cutoffs in [(3, [2, 3]), (5, [2, 3, 4, 5]), (8, [3, 4, 5, 6, 7, 8])]:
        for cutoff in cutoffs:
            rules.append(
                (
                    f"skip_prior_wrong_count_{lookback}_ge_{cutoff}",
                    lambda frame, lookback=lookback, cutoff=cutoff: frame[
                        f"prior_wrong_count_{lookback}"
                    ].to_numpy()
                    < cutoff,
                )
            )
    for lookback, cutoffs in [(3, [2 / 3, 1.0]), (5, [0.6, 0.8, 1.0]), (8, [0.625, 0.75, 0.875, 1.0])]:
        for cutoff in cutoffs:
            label = f"skip_prior_wrong_rate_{lookback}_ge_{cutoff:g}"
            rules.append(
                (
                    label,
                    lambda frame, lookback=lookback, cutoff=cutoff: frame[
                        f"prior_wrong_rate_{lookback}"
                    ].to_numpy()
                    < cutoff,
                )
            )
    return rules


def first_stats(selected: pd.DataFrame) -> dict:
    if selected.empty:
        return {"signals": 0, "accuracy": np.nan, "pnl": 0.0}
    correct = (
        selected["predicted_label"].astype(int) == selected["label"].astype(int)
    ).astype(int)
    pnl = np.where(
        correct.eq(1),
        selected["horizon_minutes"].map(base.ODDS).to_numpy(),
        -1.0,
    )
    return {"signals": len(selected), "accuracy": correct.mean(), "pnl": pnl.sum()}


def score_gate(
    name: str,
    frame: pd.DataFrame,
    recovery_rows: pd.DataFrame,
    days: int,
    mask: np.ndarray,
) -> dict:
    selected = frame.loc[mask].copy()
    selected_ids = set(selected["event_time"].tolist())
    complete = recovery_rows[
        recovery_rows["event_time"].isin(selected_ids)
        & recovery_rows["recovery_window_complete"].eq(1)
    ].copy()
    first = first_stats(selected)
    losses = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    success = (
        float(complete["campaign_success_within_5_total_attempts"].mean())
        if not complete.empty
        else np.nan
    )
    nonoverlap = v3.non_overlapping_metrics_limit(complete)
    return {
        "gate": name,
        "selected_signals": int(first["signals"]),
        "signals_per_day": float(first["signals"] / max(days, 1)),
        "first_accuracy": float(first["accuracy"]),
        "first_pnl": float(first["pnl"]),
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": losses,
        "recovery_accuracy_within_5": success,
        "loss_rate_after_5": 1.0 - success if not np.isnan(success) else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum())
        if not complete.empty
        else 0.0,
        "nonoverlap_signals_per_day": nonoverlap["signals_per_day"],
        "nonoverlap_recovery_accuracy": nonoverlap["recovery_accuracy"],
        "nonoverlap_recovery_stake_pnl": nonoverlap["recovery_stake_pnl"],
    }


def choose_gate(validation_scores: pd.DataFrame) -> str:
    feasible = validation_scores[validation_scores["signals_per_day"] >= MIN_SIGNALS_PER_DAY].copy()
    if feasible.empty:
        raise RuntimeError("no historical-state gate keeps validation capacity at 40/day")
    zero_failure = feasible[feasible["failed_campaigns"].eq(0)]
    if not zero_failure.empty:
        # Preserve as much signal quality/capacity as possible among zero-failure gates.
        chosen = zero_failure.sort_values(
            ["first_pnl", "selected_signals"], ascending=[False, False]
        ).iloc[0]
    else:
        chosen = feasible.sort_values(
            ["failed_campaigns", "loss_rate_after_5", "first_pnl"],
            ascending=[True, True, False],
        ).iloc[0]
    return str(chosen["gate"])


def find_rule(name: str) -> callable:
    for rule_name, rule in gate_rules():
        if rule_name == name:
            return rule
    raise KeyError(name)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    model_name = "histgb_pooled"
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
    policy, policy_meta = v3.v2.choose_group_thresholds(validation, validation_days)
    base_validation = v3.apply_policy(validation, policy)
    base_oos = v3.apply_policy(oos, policy)

    validation = add_historical_state(validation, events)
    oos = add_historical_state(oos, events)
    base_validation = add_historical_state(base_validation, events)
    base_oos = add_historical_state(base_oos, events)

    validation_recovery = v3.make_recovery_rows_limit(base_validation, validation)
    oos_recovery = v3.make_recovery_rows_limit(base_oos, oos)
    validation_scores = []
    oos_scores = []
    rule_map = dict(gate_rules())
    for name, rule in gate_rules():
        validation_mask = rule(base_validation)
        oos_mask = rule(base_oos)
        validation_scores.append(
            score_gate(name, base_validation, validation_recovery, validation_days, validation_mask)
        )
        oos_scores.append(score_gate(name, base_oos, oos_recovery, oos_days, oos_mask))

    validation_scores_frame = pd.DataFrame(validation_scores)
    oos_scores_frame = pd.DataFrame(oos_scores)
    chosen_gate = choose_gate(validation_scores_frame)
    chosen_rule = rule_map[chosen_gate]
    selected_validation = base_validation.loc[chosen_rule(base_validation)].copy()
    selected_oos = base_oos.loc[chosen_rule(base_oos)].copy()
    complete_validation = validation_recovery[
        validation_recovery["event_time"].isin(set(selected_validation["event_time"]))
        & validation_recovery["recovery_window_complete"].eq(1)
    ].copy()
    complete_oos = oos_recovery[
        oos_recovery["event_time"].isin(set(selected_oos["event_time"]))
        & oos_recovery["recovery_window_complete"].eq(1)
    ].copy()

    selected_oos.to_csv(RESULTS_DIR / "signals_oos_v4.csv", index=False, encoding="utf-8-sig")
    complete_oos.to_csv(RESULTS_DIR / "complete_campaigns_oos_v4.csv", index=False, encoding="utf-8-sig")
    selected_validation.to_csv(
        RESULTS_DIR / "signals_validation_v4.csv", index=False, encoding="utf-8-sig"
    )
    validation_scores_frame.to_csv(
        RESULTS_DIR / "gate_comparison_validation_v4.csv", index=False, encoding="utf-8-sig"
    )
    oos_scores_frame.to_csv(
        RESULTS_DIR / "gate_comparison_oos_v4.csv", index=False, encoding="utf-8-sig"
    )

    groups = v3.group_summary_v3(complete_oos, selected_oos)
    pooled = v3.pooled_summary_v3(complete_oos, selected_oos)
    daily = v3.daily_summary_v3(selected_oos, complete_oos)
    buckets = v3.bucket_summary_v3(complete_oos)
    groups.to_csv(RESULTS_DIR / "oos_summary_by_group_v4.csv", index=False, encoding="utf-8-sig")
    pooled.to_csv(RESULTS_DIR / "oos_summary_v4.csv", index=False, encoding="utf-8-sig")
    daily.to_csv(RESULTS_DIR / "oos_daily_v4.csv", index=False, encoding="utf-8-sig")
    buckets.to_csv(RESULTS_DIR / "oos_probability_bucket_v4.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "model": model_name,
        "policy": {f"{symbol}_{horizon}": threshold for (symbol, horizon), threshold in policy.items()},
        "policy_meta": policy_meta,
        "chosen_gate": chosen_gate,
        "selection_set": "validation only",
        "max_total_attempts": MAX_ATTEMPTS,
        "minimum_validation_signals_per_day": MIN_SIGNALS_PER_DAY,
        "validation_start_utc": split.train_end.isoformat(),
        "validation_end_utc": split.validation_end.isoformat(),
        "oos_start_utc": split.validation_end.isoformat(),
        "oos_end_utc": events["event_time"].max().isoformat(),
    }
    (RESULTS_DIR / "run_metadata_v4.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )

    validation_choice = validation_scores_frame[
        validation_scores_frame["gate"].eq(chosen_gate)
    ].iloc[0]
    oos_choice = oos_scores_frame[oos_scores_frame["gate"].eq(chosen_gate)].iloc[0]
    report = [
        "# BTC/ETH 事件合约优化 V4：五笔全错风险门控",
        "",
        f"主模型：`{model_name}`；V3 分组阈值冻结；新增门控：`{chosen_gate}`。",
        "门控只使用当前信号之前已经结算的同标的/周期结果，规则和门槛只在 validation 选择，OOS 未参与选择。",
        f"最多 {MAX_ATTEMPTS} 次总尝试 = 初始1次 + 最多4次补仓；validation 选择要求平均至少 {MIN_SIGNALS_PER_DAY:g}/天。",
        "",
        "## Validation 选择结果",
        "",
        validation_scores_frame.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## OOS 门控对比",
        "",
        oos_scores_frame.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 冻结门控的 OOS 结果",
        "",
        f"Validation 选中的门控：`{chosen_gate}`；validation 失败战役 {int(validation_choice['failed_campaigns'])} 个，日均信号 {validation_choice['signals_per_day']:.2f}。",
        f"OOS 失败战役 {int(oos_choice['failed_campaigns'])} 个，五笔内成功率 {oos_choice['recovery_accuracy_within_5']:.4f}，日均信号 {oos_choice['signals_per_day']:.2f}。",
        "",
        groups.to_markdown(index=False, floatfmt=".4f"),
        "",
        buckets.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"OOS 每日最低信号 {daily['selected_signals'].min()} 个，低于40个的天数 {int(daily['selected_signals_below_40'].sum())}。",
        "",
        "如果 OOS 仍出现失败战役，说明历史状态门控没有足够的跨阶段泛化能力，不能把 validation 的100%直接外推为未来100%。",
    ]
    (RESULTS_DIR / "REPORT_V4.md").write_text("\n".join(report) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "status": "PASS",
                "chosen_gate": chosen_gate,
                "validation_failed_campaigns": int(validation_choice["failed_campaigns"]),
                "oos_failed_campaigns": int(oos_choice["failed_campaigns"]),
                "oos_recovery_accuracy": float(oos_choice["recovery_accuracy_within_5"]),
                "oos_signals": int(oos_choice["selected_signals"]),
                "oos_signals_per_day": float(oos_choice["signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
