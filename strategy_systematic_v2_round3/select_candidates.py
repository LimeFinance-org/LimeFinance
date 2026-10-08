#!/usr/bin/env python3
"""Freeze a small, deterministic candidate set using development folds only."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd


HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
DEV_DAYS = 30
MIN_TRADES = 500
MIN_TRADES_PER_DAY = 50.0


def wilson_lower(wins: float, trials: float, z: float = 1.959963984540054) -> float:
    if trials <= 0:
        return 0.0
    p = wins / trials
    denominator = 1.0 + z * z / trials
    centre = p + z * z / (2.0 * trials)
    spread = z * math.sqrt(p * (1.0 - p) / trials + z * z / (4.0 * trials * trials))
    return (centre - spread) / denominator


def grouped_metrics(frame: pd.DataFrame) -> pd.DataFrame:
    keys = [
        "config_id", "trend_tf", "entry_tf", "trend_rule", "family", "variant",
        "atr_min", "spread_min", "stop_pct", "target_pct", "exit_mode", "max_hold_minutes",
    ]
    grouped = frame.groupby(keys, as_index=False).agg(
        trades=("trades", "sum"),
        wins=("wins", "sum"),
        net_sum_pct=("net_sum_pct", "sum"),
        gross_sum_pct=("gross_sum_pct", "sum"),
        execution_sum_pct=("execution_sum_pct", "sum"),
        fee_sum_pct=("fee_sum_pct", "sum"),
        positive_net_sum_pct=("positive_net_sum_pct", "sum"),
        negative_net_abs_sum_pct=("negative_net_abs_sum_pct", "sum"),
        fold1_trades=("fold1_trades", "sum"), fold1_net_pct=("fold1_net_pct", "sum"),
        fold2_trades=("fold2_trades", "sum"), fold2_net_pct=("fold2_net_pct", "sum"),
        fold3_trades=("fold3_trades", "sum"), fold3_net_pct=("fold3_net_pct", "sum"),
    )
    grouped["win_rate"] = grouped["wins"] / grouped["trades"]
    grouped["wilson_lower_95"] = [
        wilson_lower(wins, trades) for wins, trades in zip(grouped["wins"], grouped["trades"])
    ]
    grouped["profit_factor"] = grouped["positive_net_sum_pct"] / grouped["negative_net_abs_sum_pct"].replace(0, math.nan)
    grouped["trades_per_day"] = grouped["trades"] / DEV_DAYS
    grouped["min_fold_net_pct"] = grouped[["fold1_net_pct", "fold2_net_pct", "fold3_net_pct"]].min(axis=1)
    grouped["all_three_folds_positive"] = (
        (grouped["fold1_net_pct"] > 0)
        & (grouped["fold2_net_pct"] > 0)
        & (grouped["fold3_net_pct"] > 0)
    )
    return grouped


def pick(pool: pd.DataFrame, count: int, sort_columns: list[str], selected: set[str], label: str, rows: list[dict]) -> None:
    if pool.empty or count <= 0:
        return
    ordered = pool.sort_values(sort_columns, ascending=[False] * len(sort_columns), kind="stable")
    for _, row in ordered.iterrows():
        config_id = row["config_id"]
        if config_id in selected:
            continue
        selected.add(config_id)
        rows.append({"config_id": config_id, "selection_bucket": label})
        if sum(item["selection_bucket"] == label for item in rows) >= count:
            break


def main() -> None:
    dev = pd.read_csv(RESULTS / "metrics_dev.csv")
    configs = pd.read_csv(RESULTS / "configs.csv")
    metrics = grouped_metrics(dev)
    metrics.to_csv(RESULTS / "selection_dev_metrics.csv", index=False, encoding="utf-8")

    selected: set[str] = set()
    selections: list[dict] = []
    robust = metrics[
        (metrics["all_three_folds_positive"])
        & (metrics["trades"] >= MIN_TRADES)
        & (metrics["trades_per_day"] >= MIN_TRADES_PER_DAY)
    ]
    pick(robust, 4, ["min_fold_net_pct", "net_sum_pct", "wilson_lower_95", "config_id"], selected, "robust_frequency", selections)
    pick(robust, 3, ["wilson_lower_95", "win_rate", "net_sum_pct", "config_id"], selected, "robust_win_rate", selections)

    for risk in sorted(metrics[["stop_pct", "target_pct"]].drop_duplicates().itertuples(index=False, name=None)):
        risk_pool = metrics[
            (metrics["stop_pct"] == risk[0])
            & (metrics["target_pct"] == risk[1])
            & (metrics["all_three_folds_positive"])
            & (metrics["trades_per_day"] >= MIN_TRADES_PER_DAY)
        ]
        bucket = f"risk_{risk[0]:.2%}"
        if risk_pool.empty:
            risk_pool = metrics[
                (metrics["stop_pct"] == risk[0])
                & (metrics["target_pct"] == risk[1])
                & (metrics["trades_per_day"] >= MIN_TRADES_PER_DAY)
            ]
            bucket += "_fallback"
        pick(risk_pool, 1, ["all_three_folds_positive", "min_fold_net_pct", "net_sum_pct", "wilson_lower_95", "config_id"], selected, bucket, selections)

    high_wr = metrics[metrics["all_three_folds_positive"] & (metrics["trades"] >= 30)]
    pick(high_wr, 2, ["win_rate", "wilson_lower_95", "net_sum_pct", "config_id"], selected, "high_win_rate_diagnostic", selections)
    pick(metrics, 2, ["net_sum_pct", "min_fold_net_pct", "config_id"], selected, "development_net_diagnostic", selections)

    selection_frame = pd.DataFrame(selections)
    if selection_frame.empty:
        raise RuntimeError("no development candidates survived the predeclared filters")
    selection_frame.insert(0, "selection_rank", range(1, len(selection_frame) + 1))
    selection_frame = selection_frame.merge(metrics, on="config_id", how="left", validate="one_to_one")
    selection_frame.to_csv(RESULTS / "selection_dev.csv", index=False, encoding="utf-8")

    frozen = configs[configs["config_id"].isin(selection_frame["config_id"])].copy()
    frozen["selection_rank"] = frozen["config_id"].map(selection_frame.set_index("config_id")["selection_rank"])
    frozen = frozen.sort_values("selection_rank").drop(columns=["selection_rank"])
    frozen.to_csv(RESULTS / "configs_oos.csv", index=False, encoding="utf-8")

    policy = {
        "version": "selection_policy_1",
        "source": "metrics_dev.csv only; final OOS results were not read",
        "development_days": DEV_DAYS,
        "minimum_trades": MIN_TRADES,
        "minimum_trades_per_day_for_robust_buckets": MIN_TRADES_PER_DAY,
        "robust_rule": "all three development test folds have positive net_sum_pct",
        "buckets": [
            "robust_frequency:4", "robust_win_rate:3", "one_per_risk:5",
            "high_win_rate_diagnostic:2", "development_net_diagnostic:2",
        ],
        "candidate_count": int(len(frozen)),
        "candidate_ids": frozen["config_id"].tolist(),
    }
    (RESULTS / "selection_policy.json").write_text(json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(policy, ensure_ascii=False))


if __name__ == "__main__":
    main()
